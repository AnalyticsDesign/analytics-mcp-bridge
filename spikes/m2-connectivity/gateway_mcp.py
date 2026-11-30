"""Profile-aware MCP publication with shared transactional admission and terminal audit."""
import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
import json
import time
from uuid import uuid4

from mcp import types
from mcp.server.lowlevel import Server
from mcp.shared.exceptions import MCPError
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.responses import JSONResponse

from fixed_catalog import ReplayedJob
from ga4_connector import context_result
from execution_state import track_execution
from tool_contracts import MAX_RESULT_BYTES, FixedContracts, ToolContracts, ToolFailure, ToolInputError

_prepared = ContextVar('gateway_prepared_operation',default=None)
_cleanup_tasks = set()
_ERROR_CODES = {
    'VERSION_UNAVAILABLE','OPERATION_UNAVAILABLE','RESOURCE_NOT_ALLOWED','UPSTREAM_PERMISSION_DENIED','UPSTREAM_UNAUTHENTICATED',
    'RATE_LIMITED','UPSTREAM_QUOTA_EXCEEDED','UPSTREAM_UNAVAILABLE','DEADLINE_EXCEEDED',
    'STORE_UNAVAILABLE','AUDIT_UNAVAILABLE','RESULT_TOO_LARGE','INVALID_ARGUMENT','UPSTREAM_INVALID_ARGUMENT',
}

@dataclass
class Prepared:
    name: str
    arguments: dict
    request_id: str
    deadline: float
    receipt: object = None
    error: ToolFailure | None = None
    finished: bool = False
    replay: ReplayedJob | None = None

def _unique(pairs):
    value={}
    for key,item in pairs:
        if key in value: raise ValueError('Duplicate JSON key')
        value[key]=item
    return value

def _nonfinite(value): raise ValueError('Invalid JSON number')

async def _abandon(policy,receipt):
    try: await asyncio.to_thread(policy.abandon,receipt)
    except Exception: pass  # The durable lease index lets the Scheduler retry.

async def _cleanup(policy,receipt,deadline):
    task=asyncio.create_task(_abandon(policy,receipt))
    _cleanup_tasks.add(task)
    task.add_done_callback(_cleanup_tasks.discard)
    # Never extend the request's total budget for best-effort cleanup. The
    # durable lease index remains the recovery path after a DB timeout.
    remaining=deadline-time.monotonic()
    if remaining<=0: return
    try:
        async with asyncio.timeout(min(5,remaining)): await asyncio.shield(task)
    except (TimeoutError,asyncio.CancelledError): pass

class ToolProfiles:
    """The active profile owns shared names. Fixed users can still call distinct legacy names."""
    def __init__(self, legacy, fixed, users):
        self.legacy, self.fixed = legacy, fixed
        self.users = None if users is None else frozenset(users)
        self.active = ContextVar('gateway_tool_profile', default=legacy)

    def for_user(self, user_id):
        if self.fixed is not None and (self.users is None or user_id in self.users):
            return self.fixed
        return self.legacy

    def for_call(self, name):
        active = self.active.get()
        return active if name in active.inputs else self.legacy


