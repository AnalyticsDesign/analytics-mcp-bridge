"""監査の固定field境界と送信後commitを、実google-auth/共有txで検証。"""
from copy import deepcopy
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

from google.auth import compute_engine
from google.oauth2.credentials import Credentials as UserCredentials
import pytest

from audit_outbox import AuditOutbox, CloudLoggingSink, AuditEventError, AuditSinkError, make_event, enqueue, validate_event
from oauth_support import MemoryDocs

OP = "00000000-0000-4000-8000-000000000001"
STAMP = "2026-11-17T00:00:00Z"
REF = {"connector_id": "ga4-main", "kind": "ga4_property", "external_id": "properties/123"}

def event(**changes):
    fields = dict(operation_id=OP, actor_id="actor_opaque-1", action="ga4_run_report", outcome="accepted", timestamp=STAMP, resource_ref=REF)
    fields.update(changes)
    return make_event(**fields)


def test_event_has_only_whitelisted_fields_and_deterministic_suffix():
    start = event()
    assert start == dict(operation_id=OP, actor_id="actor_opaque-1", action="ga4_run_report", outcome="accepted", timestamp=STAMP, resource_ref=REF, event_id=OP+"-start")
    assert event(outcome="completed")["event_id"] == OP+"-finish"
    admin = event(action="resource_update", outcome="completed", target_id="ga4-main:ga4_property:123", changed_fields=["published"], revision=2)
    assert admin["event_id"] == OP+"-admin"
    validate_event(admin)


@pytest.mark.parametrize("changes", [{"actor_id":"user@example.com"}, {"actor_id":"a/b"}, {"operation_id":"opaque"}, {"event_id":OP}, {"event_id":OP+"-other"}, {"action":"run_report"}, {"action":"free text"}, {"outcome":"success"}, {"timestamp":"2026-11-17"}, {"timestamp":"2026-11-17T09:00:00+09:00"}, {"timestamp":"2026-02-30T00:00:00Z"}, {"resource_ref":{**REF,"token":"secret"}}, {"resource_ref":{**REF,"external_id":"properties/0123"}}, {"target_id":"email@example.com"}, {"target_id":"https://private.example"}, {"changed_fields":["email"]}, {"changed_fields":["role","role"]}, {"error_code":"secret-provider-body"}, {"duration_ms":True}, {"duration_ms":-1}, {"revision":0}])
def test_event_rejects_free_text_and_noncanonical_identifiers(changes):
    with pytest.raises(AuditEventError, match="^Invalid audit event$"): event(**changes)


@pytest.mark.parametrize("field", ["body", "token", "email", "query", "message"])
def test_validation_and_enqueue_reject_unknown_fields(field):
    unsafe = {**event(), field:"fixture-secret"}
    docs=MemoryDocs()
    with pytest.raises(AuditEventError): validate_event(unsafe)
    with pytest.raises(AuditEventError): docs.atomic(lambda tx: enqueue(tx,unsafe))
    assert docs.docs == {}


def test_enqueue_is_transactional_idempotent_and_never_ttls_unsent():
    docs=MemoryDocs(); entry=event()
    docs.atomic(lambda tx: enqueue(tx,entry))
    assert docs.docs[("audit_outbox",OP+"-start")] == {"event":entry,"sent":False,"attempts":0}
    docs.atomic(lambda tx: enqueue(tx,entry))
    with pytest.raises(AuditEventError): docs.atomic(lambda tx: enqueue(tx,{**entry,"actor_id":"different"}))
    assert docs.docs[("audit_outbox",OP+"-start")]["event"] == entry
    def rollback(tx):
        enqueue(tx,event(operation_id=str(uuid4())))
        raise RuntimeError("rollback")
    with pytest.raises(RuntimeError): docs.atomic(rollback)
    assert len(docs.docs)==1


class Sink:
    def __init__(self): self.events=[]; self.fail=False
    async def write(self,entry):
        self.events.append(deepcopy(entry))
        if self.fail: raise RuntimeError("private-log-body")


async def test_flush_retries_retains_unsent_and_adds_ttl_only_after_delivery():
    docs=MemoryDocs(); sink=Sink(); sink.fail=True
    docs.atomic(lambda tx: enqueue(tx,event()))
    flusher=AuditOutbox(docs,sink,now=lambda:1000)
    assert await flusher.flush()=={"sent":0,"failed":1}
    row=docs.docs[("audit_outbox",OP+"-start")]
    assert row["sent"] is False and row["attempts"]==1 and "expires_at" not in row
    sink.fail=False
    assert await flusher.flush()=={"sent":1,"failed":0}
    row=docs.docs[("audit_outbox",OP+"-start")]
    assert row["sent"] is True and row["attempts"]==2
    assert row["expires_at"]==datetime.fromtimestamp(1000+7*86400,timezone.utc)
    assert sink.events[0]==sink.events[1]
    assert await flusher.flush()=={"sent":0,"failed":0}


