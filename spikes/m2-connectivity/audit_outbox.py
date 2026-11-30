"""固定fieldの監査event/outboxとmetadata identity専用Logging送信。"""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import json
import math
import re
import threading
import time
from types import SimpleNamespace
from uuid import UUID

from google.auth import compute_engine
import requests

LOG_NAME = "projects/example-project/logs/ga4-bridge-audit"
LOGGING_URL = "https://logging.googleapis.com/v2/entries:write"
MCP_ACTIONS = {"bridge_search_operations", "bridge_run_operation", "bridge_get_result", "bridge_list_connections", "bridge_search_resources", "bigquery_search_queries", "bigquery_run_query", "bigquery_submit", "bigquery_results", "bridge_list_resources", "bridge_get_context", "ga4_get_property", "ga4_run_report", "ga4_run_realtime_report", "ga4_list_key_events", "ga4_get_custom_definitions", "ga4_list_observed_events"}
ADMIN_ACTIONS = {"company_update", "query_draft", "query_publish", "query_unpublish", "query_preview", "connection_update", "user_invite", "user_update", "binding_approve", "binding_reject", "definition_import", "definition_publish", "definition_rollback", "definition_unpublish", "resource_update", "bootstrap_resource", "inventory_save", "recovery_reset"}
ERROR_CODES = {"VERSION_UNAVAILABLE", "OPERATION_UNAVAILABLE", "RESOURCE_NOT_ALLOWED", "UPSTREAM_PERMISSION_DENIED", "UPSTREAM_UNAUTHENTICATED", "RATE_LIMITED", "UPSTREAM_QUOTA_EXCEEDED", "UPSTREAM_UNAVAILABLE", "DEADLINE_EXCEEDED", "STORE_UNAVAILABLE", "AUDIT_UNAVAILABLE", "RESULT_TOO_LARGE", "INVALID_ARGUMENT", "UPSTREAM_INVALID_ARGUMENT"}
CHANGED_FIELDS = {"enabled", "role", "status", "display_name", "published", "definition", "revision"}
_REQUIRED = {"event_id", "operation_id", "actor_id", "action", "outcome", "timestamp"}
_OPTIONAL = {"resource_ref", "error_code", "duration_ms", "target_id", "changed_fields", "revision"}
_DIGITS = r"[1-9][0-9]{0,29}"


class AuditEventError(ValueError):
    def __init__(self): super().__init__("Invalid audit event")


class AuditSinkError(Exception):
    def __init__(self): super().__init__("Audit delivery unavailable")


class AuditStoreError(Exception):
    def __init__(self): super().__init__("Audit store unavailable")


def _uuid(value):
    try: return isinstance(value, str) and str(UUID(value)) == value
    except (ValueError, AttributeError): return False


def _utc_timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|\+00:00)", value): return False
    try: return datetime.fromisoformat(value).utcoffset().total_seconds() == 0
    except (ValueError, AttributeError): return False


