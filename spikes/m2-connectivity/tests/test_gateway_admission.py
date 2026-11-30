"""Real SDK runs only after a committed admission, and success after finish audit."""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace

import httpx2
import pytest
from conftest import running
from gateway_mcp import create_gateway_mcp_app
from identity_core import IdentityCore
from oauth_http import create_oauth_app
from operation_store import OperationStore
from test_operation_store import setup, ORIGIN
from test_gateway_mcp import Credentials, Connector, client, payload
from tool_contracts import ToolFailure

@pytest.fixture
def env():
    docs,core,definitions,clock,tokens=setup()
    ops=OperationStore(core,definitions,now=clock);credentials=Credentials();connector=Connector()
    mcp=create_gateway_mcp_app(connector,ops,credentials)
    return SimpleNamespace(docs=docs,core=core,definitions=definitions,clock=clock,policy=ops,
        credentials=credentials,connector=connector,tokens={'alice':tokens[0],'bob':tokens[1]},
        app=create_oauth_app(core,IdentityCore(docs,ORIGIN,now=clock),SimpleNamespace(),mcp_app=mcp))

async def post(url,env):
    async with httpx2.AsyncClient(headers={'Host':'bridge.example','Authorization':'Bearer '+env.tokens['alice'],
        'Accept':'application/json, text/event-stream'},trust_env=False) as http:
        return await http.post(url,json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'ga4_get_property','arguments':{'property_id':'123'}}})

async def test_real_store_commits_start_before_ga_and_finish_before_return(env):
    original=env.connector.execute
    async def execute(*args,**kwargs):
        operation=env.docs.atomic(lambda tx:tx.get('operations',kwargs['request_id']))
        assert operation['status']=='accepted'
        assert env.docs.atomic(lambda tx:tx.get('audit_outbox',kwargs['request_id']+'-start'))['sent'] is False
        return await original(*args,**kwargs)
    env.connector.execute=execute
    async with running(env.app) as url,client(url,env) as mcp:
        result=payload(await mcp.call_tool('ga4_get_property',{'property_id':'123'}))
        assert result['status']=='ok'
        operation=env.docs.atomic(lambda tx:tx.get('operations',result['request_id']))
        assert operation['status']=='completed'
        assert env.docs.atomic(lambda tx:tx.get('audit_outbox',result['request_id']+'-finish'))['event']['outcome']=='completed'
    assert not any(b in {'admission_slots','operation_leases'} for b,k in env.docs.docs)

async def test_accept_db_failure_returns_http503_without_ga_or_tool_audit(env):
    original=env.policy.admit
    def failure(*args): raise ToolFailure('STORE_UNAVAILABLE')
    env.policy.admit=failure
    async with running(env.app) as url:
        response=await post(url,env)
        assert response.status_code==503 and response.json()=={'error':'STORE_UNAVAILABLE'}
    assert env.connector.calls==[]
    assert not any(b in {'operations','audit_outbox'} for b,k in env.docs.docs)

async def test_finish_db_failure_never_returns_success_data(env):
    def fail(*args): raise ToolFailure('AUDIT_UNAVAILABLE')
    env.policy.finish=fail
    async with running(env.app) as url,client(url,env) as mcp:
        response=await mcp.call_tool('ga4_get_property',{'property_id':'123'})
        assert response.is_error and payload(response)['error']['code']=='AUDIT_UNAVAILABLE'
        assert 'data' not in payload(response)
    rows=[d for (b,k),d in env.docs.docs.items() if b=='operations']
    assert len(rows)==1 and rows[0]['status']=='unknown'
    assert len([d for (b,k),d in env.docs.docs.items() if b=='admission_slots'])==3

async def test_rate_limit_prevents_provider_and_upstream_but_other_user_can_run(env):
    env.policy.admit(env.tokens['alice'],'123','ga4_get_property','00000000-0000-4000-8000-000000000001')
    env.policy.admit(env.tokens['alice'],'123','ga4_get_property','00000000-0000-4000-8000-000000000002')
    async with running(env.app) as url:
        async with client(url,env) as mcp:
            response=await mcp.call_tool('ga4_get_property',{'property_id':'123'})
            assert payload(response)['error']['code']=='RATE_LIMITED'
            assert payload(response)['error']['retry_after_seconds']==150
            assert env.connector.calls==[] and env.credentials.calls==['ga4-main']
        async with client(url,env,user='bob') as mcp:
            assert payload(await mcp.call_tool('ga4_get_property',{'property_id':'123'}))['status']=='ok'

async def test_stop_after_accepted_allows_that_operation_but_refuses_next(env):
    original=env.connector.execute
    async def execute(*args,**kwargs):
        def stop(tx):
            user=tx.get('users','reader0');tx.put('users','reader0',{**user,'status':'suspended','token_version':2})
        env.docs.atomic(stop)
        return await original(*args,**kwargs)
    env.connector.execute=execute
    async with running(env.app) as url:
        async with client(url,env) as mcp:
            await mcp.list_tools()
            assert payload(await mcp.call_tool('ga4_get_property',{'property_id':'123'}))['status']=='ok'
        response=await post(url,env)
        assert response.status_code in (401,403)
    assert len(env.connector.calls)==1