class GatewayMCPApp:
    def __init__(self,app,connector,credential_provider,policy,profiles,ga4_enabled):
        self.ga4_enabled = ga4_enabled
        self.app,self.connector,self.credential_provider=app,connector,credential_provider
        self.policy,self.profiles=policy,profiles
        self._ready=False
        self._lifecycle_app=Starlette(lifespan=lambda app:self.lifespan())

    @asynccontextmanager
    async def lifespan(self):
        self._ready=False;deadline=time.monotonic()+120
        try:
            async with asyncio.timeout(max(0,deadline-time.monotonic())):
                if await asyncio.to_thread(self.ga4_enabled):
                    credential=await self.credential_provider.get('ga4-main')
                    if not isinstance(credential,str) or not credential: raise ValueError()
                    if not await self.connector.ready(credential,deadline): raise ValueError()
        except Exception: raise RuntimeError('Gateway startup verification failed') from None
        async with self.app.router.lifespan_context(self.app):
            self._ready=True
            try: yield
            finally: self._ready=False

    async def _prepare(self,scope,receive,token):
        if scope.get('method')!='POST': return None,receive,None
        deadline=scope.get('bridge_deadline',time.monotonic()+120)
        body=b''
        async with asyncio.timeout(max(0,deadline-time.monotonic())):
            while True:
                message=await receive()
                if message['type']=='http.disconnect': return None,receive,499
                body+=message.get('body',b'')
                if len(body)>1024*1024: return None,receive,413
                if not message.get('more_body',False): break
        delivered=False
        async def replay():
            nonlocal delivered
            if delivered: return await receive()
            delivered=True
            return {'type':'http.request','body':body,'more_body':False}
        try:
            rpc=json.loads(body,object_pairs_hook=_unique,parse_constant=_nonfinite)
        except (ValueError,UnicodeError): return None,replay,400
        if not isinstance(rpc,dict): return None,replay,None
        rpc_id=rpc.get('id')
        if type(rpc_id) is str and len(rpc_id.encode())>256: return None,replay,400
        if type(rpc_id) is int and not -(2**63)<=rpc_id<2**63: return None,replay,400
        params=rpc.get('params')
        content_types=[v.decode('latin-1').split(';')[0].strip().lower() for k,v in scope['headers'] if k.lower()==b'content-type']
        if (content_types!=['application/json'] or rpc.get('jsonrpc')!='2.0' or rpc.get('method')!='tools/call'
                or type(rpc_id) not in (str,int) or not isinstance(params,dict)):
            return None,replay,None
        try:
            parsed=types.CallToolRequest.model_validate(rpc)
            name=parsed.params.name;arguments=parsed.params.arguments or {}
            contracts = self.profiles.for_call(name)
            contracts.validate_input(name,arguments)
        except (ToolInputError,TypeError,ValidationError): return None,replay,None
        prepared=Prepared(name,arguments,str(uuid4()),deadline)
        try:
            async with asyncio.timeout(max(0,deadline-time.monotonic())):
                options = {"connection_id": arguments["connection_id"]} if name.startswith("bigquery_") else {}
                if isinstance(contracts, FixedContracts):
                    options = {'fixed_arguments': arguments, 'connection_id': arguments.get('connection_id')}
                if name == "bridge_search_resources":
                    options = {"resource_filter": arguments}
                prepared.receipt=await asyncio.to_thread(self.policy.admit,token,arguments.get('property_id'),
                                                         name,prepared.request_id,**options)
                if isinstance(prepared.receipt, ReplayedJob):
                    prepared.replay = prepared.receipt
                    prepared.receipt = None
        except ToolFailure as exc:
            if exc.code in {'STORE_UNAVAILABLE','AUDIT_UNAVAILABLE'}: return None,replay,503
            prepared.error=exc
        # OAuthError is handled by the outer per-request authentication boundary.
        return prepared,replay,None

    async def __call__(self,scope,receive,send):
        if scope['type']=='lifespan': return await self._lifecycle_app(scope,receive,send)
        if scope['type']!='http': return await self.app(scope,receive,send)
        actor=scope.get('bridge_actor')
        headers=[v for k,v in scope.get('headers',[]) if k.lower()==b'authorization']
        parts=headers[0].decode('latin-1').split() if len(headers)==1 else []
        if not isinstance(actor,dict) or not actor.get('user_id') or len(parts)!=2 or parts[0].lower()!='bearer':
            return await JSONResponse({'error':'UNAUTHENTICATED'},status_code=401)(scope,receive,send)
        if not self._ready:
            return await JSONResponse({'error':'UPSTREAM_UNAVAILABLE'},status_code=503)(scope,receive,send)
        prepared=None;marker=None
        profile_token = self.profiles.active.set(self.profiles.for_user(actor['user_id']))
        try:
            try: prepared,receive,status=await self._prepare(scope,receive,parts[1])
            except TimeoutError: status=503
            except ToolFailure: status=503
            if status:
                code='STORE_UNAVAILABLE' if status==503 else 'INVALID_ARGUMENT'
                return await JSONResponse({'error':code},status_code=status)(scope,receive,send)
            marker=_prepared.set(prepared)
            await self.app(scope,receive,send)
        finally:
            self.profiles.active.reset(profile_token)
            if marker is not None: _prepared.reset(marker)
            if prepared and prepared.receipt is not None and not prepared.finished:
                # Cancellation doesn't terminate upstream worker threads. Keep
                # leases until expiry even if unknown audit persistence fails.
                await _cleanup(self.policy,prepared.receipt,prepared.deadline)


