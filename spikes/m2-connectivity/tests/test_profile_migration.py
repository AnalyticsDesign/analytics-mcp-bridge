"""Switch product revisions behind one registered MCP endpoint and one OAuth client."""
from contextlib import asynccontextmanager
from uuid import uuid4

from mcp.shared.exceptions import MCPError
import pytest
from starlette.applications import Starlette

from conftest import running
from test_fixed_bigquery import CFG, READ, RUN, SCOPE, SEARCH, SQL, VALUES, bq, call, denied, saved_args
import test_fixed_bigquery
from test_gateway_mcp import Connector, EXAMPLES, client
from tool_contracts import FixedContracts, ToolContracts


async def assert_manifest(session, expected):
    listed = (await session.list_tools()).tools
    assert {tool.name: tool.model_dump(by_alias=True, exclude_unset=True, exclude_none=True)
            for tool in listed} == {tool["name"]: tool for tool in expected}


class Endpoint:
    """Keep the address stable while starting a fresh product app for each revision."""
    def __init__(self):
        self.server = Starlette()
        self.revision = None

    async def __call__(self, scope, receive, send):
        app = self.server if scope["type"] == "lifespan" else self.revision
        await app(scope, receive, send)

    @asynccontextmanager
    async def deploy(self, app):
        async with app.lifespan():
            self.revision = app
            try:
                yield
            finally:
                self.revision = None


async def test_single_endpoint_rollback_and_repromotion_preserve_inflight_jobs(bq):
    endpoint = Endpoint()
    fixed_tools = FixedContracts().tools()
    legacy_tools = ToolContracts(bigquery=True).tools()
    for tool in legacy_tools:
        tool["outputSchema"].setdefault("type", "object")

    def registrations():
        return bq.store.atomic(lambda tx: tx.scan("oauth_clients"))
    def job(ref):
        return bq.store.atomic(lambda tx: tx.get("bq_jobs", ref))

    registered = registrations()
    assert len(registered) == 1
    bq.rest.ready = False
    async with running(endpoint) as url:
        async with endpoint.deploy(bq.build("fixed")), client(url, bq) as alice:
            await assert_manifest(alice, fixed_tools)
            assert "connections" in await call(alice, "bridge_list_connections", {})
            submitted = await call(alice, RUN, saved_args(bq))
            fixed_ref = submitted["result_ref"]
            assert submitted["status"] == "pending"
            fixed_meta = job(fixed_ref)
            assert fixed_meta["version"] == bq.version
            assert fixed_meta["actor"] == "reader0" and fixed_meta["connection_id"] == "sales"

        async with endpoint.deploy(bq.build("legacy")), client(url, bq) as alice, client(url, bq, user="bob") as bob:
            await assert_manifest(alice, legacy_tools)
            assert "connections" in (await call(alice, "bridge_list_connections", {}))["data"]
            for tool, args in ((SEARCH, SCOPE), (RUN, saved_args(bq)), (READ, {**SCOPE, "result_ref": fixed_ref})):
                with pytest.raises(MCPError) as caught:
                    await alice.call_tool(tool, args)
                assert caught.value.error.code == -32602
                advice = caught.value.error.message.lower()
                assert "legacy" in advice and "refresh" in advice
            old_read = {**SCOPE, "operation_id": fixed_ref}
            assert (await call(alice, "bigquery_results", old_read))["data"]["complete"] is False
            await denied(bob, "bigquery_results", old_read, "RESOURCE_NOT_ALLOWED")
            legacy_ref = str(uuid4())
            legacy_args = {**SCOPE, "sql": SQL, "operation_id": legacy_ref}
            assert (await call(alice, "bigquery_submit", legacy_args))["data"]["operation_id"] == legacy_ref
            assert (await call(alice, "bigquery_results", {**SCOPE, "operation_id": legacy_ref}))["data"]["complete"] is False
            legacy_meta = job(legacy_ref)

        async with endpoint.deploy(bq.build("fixed")), client(url, bq) as alice, client(url, bq, user="bob") as bob:
            await assert_manifest(alice, fixed_tools)
            assert (await call(alice, READ, {**SCOPE, "result_ref": legacy_ref}))["status"] == "pending"
            bq.rest.ready = True
            for ref, token in ((fixed_ref, "Bearer fixed"), (legacy_ref, "Bearer free")):
                lookup = {**SCOPE, "result_ref": ref}
                page = await call(alice, READ, {**lookup, "limit": 1})
                assert page["result_ref"] == ref and page["status"] == "complete"
                assert page["data"]["rows"] == [{"f": [{"v": "1"}]}] and page["next_cursor"] == "next"
                second = await call(alice, "bigquery_results", {**SCOPE, "operation_id": ref,
                                                                "page_token": page["next_cursor"], "page_size": 1})
                assert second["data"]["rows"] == [{"f": [{"v": "2"}]}]
                assert second["data"]["schema"] == page["data"]["schema"]
                assert [entry[0] for entry in bq.rest.pages[-2:]] == [token, token]
                await denied(bob, READ, lookup, "RESOURCE_NOT_ALLOWED")
                await denied(alice, READ, {**lookup, "connection_id": "other"}, "RESOURCE_NOT_ALLOWED")
            assert (await call(alice, RUN, saved_args(bq)))["result_ref"] == fixed_ref
            assert len(bq.rest.submissions) == len(bq.rest.jobs) == 2
            assert job(fixed_ref) == fixed_meta and job(legacy_ref) == legacy_meta
            bq.store.atomic(lambda tx: tx.put("connections", "sales", {**CFG, "acl_state": "pending"}))
            for ref in (fixed_ref, legacy_ref):
                await denied(alice, READ, {**SCOPE, "result_ref": ref}, "RESOURCE_NOT_ALLOWED")
                await denied(alice, "bigquery_results", {**SCOPE, "operation_id": ref}, "RESOURCE_NOT_ALLOWED")
        assert registrations() == registered


async def test_cached_legacy_names_use_legacy_contracts_after_promotion(bq, monkeypatch):
    monkeypatch.setattr(test_fixed_bigquery, "ConnectorFixture", Connector)
    contracts = ToolContracts(bigquery=True)
    endpoint = Endpoint()
    async with running(endpoint) as url:
        async with endpoint.deploy(bq.build("legacy")), client(url, bq) as alice:
            cached = {tool.name for tool in (await alice.list_tools()).tools}
        async with endpoint.deploy(bq.build("fixed")), client(url, bq) as alice:
            saved_id, free_id = str(uuid4()), str(uuid4())
            cases = {
                "bridge_list_resources": {},
                "bridge_search_resources": {},
                "bridge_get_context": {"property_id": "123"},
                "ga4_get_property": {"property_id": "123"},
                "bigquery_search_queries": SCOPE,
                "bigquery_run_query": {**SCOPE, "operation_id": saved_id, "query_id": "sales-total", "values": VALUES},
                "bigquery_submit": {**SCOPE, "operation_id": free_id, "sql": SQL},
                "bigquery_results": {**SCOPE, "operation_id": free_id},
            }
            for name, example in EXAMPLES.items():
                if name.startswith("ga4_"):
                    cases[name] = {**example["input"], "property_id": "123"}
            for name, args in cases.items():
                reply = await call(alice, name, args)
                contracts.validate_output(name, reply)
                expected_status = "not_configured" if name == "bridge_get_context" else "ok"
                assert reply["status"] == expected_status
            await denied(alice, "ga4_get_property", {"property_id": "987654321"}, "RESOURCE_NOT_ALLOWED")
            assert cases.keys() == cached - {"bridge_list_connections"}
            assert "connections" in await call(alice, "bridge_list_connections", {})