async def test_list_and_context_acceptance_are_audited_without_ga_calls(env):
    async with running(env.app) as url,client(url,env) as mcp:
        listing=payload(await mcp.call_tool('bridge_list_resources',{}))
        context=payload(await mcp.call_tool('bridge_get_context',{'property_id':'123'}))
        assert len(listing['data']['resources'])==4 and context['status']=='not_configured'
    assert env.connector.calls==[] and len([d for (b,k),d in env.docs.docs.items() if b=='audit_outbox'])==4

@pytest.mark.parametrize('error',[TimeoutError('private-upstream'),ToolFailure('DEADLINE_EXCEEDED'),ToolFailure('UPSTREAM_UNAVAILABLE')])
async def test_connector_uncertain_failure_keeps_distributed_slots(env,error):
    env.connector.failure=error
    async with running(env.app) as url,client(url,env) as mcp:
        response=await mcp.call_tool('ga4_get_property',{'property_id':'123'})
        assert response.is_error and payload(response)['error']['code'] in {'DEADLINE_EXCEEDED','UPSTREAM_UNAVAILABLE'}
    operations=[r for (b,k),r in env.docs.docs.items() if b=='operations']
    assert len(operations)==1 and operations[0]['status']=='unknown'
    assert len([r for (b,k),r in env.docs.docs.items() if b=='admission_slots'])==3

async def test_whole_deadline_leaves_uncertain_background_work_leased(env):
    import threading
    import time
    worker_started=threading.Event();release_worker=threading.Event();worker_done=threading.Event()
    abandoned=asyncio.Event();loop=asyncio.get_running_loop();original_abandon=env.policy.abandon
    def abandon(receipt):
        try: return original_abandon(receipt)
        finally:loop.call_soon_threadsafe(abandoned.set)
    env.policy.abandon=abandon
    def work():
        worker_started.set()
        try: release_worker.wait(timeout=5)
        finally: worker_done.set()
    async def execute(*args,**kwargs):await asyncio.to_thread(work)
    env.connector.execute=execute
    original=env.app.mcp_app
    class ShortMCP:
        def lifespan(self):return original.lifespan()
        async def __call__(self,scope,receive,send):
            return await original({**scope,'bridge_deadline':time.monotonic()+0.05},receive,send)
    env.app.mcp_app=ShortMCP()
    try:
        async with running(env.app) as url,client(url,env) as mcp:
            response=await mcp.call_tool('ga4_get_property',{'property_id':'123'})
            assert payload(response)['error']['code']=='DEADLINE_EXCEEDED'
            await asyncio.wait_for(abandoned.wait(),2)
            assert worker_started.is_set() and not worker_done.is_set()
            assert len([r for (b,k),r in env.docs.docs.items() if b=='admission_slots'])==3
    finally:
        release_worker.set()
        await asyncio.to_thread(worker_done.wait,2)

@pytest.mark.parametrize('count',[300,550])
async def test_partial_timeout_size_replacement_cannot_release_slots(env,count):
    from tool_contracts import ToolContracts
    from test_gateway_mcp import EXAMPLES
    async def execute(name,args,credential,deadline,*,request_id):
        value=deepcopy(EXAMPLES[name]['output'])
        data=value['data'];data['property_id']=args['property_id']
        data['registered_dimensions']=[{'name':'properties/123/customDimensions/'+str(i+1),'parameter_name':'fixture',
            'scope':'EVENT','display_name':'Fixture','description':'x'*4000} for i in range(count)]
        data['sources'][1].update(complete=False,error_code='DEADLINE_EXCEEDED')
        return ToolContracts().success(name,data,status='partial',request_id=request_id)
    env.connector.execute=execute
    async with running(env.app) as url,client(url,env) as mcp:
        response=await mcp.call_tool('ga4_get_custom_definitions',{'property_id':'123'})
        assert payload(response)['error']['code']=='RESULT_TOO_LARGE'
    assert len([r for (b,k),r in env.docs.docs.items() if b=='admission_slots'])==3
    assert next(r for (b,k),r in env.docs.docs.items() if b=='operations')['status']=='unknown'

async def test_success_after_uncertain_attempt_keeps_lease_from_internal_evidence(env):
    from execution_state import mark_uncertain
    original=env.connector.execute
    async def execute(*args,**kwargs):
        mark_uncertain()
        return await original(*args,**kwargs)
    env.connector.execute=execute
    async with running(env.app) as url,client(url,env) as mcp:
        assert payload(await mcp.call_tool('ga4_get_property',{'property_id':'123'}))['status']=='ok'
    assert next(r for (b,k),r in env.docs.docs.items() if b=='operations')['status']=='unknown'
    assert len([r for (b,k),r in env.docs.docs.items() if b=='admission_slots'])==3