async def test_flush_pages_past_failed_events_and_checks_untrusted_event_data():
    docs=MemoryDocs(); sink=Sink()
    for number in range(1,6):
        docs.atomic(lambda tx,number=number: enqueue(tx,event(operation_id=f'00000000-0000-4000-8000-{number:012}')))
    first=docs.docs[("audit_outbox",OP+"-start")]
    first["event"]["body"]="never-log-this"
    assert await AuditOutbox(docs,sink,page_size=2).flush()=={"sent":4,"failed":1}
    assert len(sink.events)==4 and "never-log-this" not in json.dumps(sink.events)
    assert first["sent"] is False and "expires_at" not in first


async def test_delivery_followed_by_commit_failure_is_retried_at_least_once():
    class FailingStore(MemoryDocs):
        def atomic(self,callback):
            if getattr(self,"fail_commit",False):
                self.fail_commit=False
                raise RuntimeError("private-firestore-body")
            return super().atomic(callback)
    docs=FailingStore()
    class CommitFailureSink(Sink):
        async def write(self,entry):
            await super().write(entry)
            if len(self.events)==1: docs.fail_commit=True
    sink=CommitFailureSink(); docs.atomic(lambda tx:enqueue(tx,event()))
    outbox=AuditOutbox(docs,sink)
    assert await outbox.flush()=={"sent":0,"failed":1}
    assert await outbox.flush()=={"sent":1,"failed":0}
    assert [e["event_id"] for e in sink.events]==[OP+"-start"]*2


class LoggingHTTP:
    def __init__(self): self.calls=[]; self.fail=None
    def __call__(self,url,method="GET",body=None,headers=None,timeout=None,**kwargs):
        self.calls.append((url,method,body,headers,timeout))
        if self.fail: raise RuntimeError(self.fail)
        if url=="https://logging.googleapis.com/v2/entries:write":
            return SimpleNamespace(status=200,data=b'{}',headers={})
        assert urlsplit(url).hostname=="metadata.google.internal"
        path=urlsplit(url).path
        data={"email":"runtime@example-project.iam.gserviceaccount.com","scopes":["https://www.googleapis.com/auth/logging.write"],"aliases":["default"]} if path.endswith("/default/") else {"access_token":"fixture-runtime-only","expires_in":3600,"token_type":"Bearer"}
        return SimpleNamespace(status=200,data=json.dumps(data).encode(),headers={"content-type":"application/json"})


async def test_logging_sink_uses_metadata_only_fixed_log_and_insertid():
    http=LoggingHTTP(); sink=CloudLoggingSink(request=http)
    await sink.write(event())
    writes=[call for call in http.calls if call[0]=="https://logging.googleapis.com/v2/entries:write"]
    assert len(writes)==1
    _,method,body,headers,_=writes[0]; body=json.loads(body)
    assert method=="POST" and headers["authorization"]=="Bearer fixture-runtime-only"
    assert body["logName"]=="projects/example-project/logs/ga4-bridge-audit"
    assert body["entries"]==[{"insertId":OP+"-start","timestamp":STAMP,"jsonPayload":event()}]
    assert all(0<call[4]<=5 for call in http.calls)
    with pytest.raises(AuditSinkError): CloudLoggingSink(source_credentials=UserCredentials(token="user-token"),request=http)


async def test_logging_failures_are_quiet_and_do_not_keep_private_exception(caplog):
    http=LoggingHTTP(); http.fail="fixture-private-response"
    with pytest.raises(AuditSinkError) as caught: await CloudLoggingSink(request=http).write(event())
    assert caught.value.__context__ is None
    assert "fixture-private-response" not in str(caught.value)+caplog.text


def test_default_logging_transport_disables_environment_and_redirects(monkeypatch):
    from audit_outbox import quiet_request
    import requests
    seen=[]
    def send(self,method,url,**options):
        seen.append((self.trust_env,method,url,options))
        return SimpleNamespace(status_code=200,content=b'{}',headers={})
    monkeypatch.setattr(requests.Session,"request",send)
    quiet_request("https://logging.googleapis.com/v2/entries:write",method="POST",body=b'{}')
    trust,method,url,options=seen[0]
    assert trust is False and options["timeout"]==5 and options["allow_redirects"] is False


@pytest.mark.parametrize("changes", [{"event_id":"00000000-0000-4000-8000-000000000002-start"},{"outcome":"completed","event_id":OP+"-start"},{"action":"user_update","outcome":"completed","event_id":OP+"-finish"}])
def test_event_id_must_match_operation_and_action_phase(changes):
    with pytest.raises(AuditEventError): event(**changes)


