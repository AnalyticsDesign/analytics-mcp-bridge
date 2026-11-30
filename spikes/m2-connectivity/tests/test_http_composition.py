"""One HTTP application keeps MCP, browser administration and Scheduler separate."""
from types import SimpleNamespace
import json
from uuid import uuid4

import httpx2
import pytest
from admin_http import admin_routes
from audit_auth import audit_routes
from audit_maintenance import AuditMaintenance
from audit_outbox import AuditOutbox
from conftest import running
from definition_store import DefinitionStore
from gateway_mcp import create_gateway_mcp_app
from oauth_core import OAuthCore
from oauth_http import create_oauth_app
from operation_store import OperationStore
from test_admin_http import env as admin_env, ADMIN, BASE, ORIGIN
from test_audit_auth import signed
from test_gateway_mcp import Connector,Credentials,client,payload
from test_operation_store import VERIFIER
from tool_contracts import ROOT

@pytest.fixture
def composed(admin_env,signed):
    docs,identity,admin,executor,clock,read_calls,_=admin_env
    core=OAuthCore(docs,ORIGIN,now=lambda:clock[0]);definitions=DefinitionStore(now=lambda:clock[0])
    core.register_client('fixture','Fixture',['http://127.0.0.1/callback'],'none')
    ops=OperationStore(core,definitions,now=lambda:clock[0]);connector=Connector();credentials=Credentials()
    mcp=create_gateway_mcp_app(connector,ops,credentials)
    class Sink:
        def __init__(self):self.events=[]
        async def write(self,event):self.events.append(event)
    sink=Sink();maintenance=AuditMaintenance(ops,AuditOutbox(docs,sink,now=lambda:clock[0]))
    async def resource_reader(pid):read_calls.append(pid);return 'Fixture property'
    app=create_oauth_app(core,identity,SimpleNamespace(),mcp_app=mcp,extra_routes=[
        *admin_routes(executor,definitions,resource_reader=resource_reader),*audit_routes(maintenance,signed.verifier)])
    return SimpleNamespace(docs=docs,identity=identity,admin=admin,core=core,clock=clock,connector=connector,
        policy=ops,credentials=credentials,app=app,tokens={},sink=sink)

def admin_headers(env):
    return {'Host':'bridge.example','Cookie':'__Host-bridge_session='+env.admin['session'],
        'Origin':ORIGIN,'X-CSRF-Token':env.admin['csrf'],'Idempotency-Key':str(uuid4())}

def mint(env,uid):
    auth={'client_id':'fixture','redirect_uri':'http://127.0.0.1/callback','response_type':'code',
        'resource':env.core.resource,'scope':'bridge:read','state':'fixture','code_challenge':'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM','code_challenge_method':'S256'}
    code=env.core.issue_code(uid,env.core.validate_authorization(auth))
    return env.core.exchange_code(code,client_id='fixture',redirect_uri=auth['redirect_uri'],resource=env.core.resource,verifier=VERIFIER)['access_token']

async def test_browser_admin_can_publish_optional_context_read_by_registered_user_then_suspend(composed):
    env=composed
    async with running(env.app) as url,httpx2.AsyncClient(base_url=url[:-4],trust_env=False) as browser:
        h=admin_headers(env)
        created=await browser.post(BASE+'/users',headers=h,json={'email':'reader@gmail.com','role':'user'})
        assert created.status_code==201
        uid=created.json()['data']['user']['id']
        reader=env.identity.login_verified({**ADMIN,'email':'reader@gmail.com','sub':'fixture-reader'})
        env.tokens['alice']=mint(env,uid)
        published=await browser.put(BASE+'/resources/ga4-main/ga4_property/123',headers=admin_headers(env),json={'expected_revision':0,'published':True})
        assert published.status_code==200
        async with client(url,env) as mcp:
            assert payload(await mcp.call_tool('bridge_get_context',{'property_id':'123'}))['status']=='not_configured'
            document=json.loads((ROOT/'config/examples/company-definition.json').read_text())
            imported=await browser.post(BASE+'/definition-versions',json=document,headers=admin_headers(env))
            vid=imported.json()['data']['version_id']
            response=await browser.post(BASE+'/definition-streams/company/publications',headers=admin_headers(env),json={'version_id':vid,'expected_revision':0,'action':'publish'})
            assert response.status_code==200
            context=payload(await mcp.call_tool('bridge_get_context',{'property_id':'123'}))
            assert context['data']['company']['document']==document
            assert context['data']['property'] is None
        assert (await browser.get(BASE+'/users',headers={'Host':'bridge.example','Authorization':'Bearer '+env.tokens['alice']})).status_code==401
        assert (await browser.get(BASE+'/users',headers={'Host':'bridge.example','Cookie':'__Host-bridge_session='+reader['session']})).status_code==403
        assert (await browser.post('/internal/audit-flush',headers=h)).status_code==401
        response=await browser.patch(BASE+'/users/'+uid,headers=admin_headers(env),json={'expected_revision':2,'status':'suspended'})
        assert response.status_code==200
        response=await browser.post('/mcp',headers={'Host':'bridge.example','Authorization':'Bearer '+env.tokens['alice'],'Accept':'application/json, text/event-stream'},json={'jsonrpc':'2.0','id':1,'method':'tools/list'})
        assert response.status_code in (401,403)
        assert (await browser.get(BASE+'/users',headers={'Host':'bridge.example','Cookie':'__Host-bridge_session='+reader['session']})).status_code==401
    assert env.connector.calls==[]
    events=[record['event'] for (bucket,key),record in env.docs.docs.items() if bucket=='audit_outbox']
    assert all('reader@gmail.com' not in json.dumps(event) for event in events)
    assert next(e for e in events if e['action']=='resource_update')['target_id']=='123'
    assert next(e for e in events if e['action']=='definition_publish')['target_id']=='company'


def test_reserved_http_route_cannot_be_shadowed(composed):
    from starlette.routing import Route
    env=composed
    with pytest.raises(ValueError,match='Conflicting HTTP route'):
        create_oauth_app(env.core,env.identity,SimpleNamespace(),mcp_app=env.app.mcp_app,
            extra_routes=[Route('/oauth/token',lambda request:None)])
