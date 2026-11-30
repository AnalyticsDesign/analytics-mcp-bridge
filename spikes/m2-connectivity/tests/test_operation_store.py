"""Admission is a shared transaction, rather than a per-process semaphore."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from uuid import uuid4

import pytest

from oauth_core import OAuthCore, OAuthError
from oauth_support import MemoryDocs
from operation_store import OperationStore
from tool_contracts import ToolFailure

ORIGIN = 'https://bridge.example'
VERIFIER = 'dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk'

class Clock:
    def __init__(self): self.value = 1_800_000_000.0
    def __call__(self): return self.value

class Definitions:
    def __init__(self): self.documents = {'company': None, 'property': None}
    def read_context(self, tx, property_id): return deepcopy(self.documents)

def setup(store=None, count=8):
    store = store or MemoryDocs(); clock = Clock()
    core = OAuthCore(store, ORIGIN, now=clock); definitions = Definitions()
    core.register_client('fixture', 'Fixture', ['http://127.0.0.1/callback'], 'none')
    tokens = []
    for i in range(count):
        uid = 'reader' + str(i)
        store.atomic(lambda tx,uid=uid: tx.put('users', uid, {'status':'active','binding_status':'bound','role':'user','token_version':1}))
        auth = core.validate_authorization({'client_id':'fixture','redirect_uri':'http://127.0.0.1/callback','response_type':'code',
            'resource':core.resource,'scope':'bridge:read','state':'fixture','code_challenge':'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM','code_challenge_method':'S256'})
        code = core.issue_code(uid, auth)
        tokens.append(core.exchange_code(code, client_id='fixture', redirect_uri=auth['redirect_uri'], resource=core.resource, verifier=VERIFIER)['access_token'])
    for pid in ('123','456','789','999'):
        store.atomic(lambda tx,pid=pid: tx.put('resources',pid,{'published':True,'revision':1,'display_name':'Fixture '+pid}))
    return store, core, definitions, clock, tokens

def admit(ops,token,pid='123',name='ga4_get_property'):
    return ops.admit(token,pid,name,str(uuid4()))

@pytest.fixture
def env():
    docs,core,definitions,clock,tokens=setup()
    return docs,OperationStore(core,definitions,now=clock),core,definitions,clock,tokens

def test_user_limit_is_shared_across_instances_and_finish_releases_only_its_slots(env):
    docs,ops,core,defs,clock,tokens=env
    restarted=OperationStore(core,defs,now=clock)
    receipts=[admit(instance,tokens[0]) for instance in (ops,restarted)]
    with pytest.raises(ToolFailure) as caught: admit(restarted,tokens[0])
    assert caught.value.code=='RATE_LIMITED' and caught.value.retry_after==150
    ops.finish(receipts[0], {'status':'ok'})
    assert admit(restarted,tokens[0]).operation_id
    assert len([d for (b,k),d in docs.docs.items() if b=='operations'])==3
    events=[d['event'] for (b,k),d in docs.docs.items() if b=='audit_outbox']
    assert len(events)==4 and sum(e['outcome']=='completed' for e in events)==1
    assert all(token not in str(docs.docs) for token in tokens)

def test_property_limit_survives_parallel_different_users(env):
    docs,ops,core,defs,clock,tokens=env
    def attempt(token):
        try: return admit(OperationStore(core,defs,now=clock),token)
        except ToolFailure as exc: return exc.code
    with ThreadPoolExecutor(max_workers=8) as pool: results=list(pool.map(attempt,tokens))
    assert sum(r=='RATE_LIMITED' for r in results if isinstance(r,str))==4
    assert len([d for (b,k),d in docs.docs.items() if b=='operations'])==4

def test_global_limit_is_shared_across_properties(env):
    docs,ops,core,defs,clock,tokens=env
    for i in range(12): admit(ops,tokens[i//2],('123','456','789')[i%3])
    with pytest.raises(ToolFailure) as caught: admit(ops,tokens[7],'999')
    assert caught.value.code=='RATE_LIMITED'

def test_abandon_does_not_free_uncertain_inflight_work_before_lease_expiry(env):
    docs,ops,core,defs,clock,tokens=env
    first,second=admit(ops,tokens[0]),admit(ops,tokens[0])
    ops.abandon(first)
    with pytest.raises(ToolFailure): admit(ops,tokens[0])
    clock.value+=149
    assert ops.reconcile_expired()==0
    clock.value+=1
    assert ops.reconcile_expired()==2
    replacement=admit(ops,tokens[0])
    # A worker finishing after expiry cannot release slots owned by replacement.
    ops.finish(first,{'status':'ok'})
    assert docs.atomic(lambda tx:tx.get('operations',first.operation_id))['status']=='unknown'
    active=[d for (b,k),d in docs.docs.items() if b=='admission_slots' and d['operation_id']==replacement.operation_id]
    assert len(active)==3
    assert ops.reconcile_expired()==0

def test_expired_slots_are_reusable_without_scheduler_and_old_finish_cannot_release_them(env):
    docs,ops,core,defs,clock,tokens=env
    first=admit(ops,tokens[0]); admit(ops,tokens[0]); clock.value+=151
    replacement=admit(ops,tokens[0]); ops.finish(first,{'status':'ok'})
    assert all(d['operation_id']!=first.operation_id for (b,k),d in docs.docs.items() if b=='admission_slots')
    assert len([d for (b,k),d in docs.docs.items() if b=='admission_slots' and d['operation_id']==replacement.operation_id])==3

def test_stop_or_unpublish_before_admission_never_creates_operation_or_outbox(env):
    docs,ops,core,defs,clock,tokens=env
    docs.atomic(lambda tx:tx.put('resources','123',{'published':False,'revision':2}))
    with pytest.raises(ToolFailure) as caught: admit(ops,tokens[0])
    assert caught.value.code=='RESOURCE_NOT_ALLOWED'
    def stop(tx):
        user=tx.get('users','reader0');tx.put('users','reader0',{**user,'status':'suspended','token_version':2})
    docs.atomic(stop)
    with pytest.raises(OAuthError): admit(ops,tokens[0],'456')
    assert not any(b in {'operations','admission_slots','audit_outbox'} for b,k in docs.docs)

def test_already_accepted_work_can_finish_after_stop_and_unpublish(env):
    docs,ops,core,defs,clock,tokens=env
    receipt=admit(ops,tokens[0])
    def stop(tx):
        user=tx.get('users','reader0');tx.put('users','reader0',{**user,'status':'suspended','token_version':2})
        tx.put('resources','123',{'published':False,'revision':2})
    docs.atomic(stop);ops.finish(receipt,{'status':'error','error':{'code':'UPSTREAM_PERMISSION_DENIED'}})
    row=docs.atomic(lambda tx:tx.get('operations',receipt.operation_id))
    assert row['status']=='failed'
    event=docs.atomic(lambda tx:tx.get('audit_outbox',receipt.operation_id+'-finish'))['event']
    assert event['error_code']=='UPSTREAM_PERMISSION_DENIED'

def test_context_and_resource_list_are_snapshots_of_acceptance(env):
    docs,ops,core,defs,clock,tokens=env
    defs.documents['company']={'fixture':'accepted'}
    receipt=admit(ops,tokens[0],name='bridge_get_context')
    defs.documents['company']={'fixture':'later'}
    assert receipt.data_snapshot['company']=={'fixture':'accepted'}
    listing=admit(ops,tokens[1],pid=None,name='bridge_list_resources')
    assert [r['property_id'] for r in listing.data_snapshot['resources']]==['123','456','789','999']
    assert all('published' not in r for r in listing.data_snapshot['resources'])

def test_operation_id_cannot_be_admitted_twice(env):
    docs,ops,core,defs,clock,tokens=env
    receipt=admit(ops,tokens[0])
    with pytest.raises(ToolFailure): ops.admit(tokens[0],'123','ga4_get_property',receipt.operation_id)
    assert len([d for (b,k),d in docs.docs.items() if b=='operations'])==1

def test_atomic_failure_during_start_or_finish_never_commits_partial_writes(env):
    docs,ops,core,defs,clock,tokens=env
    receipt=admit(ops,tokens[0]);before=deepcopy(docs.docs)
    original=docs.atomic
    def fail(callback):
        def run(tx): callback(tx);raise RuntimeError('fixture-private-body')
        return original(run)
    docs.atomic=fail
    with pytest.raises(ToolFailure) as caught: ops.finish(receipt,{'status':'ok'})
    assert caught.value.code=='AUDIT_UNAVAILABLE' and 'private' not in str(caught.value)
    assert docs.docs==before
    with pytest.raises(ToolFailure) as caught: admit(ops,tokens[1])
    assert caught.value.code=='STORE_UNAVAILABLE'
    assert docs.docs==before

@pytest.mark.parametrize('code',['DEADLINE_EXCEEDED','UPSTREAM_UNAVAILABLE','RESULT_TOO_LARGE'])
def test_uncertain_transport_result_keeps_lease_until_expiry(env,code):
    docs,ops,core,defs,clock,tokens=env
    receipt=admit(ops,tokens[0]);ops.finish(receipt,{'status':'error','error':{'code':code}})
    assert docs.atomic(lambda tx:tx.get('operations',receipt.operation_id))['status']=='unknown'
    assert len([r for (b,k),r in docs.docs.items() if b=='admission_slots'])==3
    clock.value+=150
    assert ops.reconcile_expired()==1
    assert not any(b=='admission_slots' for b,k in docs.docs)

def test_partial_inventory_with_uncertain_source_keeps_lease_but_can_return_data(env):
    docs,ops,core,defs,clock,tokens=env
    receipt=admit(ops,tokens[0],name='ga4_get_custom_definitions')
    ops.finish(receipt,{'status':'partial','data':{'sources':[{'error_code':'DEADLINE_EXCEEDED'}]}})
    assert docs.atomic(lambda tx:tx.get('operations',receipt.operation_id))['status']=='unknown'
    assert len([r for (b,k),r in docs.docs.items() if b=='admission_slots'])==3


def test_disabled_ga4_connection_hides_resources_and_rejects_new_calls(env):
    docs, ops, _, _, _, tokens = env
    docs.atomic(lambda tx: tx.put("connections", "ga4-main", {"enabled": False}))
    listing = admit(ops, tokens[0], None, "bridge_list_resources")
    assert listing.data_snapshot == {"resources": []}
    with pytest.raises(ToolFailure) as error:
        admit(ops, tokens[0])
    assert error.value.code == "RESOURCE_NOT_ALLOWED"


def test_bq_admission_enforces_selected_connection_and_current_user(env):
    docs, ops, _, _, _, tokens = env
    config = {"kind": "bigquery", "enabled": True, "acl_state": "verified", "scope_revision": 1,
              "free_account": "fixture-sa", "published_views": []}
    docs.atomic(lambda tx: tx.put("connections", "sales", config))
    receipt = ops.admit(tokens[0], None, "bigquery_submit", str(uuid4()), connection_id="sales")
    assert receipt.data_snapshot["connection_id"] == "sales"
    ops.finish(receipt, {"status": "ok"})
    with pytest.raises(ToolFailure):
        ops.admit(tokens[0], None, "bigquery_submit", str(uuid4()), connection_id="other")
    docs.atomic(lambda tx: tx.put("connections", "sales", {**config, "enabled": False}))
    with pytest.raises(ToolFailure):
        ops.admit(tokens[0], None, "bigquery_results", str(uuid4()), connection_id="sales")


def test_common_company_search_rechecks_publication_at_admission(env):
    from company_resources import CompanyResources
    docs, ops, _, _, _, tokens = env
    resource = {"connection_id":"ga4-main","kind":"ga4_property","external_id":"properties/123"}
    docs.atomic(lambda tx: CompanyResources.save(tx,"x","Example",0))
    docs.atomic(lambda tx: CompanyResources.link(tx,"x",resource,True,1))
    def search():
        receipt = ops.admit(tokens[0], None, "bridge_search_resources", str(uuid4()), resource_filter={"company_id":"x"})
        ops.finish(receipt,{"status":"ok"})
        return receipt.data_snapshot
    assert search() == {"resources":[resource]}
    docs.atomic(lambda tx:tx.put("resources","123",{"published":False}))
    assert search() == {"resources":[]}


def test_enabled_connection_is_discoverable_before_first_public_view(env):
    docs, ops, _, _, _, tokens = env
    for key, flag in [("saved-only",True),("hidden",False)]:
        docs.atomic(lambda tx:tx.put("connections",key,{"kind":"bigquery","enabled":flag,"published_views":[]}))
    result = ops.admit(tokens[0],None,"bridge_list_connections",str(uuid4()))
    assert result.data_snapshot["connections"] == [{"connection_id":"ga4-main","kind":"ga4"},
                                                    {"connection_id":"saved-only","kind":"bigquery"}]