async def test_flush_has_fixed_event_cap_and_retains_remaining_unsent():
    docs=MemoryDocs(); sink=Sink()
    for number in range(1,6):
        docs.atomic(lambda tx,number=number:enqueue(tx,event(operation_id=f'00000000-0000-4000-8000-{number:012}')))
    assert await AuditOutbox(docs,sink,page_size=2,max_events=3).flush()=={"sent":3,"failed":0}
    assert len(sink.events)==3
    assert sum(row["sent"] is False for row in docs.docs.values())==2
    for row in docs.docs.values():
        if row["sent"] is False: assert "expires_at" not in row


async def test_flush_global_timeout_keeps_inflight_event_unsent_without_ttl():
    import asyncio
    import time
    docs=MemoryDocs(); docs.atomic(lambda tx:enqueue(tx,event()))
    class SlowSink(Sink):
        async def write(self,entry):
            self.events.append(entry)
            await asyncio.sleep(1)
    sink=SlowSink(); start=time.monotonic()
    assert await AuditOutbox(docs,sink,timeout=0.03).flush()=={"sent":0,"failed":1}
    assert time.monotonic()-start<0.5
    row=docs.docs[("audit_outbox",OP+"-start")]
    assert row["attempts"]==1 and row["sent"] is False and "expires_at" not in row


@pytest.mark.parametrize("options",[{"max_events":1001},{"max_events":0},{"timeout":46},{"timeout":0}])
def test_flush_limits_cannot_be_extended(options):
    with pytest.raises(ValueError): AuditOutbox(MemoryDocs(),Sink(),**options)


async def test_logging_global_resource_has_explicit_fixed_project():
    http=LoggingHTTP(); await CloudLoggingSink(request=http).write(event())
    body=json.loads(next(call[2] for call in http.calls if call[0]=="https://logging.googleapis.com/v2/entries:write"))
    assert body["resource"]=={"type":"global","labels":{"project_id":"example-project"}}


async def test_parallel_flush_can_duplicate_insertid_but_never_lose_event():
    import asyncio
    docs=MemoryDocs(); docs.atomic(lambda tx:enqueue(tx,event()))
    class ConcurrentSink(Sink):
        def __init__(self): super().__init__(); self.release=asyncio.Event()
        async def write(self,entry):
            self.events.append(deepcopy(entry))
            if len(self.events)==2: self.release.set()
            await asyncio.wait_for(self.release.wait(),1)
    sink=ConcurrentSink()
    results=await asyncio.gather(AuditOutbox(docs,sink,now=lambda:1000).flush(),AuditOutbox(docs,sink,now=lambda:2000).flush())
    assert results==[{"sent":1,"failed":0}]*2
    assert [entry["event_id"] for entry in sink.events]==[OP+"-start"]*2
    row=docs.docs[("audit_outbox",OP+"-start")]
    assert row["sent"] is True and row["attempts"]==2
    assert row["expires_at"] in [datetime.fromtimestamp(now+7*86400,timezone.utc) for now in (1000,2000)]


async def test_logging_http_error_never_exports_body_or_exception_context(caplog):
    class ForbiddenHTTP(LoggingHTTP):
        def __call__(self,url,**kwargs):
            if url=="https://logging.googleapis.com/v2/entries:write":
                return SimpleNamespace(status=403,data=b'private-google-response',headers={})
            return super().__call__(url,**kwargs)
    with pytest.raises(AuditSinkError) as caught: await CloudLoggingSink(request=ForbiddenHTTP()).write(event())
    assert caught.value.__context__ is None
    assert "private-google-response" not in str(caught.value)+caplog.text


async def test_store_read_failure_is_fixed_and_does_not_retain_original_exception():
    from audit_outbox import AuditStoreError
    class Unavailable:
        def atomic(self,callback): raise RuntimeError("private-firestore-response")
    with pytest.raises(AuditStoreError) as caught: await AuditOutbox(Unavailable(),Sink()).flush()
    assert caught.value.__context__ is None
    assert str(caught.value)=="Audit store unavailable"


async def test_product_logging_is_separate_from_spike():
    namespace = "a1d0bfe2-0331-47d0-9e82-33cb57858cd7"
    http = LoggingHTTP()
    sink = CloudLoggingSink(request=http, project_id="example-project", namespace=namespace)
    await sink.write(event())
    write = next(call for call in http.calls if call[0] == "https://logging.googleapis.com/v2/entries:write")
    assert json.loads(write[2])["logName"] == f"projects/example-project/logs/ga4-bridge-audit-{namespace}"


@pytest.mark.parametrize("namespace", ["nested/log", "A1D0BFE2-0331-47D0-9E82-33CB57858CD7", ""])
def test_product_logging_rejects_noncanonical_namespace(namespace):
    with pytest.raises(AuditSinkError):
        CloudLoggingSink(namespace=namespace)