def validate_event(event):
    """未知keyや自由文を落とすのではなく、event全体を拒否する。"""
    try:
        if type(event) is not dict or not _REQUIRED <= event.keys() or event.keys() - (_REQUIRED | _OPTIONAL): raise ValueError
        if not _uuid(event["operation_id"]): raise ValueError
        event_id = event["event_id"]
        if not isinstance(event_id, str) or not re.fullmatch(r"[0-9a-f-]{36}-(?:start|finish|admin)", event_id) or not _uuid(event_id.rsplit("-", 1)[0]): raise ValueError
        if not isinstance(event["actor_id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,150}", event["actor_id"]): raise ValueError
        if event["action"] not in MCP_ACTIONS | ADMIN_ACTIONS or event["outcome"] not in {"accepted", "completed", "failed", "unknown"}: raise ValueError
        suffix = "admin" if event["action"] in ADMIN_ACTIONS else "start" if event["outcome"] == "accepted" else "finish"
        if event_id != event["operation_id"] + "-" + suffix: raise ValueError
        if not _utc_timestamp(event["timestamp"]): raise ValueError
        if "resource_ref" in event:
            ref = event["resource_ref"]
            if type(ref) is not dict or set(ref) != {"connector_id", "kind", "external_id"} or ref["connector_id"] != "ga4-main" or ref["kind"] != "ga4_property" or not isinstance(ref["external_id"], str) or not re.fullmatch("properties/" + _DIGITS, ref["external_id"]): raise ValueError
        if "error_code" in event and event["error_code"] not in ERROR_CODES: raise ValueError
        for key in ("duration_ms", "revision"):
            if key in event and (type(event[key]) is not int or not (0 if key == "duration_ms" else 1) <= event[key] <= 2**53-1): raise ValueError
        if "target_id" in event:
            target = event["target_id"]
            if not isinstance(target, str): raise ValueError
            action = event["action"]
            connection_action = action in {"company_update", "connection_update", "query_draft",
                                           "query_publish", "query_unpublish", "query_preview"}
            if not (_uuid(target) or target == "company"
                    or re.fullmatch(r"(?:ga4-main:ga4_property:)?" + _DIGITS, target)
                    or (connection_action and re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", target))
                    or (action.startswith("definition_") and re.fullmatch(r"semantic:[0-9a-f]{64}", target))):
                raise ValueError
        if "changed_fields" in event:
            fields = event["changed_fields"]
            if type(fields) is not list or not all(isinstance(field, str) for field in fields) or len(fields) != len(set(fields)) or not set(fields) <= CHANGED_FIELDS: raise ValueError
    except (ValueError, TypeError, KeyError):
        pass
    else:
        return deepcopy(event)
    raise AuditEventError()


def make_event(*, operation_id, actor_id, action, outcome, timestamp, event_id=None, resource_ref=None, error_code=None, duration_ms=None, target_id=None, changed_fields=None, revision=None):
    suffix = "admin" if action in ADMIN_ACTIONS else "start" if outcome == "accepted" else "finish"
    event = {"event_id": event_id if event_id is not None else str(operation_id) + "-" + suffix,
        "operation_id": operation_id, "actor_id": actor_id, "action": action, "outcome": outcome, "timestamp": timestamp}
    optional = dict(resource_ref=resource_ref, error_code=error_code, duration_ms=duration_ms, target_id=target_id, changed_fields=changed_fields, revision=revision)
    event.update({key: value for key, value in optional.items() if value is not None})
    return validate_event(event)


def enqueue(tx, event):
    event = validate_event(event)
    existing = tx.get("audit_outbox", event["event_id"])
    if existing is not None:
        if existing.get("event") != event: raise AuditEventError()
        return
    tx.put("audit_outbox", event["event_id"], {"event": event, "sent": False, "attempts": 0})


class AuditOutbox:
    def __init__(self, store, sink, now=time.time, page_size=100, *, max_events=1000, timeout=45):
        if type(page_size) is not int or not 1 <= page_size <= 1000: raise ValueError("Invalid audit page size")
        if type(max_events) is not int or not 1 <= max_events <= 1000: raise ValueError("Invalid audit event cap")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 45: raise ValueError("Invalid audit timeout")
        self.store, self.sink, self.now, self.page_size = store, sink, now, page_size
        self.max_events, self.timeout = max_events, timeout

    def _begin(self, event_id, event):
        def begin(tx):
            current = tx.get("audit_outbox", event_id)
            if current is None or current.get("event") != event or current.get("sent") is not False: return False
            attempts = current.get("attempts", 0)
            if type(attempts) is not int or attempts < 0: return False
            row = {**current, "attempts": attempts + 1}
            row.pop("expires_at", None)
            tx.put("audit_outbox", event_id, row)
            return True
        return self.store.atomic(begin)

    def _mark(self, event_id, event):
        def save(tx):
            current = tx.get("audit_outbox", event_id)
            if current is None or current.get("event") != event: return False
            if current.get("sent") is True: return True
            if current.get("sent") is not False: return False
            tx.put("audit_outbox", event_id, {**current, "sent": True,
                "expires_at": datetime.fromtimestamp(self.now() + 7*86400, timezone.utc)})
            return True
        return self.store.atomic(save)

    async def flush(self):
        """最大1000件/45秒。未送信は残し、同一insertIdで再試行できる。"""
        counts = {"sent": 0, "failed": 0}
        deadline = time.monotonic() + self.timeout
        try:
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                await self._flush_pages(counts, deadline)
        except TimeoutError:
            pass
        return counts

    async def _flush_pages(self, counts, deadline):
        cursor = None; processed = 0
        while processed < self.max_events and time.monotonic() < deadline:
            limit = min(self.page_size, self.max_events - processed)
            try:
                rows = await asyncio.to_thread(self.store.atomic, lambda tx: tx.scan("audit_outbox", limit=limit, after=cursor, where=("sent", "==", False)))
            except Exception:
                rows = None
            if rows is None: raise AuditStoreError()
            if not rows: return
            for event_id, record in rows:
                if time.monotonic() >= deadline: return
                processed += 1
                # Count before awaiting: cancellation leaves this event failed
                # and unsent, while _begin preserves the actual attempt count.
                counts["failed"] += 1
                event = record.get("event")
                try:
                    if not await asyncio.to_thread(self._begin, event_id, event):
                        counts["failed"] -= 1
                        continue
                    validated = validate_event(event)
                    if validated["event_id"] != event_id: raise AuditEventError()
                    await self.sink.write(validated)
                    if await asyncio.to_thread(self._mark, event_id, event):
                        counts["failed"] -= 1
                        counts["sent"] += 1
                except Exception:
                    pass
            cursor = rows[-1][0]
            if len(rows) < limit: return


def quiet_request(url, method="GET", body=None, headers=None, timeout=None, **kwargs):
    """google-auth Request互換。ambient proxy/redirectと本文ログを使わない。"""
    with requests.Session() as session:
        session.trust_env = False
        response = session.request(method, url, data=body, headers=headers, timeout=5, allow_redirects=False, **kwargs)
        return SimpleNamespace(status=response.status_code, data=response.content, headers=response.headers)


class CloudLoggingSink:
    def __init__(self, *, source_credentials=None, request=None, project_id="example-project", namespace=None):
        source = source_credentials if source_credentials is not None else compute_engine.Credentials()
        if not isinstance(source, compute_engine.Credentials): raise AuditSinkError()
        self._source = source.with_scopes(["https://www.googleapis.com/auth/logging.write"]).with_universe_domain("googleapis.com")
        self._request = request if request is not None else quiet_request
        if not isinstance(project_id, str) or not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project_id):
            raise AuditSinkError()
        self._project_id = project_id
        if namespace is not None and (
            not isinstance(namespace, str)
            or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", namespace)
        ):
            raise AuditSinkError()
        suffix = "" if namespace is None else f"-{namespace}"
        self._log_name = f"projects/{project_id}/logs/ga4-bridge-audit{suffix}"
        self._lock = threading.Lock()

    def _bounded_request(self, *args, **kwargs):
        kwargs["timeout"] = 5
        try:
            response = self._request(*args, **kwargs)
            if response.status == 200: return response
        except Exception:
            pass
        # Abort before google-auth metadata retries/logging can expose a body.
        raise AuditSinkError()

    def _write(self, event):
        try:
            with self._lock:
                if not self._source.valid: self._source.refresh(self._bounded_request)
                if not isinstance(self._source.token, str) or not self._source.token: return False
                body = {"logName": self._log_name, "resource": {"type": "global", "labels": {"project_id": self._project_id}}, "entries": [{"insertId": event["event_id"], "timestamp": event["timestamp"], "jsonPayload": event}]}
                self._bounded_request(LOGGING_URL, method="POST", body=json.dumps(body, separators=(",", ":")).encode(),
                    headers={"authorization": "Bearer " + self._source.token, "content-type": "application/json"})
                return True
        except Exception:
            return False

    async def write(self, event):
        event = validate_event(event)
        if not await asyncio.to_thread(self._write, event): raise AuditSinkError()
