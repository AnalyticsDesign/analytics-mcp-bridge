"""The scheduled HTTP path reconciles crash leases before flushing audit."""
from types import SimpleNamespace
from uuid import uuid4

import httpx2
import pytest
from audit_auth import audit_routes
from audit_maintenance import AuditMaintenance
from audit_outbox import AuditOutbox
from definition_store import DefinitionStore
from identity_core import IdentityCore
from oauth_http import create_oauth_app
from operation_store import OperationStore
from test_audit_auth import signed
from test_gateway_mcp import Connector,Credentials
from gateway_mcp import create_gateway_mcp_app
from test_operation_store import setup,ORIGIN

class Sink:
    def __init__(self):self.events=[]
    async def write(self,event):self.events.append(event)

@pytest.fixture
def env():
    docs,core,defs,clock,tokens=setup()
    ops=OperationStore(core,defs,now=clock);sink=Sink();outbox=AuditOutbox(docs,sink,now=clock)
    return SimpleNamespace(docs=docs,core=core,ops=ops,sink=sink,outbox=outbox,clock=clock,tokens=tokens)

async def test_scheduler_http_recovers_crash_then_flushes_start_and_unknown(env,signed):
    receipt=env.ops.admit(env.tokens[0],'123','ga4_get_property',str(uuid4()))
    env.clock.value+=150
    maintenance=AuditMaintenance(env.ops,env.outbox)
    mcp=create_gateway_mcp_app(Connector(),env.ops,Credentials())
    app=create_oauth_app(env.core,IdentityCore(env.docs,ORIGIN,now=env.clock),SimpleNamespace(),mcp_app=mcp,
        extra_routes=audit_routes(maintenance,signed.verifier))
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),base_url=ORIGIN) as http:
        # Neither a legitimate MCP token nor a browser cookie may do maintenance.
        for headers in [{'Authorization':'Bearer '+env.tokens[0]},{'Cookie':'__Host-bridge_session=anything'}]:
            assert (await http.post('/internal/audit-flush',headers=headers)).status_code==401
        assert env.docs.atomic(lambda tx:tx.get('operations',receipt.operation_id))['status']=='accepted'
        response=await http.post('/internal/audit-flush',headers={'Authorization':'Bearer '+signed.token()})
        assert response.status_code==200 and response.json()=={'reconciled':1,'sent':2,'failed':0}
    assert [e['outcome'] for e in sorted(env.sink.events,key=lambda e:e['timestamp'])]==['accepted','unknown']
    assert not any(bucket in {'admission_slots','operation_leases'} for bucket,key in env.docs.docs)

async def test_recovery_failure_prevents_flush_and_returns_fixed_error(env,signed):
    def failure(**kwargs):raise RuntimeError('private-database-body')
    env.ops.reconcile_expired=failure
    maintenance=AuditMaintenance(env.ops,env.outbox)
    from starlette.applications import Starlette
    app=Starlette(routes=audit_routes(maintenance,signed.verifier))
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),base_url=ORIGIN) as http:
        response=await http.post('/internal/audit-flush',headers={'Authorization':'Bearer '+signed.token()})
        assert response.status_code==503 and response.json()=={'error':'AUDIT_UNAVAILABLE'}
        assert env.sink.events==[] and 'private' not in response.text
