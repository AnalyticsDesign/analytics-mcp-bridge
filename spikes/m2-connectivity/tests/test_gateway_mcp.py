"""Real SDK/HTTP/OAuth boundary; only GA/backend calls are local fixtures."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from operation_store import Receipt

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
import pytest

from bridge_probe import AccessDenied
from conftest import running
from gateway_mcp import create_gateway_mcp_app
from identity_core import IdentityCore
from oauth_core import OAuthCore
from oauth_http import create_oauth_app
from oauth_support import MemoryDocs
from tool_contracts import ToolContracts, ToolFailure

ORIGIN = "https://bridge.example"
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
EXAMPLES = json.loads((Path(__file__).resolve().parents[3] / "config/examples/mcp-exchanges.json").read_text())
GA_NAMES = {"ga4_get_property", "ga4_run_report", "ga4_run_realtime_report", "ga4_list_key_events", "ga4_get_custom_definitions", "ga4_list_observed_events"}


def company(name):
    return {"version_id": "00000000-0000-4000-8000-000000000001", "publication_revision": 1,
            "published_at": "2026-11-17T00:00:00Z", "document": {"schema_version": "1.0", "document_kind": "company",
            "company": {"name": name, "business_context": "Reference data only"}}}


class Policy:
    def __init__(self, core):
        self.core = core; self.calls = []; self.documents = {"company": None, "property": None}
        self.user_context = False; self.barrier = None; self.failure = None
    def authorize(self, token, property_id=None):
        if self.failure: raise ToolFailure("STORE_UNAVAILABLE")
        actor = self.core.authenticate(token)
        self.calls.append((actor["user_id"], property_id, threading.get_ident()))
        if self.barrier and property_id: self.barrier.wait(timeout=3)
        if property_id not in (None, "123456789", "222"): raise ToolFailure("RESOURCE_NOT_ALLOWED")
        return actor
    def admit(self, token, property_id, name, request_id):
        actor = self.authorize(token, property_id)
        snapshot = None
        if name == "bridge_list_resources": snapshot = {"resources": self.resources()}
        if name == "bridge_get_context": snapshot = self.context(token, property_id)
        return Receipt(request_id, actor["user_id"], property_id, (), time.time()+150, snapshot)
    def finish(self, receipt, value, *, uncertain=False): pass
    def abandon(self, receipt): pass
    def resources(self):
        return deepcopy(EXAMPLES["bridge_list_resources"]["output"]["data"]["resources"])
    def context(self, token, property_id):
        if self.user_context:
            return {"company": company(self.core.authenticate(token)["user_id"]), "property": None}
        return deepcopy(self.documents)


class Credentials:
    def __init__(self): self.calls = []; self.failure = None
    async def get(self, name):
        self.calls.append(name)
        if self.failure: raise self.failure
        return "fixture-fixed-ga-credential"


class Connector:
    def __init__(self):
        self.calls = []; self.failure = None; self.large = False
        self.ready_calls = []; self.ready_failure = None
    async def ready(self, credential, deadline):
        self.ready_calls.append((credential, deadline))
        if self.ready_failure: raise self.ready_failure
        return {"required_tools": 5, "additional_tools": []}
    async def execute(self, name, args, token, deadline, *, request_id):
        self.calls.append((name, deepcopy(args), token, deadline, request_id))
        await asyncio.sleep(0.001)
        if self.failure: raise self.failure
        output = deepcopy(EXAMPLES[name]["output"])
        output["request_id"] = request_id
        output["data"]["property_id"] = args["property_id"]
        if self.large: output["data"]["property"] = {"large": "x" * 1_100_000}
        return output


@pytest.fixture
def env():
    docs = MemoryDocs(); core = OAuthCore(docs, ORIGIN)
    identity = IdentityCore(docs, ORIGIN)
    core.register_client("fixture", "Fixture", ["http://127.0.0.1/callback"], "none")
    tokens = {}
    for user in ("alice", "bob"):
        docs.atomic(lambda tx, user=user: tx.put("users", user, {"status": "active", "token_version": 1, "role": "user", "binding_status": "bound"}))
        params = {"response_type": "code", "client_id": "fixture", "redirect_uri": "http://127.0.0.1/callback", "resource": core.resource,
            "scope": "bridge:read", "state": "test-state", "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM", "code_challenge_method": "S256"}
        code = core.issue_code(user, core.validate_authorization(params))
        tokens[user] = core.exchange_code(code, client_id="fixture", redirect_uri=params["redirect_uri"], resource=core.resource, verifier=VERIFIER)["access_token"]
    policy = Policy(core); credentials = Credentials(); connector = Connector()
    mcp = create_gateway_mcp_app(connector, policy, credentials)
    app = create_oauth_app(core, identity, SimpleNamespace(), mcp_app=mcp)
    return SimpleNamespace(app=app, mcp=mcp, core=core, docs=docs, tokens=tokens, policy=policy, credentials=credentials, connector=connector)


@asynccontextmanager
async def client(url, env, *, user="alice", mode="auto"):
    async with httpx2.AsyncClient(headers={"Host": "bridge.example", "Authorization": "Bearer " + env.tokens[user]}, trust_env=False, follow_redirects=False) as http:
        async with Client(streamable_http_client(url, http_client=http), mode=mode, cache=None) as mcp:
            yield mcp


def payload(response):
    assert json.loads(response.content[0].text) == response.structured_content
    assert len(response.model_dump_json(by_alias=True, exclude_none=True).encode()) <= 2 * 1024 * 1024
    return response.structured_content


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_all_eight_schemas_and_tools_cross_real_oauth_http(env, mode):
    async with running(env.app) as url, client(url, env, mode=mode) as mcp:
        listed = await mcp.list_tools()
        assert {t.name for t in listed.tools} == set(EXAMPLES)
        for tool in listed.tools:
            assert tool.output_schema and '"$ref"' not in json.dumps(tool.output_schema)
            assert tool.annotations.read_only_hint is True
            assert tool.annotations.destructive_hint is False
            response = await mcp.call_tool(tool.name, EXAMPLES[tool.name]["input"])
            value = payload(response)
            assert not response.is_error
            ToolContracts().validate_output(tool.name, value)
    assert {call[0] for call in env.connector.calls} == GA_NAMES
    assert env.credentials.calls == ["ga4-main"] * 7
    assert len(env.connector.ready_calls) == 1
    assert len(env.policy.calls) == 8
    assert all(call[2] != threading.get_ident() for call in env.policy.calls)
    for name, args, token, deadline, request_id in env.connector.calls:
        assert token == "fixture-fixed-ga-credential" and token not in env.tokens.values()
        assert 0 < deadline - time.monotonic() <= 120
        assert len(request_id) == 36
        assert args == EXAMPLES[name]["input"]


@pytest.mark.parametrize("mode", ["auto", "legacy"])
@pytest.mark.parametrize("name,args", [("create_key_event", {"property_id": "123456789"}), ("unknown", {}), ("ga4_get_property", {"property_id": "0123"}), ("ga4_get_property", {"property_id": "123456789", "access_token": "never-forward"})])
async def test_unknown_write_and_bad_arguments_are_protocol_errors_without_execution(env, mode, name, args):
    async with running(env.app) as url, client(url, env, mode=mode) as mcp:
        with pytest.raises(MCPError) as caught: await mcp.call_tool(name, args)
        assert caught.value.error.code == -32602
    assert env.connector.calls == env.policy.calls == []
    assert env.credentials.calls == ["ga4-main"]


async def test_nonpublic_property_and_unknown_rpc_never_reach_upstream(env):
    async with running(env.app) as url, client(url, env) as mcp:
        response = await mcp.call_tool("ga4_get_property", {"property_id": "999"})
        assert payload(response)["error"]["code"] == "RESOURCE_NOT_ALLOWED"
        with pytest.raises(MCPError) as caught: await mcp.list_resources()
        assert caught.value.error.code == -32601
    assert env.connector.calls == []
    assert env.credentials.calls == ["ga4-main"]


async def test_optional_context_absent_and_partial_never_block_ga(env):
    async with running(env.app) as url, client(url, env) as mcp:
        response = await mcp.call_tool("bridge_get_context", {"property_id": "123456789"})
        assert payload(response)["status"] == "not_configured"
        assert not response.is_error
        env.policy.documents["company"] = company("Fixture")
        response = await mcp.call_tool("bridge_get_context", {"property_id": "123456789"})
        assert payload(response)["warnings"][0]["code"] == "CONTEXT_PARTIAL"
        assert payload(response)["data"]["property"] is None
        result = await mcp.call_tool("ga4_get_property", {"property_id": "123456789"})
        assert payload(result)["status"] == "ok"


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_actor_context_does_not_mix_between_parallel_sdk_connections(env, mode):
    env.policy.user_context = True; env.policy.barrier = threading.Barrier(2)
    async with running(env.app) as url:
        async def read(user, property_id):
            async with client(url, env, user=user, mode=mode) as mcp:
                return payload(await mcp.call_tool("bridge_get_context", {"property_id": property_id}))["data"]["company"]["document"]["company"]["name"]
        assert await asyncio.gather(read("alice", "123456789"), read("bob", "222")) == ["alice", "bob"]
    assert {(user, prop) for user, prop, _ in env.policy.calls} == {("alice", "123456789"), ("bob", "222")}


@pytest.mark.parametrize("component,exception,code", [("credentials", RuntimeError("fixture-secret"), "UPSTREAM_UNAUTHENTICATED"), ("connector", RuntimeError("fixture-secret"), "UPSTREAM_UNAVAILABLE"), ("connector", TimeoutError("fixture-secret"), "DEADLINE_EXCEEDED"), ("connector", ToolFailure("UPSTREAM_PERMISSION_DENIED"), "UPSTREAM_PERMISSION_DENIED")])
async def test_errors_are_fixed_envelopes_without_exception_text(env, component, exception, code):
    async with running(env.app) as url, client(url, env) as mcp:
        getattr(env, component).failure = exception
        response = await mcp.call_tool("ga4_get_property", {"property_id": "123456789"})
        assert response.is_error
        assert payload(response)["error"]["code"] == code
        assert "fixture-secret" not in response.model_dump_json()


async def test_full_calltool_result_size_includes_text_and_structured_content(env):
    env.connector.large = True
    async with running(env.app) as url, client(url, env) as mcp:
        response = await mcp.call_tool("ga4_get_property", {"property_id": "123456789"})
        assert response.is_error
        assert payload(response)["error"]["code"] == "RESULT_TOO_LARGE"
        assert "data" not in payload(response)


async def test_gateway_requires_outer_verified_actor_even_with_bearer(env):
    async with running(env.mcp) as url:
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + env.tokens["alice"]}, trust_env=False) as http:
            response = await http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            assert response.status_code == 401
    assert env.policy.calls == env.connector.calls == []


async def test_oauth_wrapper_enters_and_exits_mcp_lifespan_once(env):
    seen = []
    class MCP:
        @asynccontextmanager
        async def lifespan(self):
            seen.append("enter")
            try: yield
            finally: seen.append("exit")
        async def __call__(self, scope, receive, send): pass
    app = create_oauth_app(env.core, IdentityCore(env.docs, ORIGIN), SimpleNamespace(), mcp_app=MCP())
    async with running(app): assert seen == ["enter"]
    assert seen == ["enter", "exit"]


async def test_credential_acquisition_consumes_same_tool_budget(env):
    original_execute = env.connector.execute
    budgets = []
    async def credential(name):
        assert name == "ga4-main"
        await asyncio.sleep(0.05)
        return "fixture-fixed-ga-credential"
    async def execute(name, args, token, deadline, *, request_id):
        budgets.append(deadline - time.monotonic())
        return await original_execute(name, args, token, deadline, request_id=request_id)
    env.credentials.get = credential
    env.connector.execute = execute
    async with running(env.app) as url, client(url, env) as mcp:
        response = await mcp.call_tool("ga4_get_property", {"property_id": "123456789"})
        assert payload(response)["status"] == "ok"
    assert len(budgets) == 1 and 0 < budgets[0] < 119.97


async def test_ingress_metadata_is_not_forwarded_to_connector(env):
    async with running(env.app) as url, client(url, env) as mcp:
        from mcp import types
        response = await mcp.call_tool("ga4_get_property", {"property_id": "123456789"},
            meta=types.RequestParamsMeta(authorization="fixture-private-meta", upstream_url="http://attacker.example/mcp"))
        assert payload(response)["status"] == "ok"
    name, args, token, deadline, request_id = env.connector.calls[0]
    assert name == "ga4_get_property" and args == {"property_id": "123456789"}
    assert token == "fixture-fixed-ga-credential" and token not in env.tokens.values()


async def gateway_post(env):
    """Call without ASGI lifespan; scope actor is trusted test boundary data."""
    raw = env.tokens["alice"]
    async def trusted(scope, receive, send):
        await env.mcp({**scope, "bridge_actor": env.core.authenticate(raw)}, receive, send)
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=trusted, raise_app_exceptions=False),
            base_url="https://bridge.example", headers={"Authorization": "Bearer " + raw, "Accept": "application/json, text/event-stream"}) as http:
        return await http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})


async def test_unverified_gateway_cannot_publish_or_execute_tools(env):
    response = await gateway_post(env)
    assert response.status_code == 503
    assert response.json() == {"error": "UPSTREAM_UNAVAILABLE"}
    assert env.connector.calls == env.connector.ready_calls == env.policy.calls == env.credentials.calls == []


async def test_ready_mismatch_fails_startup_and_leaves_all_tools_unavailable(env):
    env.connector.ready_failure = ToolFailure("UPSTREAM_UNAVAILABLE")
    with pytest.raises(RuntimeError, match="Gateway startup verification failed"):
        async with env.mcp.lifespan():
            pass
    response = await gateway_post(env)
    assert response.status_code == 503
    assert env.credentials.calls == ["ga4-main"]
    assert len(env.connector.ready_calls) == 1
    assert env.connector.calls == env.policy.calls == []


@pytest.mark.parametrize("credential", [None, "", 123])
async def test_startup_refuses_invalid_provider_result_before_readiness(env, credential):
    async def invalid(name): return credential
    env.credentials.get = invalid
    with pytest.raises(RuntimeError, match="Gateway startup verification failed"):
        async with env.mcp.lifespan():
            pass
    assert env.connector.ready_calls == env.connector.calls == []


async def test_startup_provider_failure_never_exposes_exception_or_tools(env):
    env.credentials.failure = RuntimeError("fixture-private-token-provider-body")
    with pytest.raises(RuntimeError, match="^Gateway startup verification failed$") as caught:
        async with env.mcp.lifespan():
            pass
    assert "fixture-private" not in str(caught.value)
    assert env.connector.ready_calls == env.connector.calls == []
    assert (await gateway_post(env)).status_code == 503


async def test_pending_ready_gate_and_shutdown_keep_tools_unavailable(env):
    started, finish_ready, inside, finish_lifespan = (asyncio.Event() for _ in range(4))
    async def waiting(credential, deadline):
        assert credential == "fixture-fixed-ga-credential"
        started.set()
        await finish_ready.wait()
        return {"required_tools": 5, "additional_tools": []}
    env.connector.ready = waiting
    async def lifecycle():
        async with env.mcp.lifespan():
            inside.set()
            await finish_lifespan.wait()
    task = asyncio.create_task(lifecycle())
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert not inside.is_set()
        assert (await gateway_post(env)).status_code == 503
        finish_ready.set()
        await asyncio.wait_for(inside.wait(), 2)
        assert (await gateway_post(env)).status_code == 200
    finally:
        finish_ready.set(); finish_lifespan.set()
        await asyncio.wait_for(task, 2)
    assert (await gateway_post(env)).status_code == 503


async def test_startup_credential_wait_consumes_readiness_budget(env):
    budgets = []
    async def credential(name):
        assert name == "ga4-main"
        await asyncio.sleep(0.05)
        return "fixture-fixed-ga-credential"
    async def ready(credential, deadline):
        budgets.append(deadline - time.monotonic())
        return {"required_tools": 5, "additional_tools": []}
    env.credentials.get = credential; env.connector.ready = ready
    async with env.mcp.lifespan(): pass
    assert len(budgets) == 1 and 0 < budgets[0] < 119.97


async def test_disabled_ga4_can_start_without_credentials_and_lists_only_common_tools(env):
    env.credentials.failure = RuntimeError("no GA4 credentials configured")
    gateway = create_gateway_mcp_app(env.connector, env.policy, env.credentials,
                                     ga4_enabled=lambda: False)
    app = create_oauth_app(env.core, IdentityCore(env.docs, ORIGIN), SimpleNamespace(), mcp_app=gateway)
    async with running(app) as url, client(url, env) as mcp:
        assert [tool.name for tool in (await mcp.list_tools()).tools] == ["bridge_list_resources"]
    assert env.credentials.calls == []


async def test_bigquery_toggle_and_old_tool_call_use_real_admission(env):
    from bigquery_connector import BigQueryConnector
    from definition_store import DefinitionStore
    from operation_store import OperationStore
    class Credential:
        async def get(self, kind):
            assert kind == "bigquery"
            return "fixture"
    calls = []
    api = SimpleNamespace(submit=lambda ref, sql, token: calls.append(ref))
    adapter = BigQueryConnector(env.docs, lambda account: Credential(), api)
    policy = OperationStore(env.core, DefinitionStore())
    mcp_app = create_gateway_mcp_app(env.connector, policy, env.credentials, bigquery=adapter)
    app = create_oauth_app(env.core, IdentityCore(env.docs, ORIGIN), SimpleNamespace(), mcp_app=mcp_app)
    def toggle(enabled):
        env.docs.atomic(lambda tx: tx.put("connections", "sales", {
            "kind": "bigquery", "enabled": enabled, "acl_state": "verified", "scope_revision": 1,
            "free_account": "fixture", "published_views": ["example-project.public.sales"],
            "execution_project": "billing-project", "location": "asia-northeast1", "maximum_bytes_billed": 10485760}))
    from uuid import uuid4
    async with running(app) as url, client(url, env) as mcp:
        assert "bigquery_submit" not in {t.name for t in (await mcp.list_tools()).tools}
        toggle(True)
        assert "bigquery_submit" in {t.name for t in (await mcp.list_tools()).tools}
        args = {"connection_id": "sales", "operation_id": str(uuid4()), "sql": "SELECT * FROM `example-project.public.sales`"}
        assert not (await mcp.call_tool("bigquery_submit", args)).is_error
        toggle(False)
        assert (await mcp.call_tool("bigquery_submit", args)).is_error
        assert len(calls) == 1