def create_gateway_mcp_app(connector,policy,credential_provider,contracts=None,*,server_name='GA4 Bridge M2', ga4_enabled=lambda: True, bigquery=None, fixed_profile_user_ids=None):
    fixed = FixedContracts() if getattr(policy, 'fixed_catalog', None) is not None else None
    legacy = contracts or ToolContracts(bigquery=bigquery is not None)
    profiles = ToolProfiles(legacy, fixed, fixed_profile_user_ids)
    for method in ('admit','finish','abandon'):
        if not callable(getattr(policy,method,None)): raise ValueError('A transactional admission policy is required')
    published = {}
    for profile in (legacy, fixed):
        if profile is None:
            continue
        inventory = {}
        for tool in profile.tools():
            tool['outputSchema'] = {'type': 'object', **tool['outputSchema']}
            inventory[tool['name']] = types.Tool.model_validate(tool)
        published[profile] = inventory

    def failure(name,error,request_id):
        if not isinstance(error,ToolFailure) or error.code not in _ERROR_CODES: error=ToolFailure('UPSTREAM_UNAVAILABLE')
        return profiles.for_call(name).failure(name,error,request_id=request_id)

    def tool_result(name,value,request_id):
        response=types.CallToolResult(content=[types.TextContent(type='text',text=json.dumps(value,ensure_ascii=False,separators=(',',':')))],
            structured_content=None if isinstance(profiles.for_call(name), FixedContracts) and value.get('status') == 'error' else value,
            is_error=value.get('status')=='error')
        # Reserve room for the bounded RPC id and JSON-RPC response wrapper.
        if len(response.model_dump_json(by_alias=True,exclude_none=True).encode())>MAX_RESULT_BYTES-1024:
            return tool_result(name,failure(name,ToolFailure('RESULT_TOO_LARGE'),request_id),request_id)
        return response

    async def list_tools(ctx=None,params=None):
        profile = profiles.active.get()
        inventory = published[profile]
        if isinstance(profile, FixedContracts):
            return types.ListToolsResult(tools=list(inventory.values()))
        ga4 = await asyncio.to_thread(ga4_enabled)
        bq = bigquery is not None and await asyncio.to_thread(bigquery.enabled)
        tools = [tool for name, tool in inventory.items()
                 if (bq if name.startswith("bigquery_") else ga4 or name in {"bridge_list_connections", "bridge_list_resources", "bridge_search_resources"})]
        return types.ListToolsResult(tools=tools)

    async def execute(prepared):
        name,arguments,receipt=prepared.name,prepared.arguments,prepared.receipt
        if prepared.error: return failure(name,prepared.error,prepared.request_id)
        if prepared.replay is not None:
            return {'status': prepared.replay.status, 'warnings': [], 'result_ref': prepared.replay.result_ref}
        contracts = profiles.for_call(name)
        if isinstance(contracts, FixedContracts):
            try:
                receipt = replace(receipt, deadline=prepared.deadline)
                op = receipt.data_snapshot
                if name == 'bridge_run_operation':
                    value = await op.run(receipt, arguments['arguments'], arguments.get('request_key'))
                    if op.read is not None:
                        value = {**value, 'result_ref': receipt.result_ref or receipt.operation_id}
                elif name == 'bridge_get_result':
                    value = await op.read(receipt, arguments['result_ref'], arguments.get('cursor'), arguments.get('limit', 25))
                else:
                    value = op
                contracts.outputs[name].validate(value)
                return value
            except ToolFailure as exc:
                return failure(name, exc, prepared.request_id)
            except TimeoutError:
                return failure(name, ToolFailure('DEADLINE_EXCEEDED'), prepared.request_id)
            except Exception:
                return failure(name, ToolFailure('UPSTREAM_UNAVAILABLE'), prepared.request_id)
        if name.startswith("bigquery_"):
            try:
                data = await bigquery.execute(name, arguments, receipt)
                return contracts.success(name, data, request_id=prepared.request_id)
            except ToolFailure as exc:
                return failure(name, exc, prepared.request_id)
            except Exception:
                return failure(name, ToolFailure("UPSTREAM_UNAVAILABLE"), prepared.request_id)
        if name in {"bridge_list_connections", "bridge_list_resources", "bridge_search_resources"}:
            return contracts.success(name,receipt.data_snapshot,request_id=prepared.request_id)
        if name=='bridge_get_context':
            return context_result(contracts, receipt.data_snapshot, arguments['property_id'], prepared.request_id)
        try:
            credential=await credential_provider.get('ga4-main')
            if not isinstance(credential,str) or not credential: raise ValueError()
        except Exception: return failure(name,ToolFailure('UPSTREAM_UNAUTHENTICATED'),prepared.request_id)
        try:
            value=await connector.execute(name,arguments,credential,prepared.deadline,request_id=prepared.request_id)
            contracts.validate_output(name,value)
            return value
        except ToolFailure as exc: return failure(name,exc,prepared.request_id)
        except TimeoutError: return failure(name,ToolFailure('DEADLINE_EXCEEDED'),prepared.request_id)
        except Exception: return failure(name,ToolFailure('UPSTREAM_UNAVAILABLE'),prepared.request_id)

    async def call_tool(ctx,params):
        name,arguments=params.name,params.arguments or {}
        contracts = profiles.for_call(name)
        if name not in contracts.inputs:
            if name in {'bridge_search_operations', 'bridge_run_operation', 'bridge_get_result', 'bridge_list_connections'} and profiles.active.get() is legacy:
                raise MCPError(-32602, 'The legacy profile is active. Refresh the tool list and use a listed tool. '
                                       'For a BigQuery result use bigquery_results when listed, or retain the result_ref until the fixed profile returns.')
            raise MCPError(-32602,'Tool is not published')
        try: contracts.validate_input(name,arguments)
        except ToolInputError: raise MCPError(-32602,'Invalid arguments') from None
        prepared=_prepared.get()
        if prepared is None or prepared.name!=name or prepared.arguments!=arguments:
            # There is deliberately no legacy authorize-only bypass.
            request_id=str(uuid4())
            return tool_result(name,failure(name,ToolFailure('RESOURCE_NOT_ALLOWED'),request_id),request_id)
        try:
            async with asyncio.timeout(max(0,prepared.deadline-time.monotonic())):
                with track_execution() as evidence:
                    value=await execute(prepared)
                    response=tool_result(name,value,prepared.request_id)
                    if prepared.receipt is not None:
                        audit_value = response.structured_content
                        if isinstance(contracts, FixedContracts):
                            if response.is_error:
                                audit_value = json.loads(response.content[0].text)
                            else:
                                result = response.structured_content
                                audit_value = {'status': 'ok', 'reported_status': result.get('status')}
                                if prepared.receipt.property_id is not None:
                                    audit_value['data'] = {'sources': result.get('data', {}).get('sources', [])}
                        await asyncio.to_thread(policy.finish,prepared.receipt,audit_value,uncertain=evidence.uncertain)
                prepared.finished=True
                return response
        except TimeoutError:
            code='DEADLINE_EXCEEDED'
        except Exception:
            code='AUDIT_UNAVAILABLE'
        if prepared.receipt is not None:
            await _cleanup(policy,prepared.receipt,prepared.deadline)
        return tool_result(name,failure(name,ToolFailure(code),prepared.request_id),prepared.request_id)

    server=Server(name=server_name,on_list_tools=list_tools,on_call_tool=call_tool)
    return GatewayMCPApp(server.streamable_http_app(host='0.0.0.0',stateless_http=True,
        max_request_body_size=1024*1024),connector,credential_provider,policy,profiles,ga4_enabled)
