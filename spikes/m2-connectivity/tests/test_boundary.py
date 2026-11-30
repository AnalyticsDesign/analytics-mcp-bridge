import asyncio
from contextlib import asynccontextmanager
import json
import threading

import httpx2
from mcp import Client
from mcp.shared.exceptions import MCPError
from mcp.client.streamable_http import streamable_http_client
import pytest

from conftest import running
from bridge_probe import create_probe_app, AccessDenied

class FixtureAccessStore:
    def __init__(self): self.stopped = set()
    def authorize(self, token, property_id=None):
        if token not in ("outer-a", "outer-b") or token in self.stopped: raise AccessDenied("USER_NOT_ALLOWED")
        if property_id is not None and property_id not in ("111", "222"): raise AccessDenied("RESOURCE_NOT_ALLOWED")
        return "actor-a" if token == "outer-a" else "actor-b"
    def resources(self): return ["111", "222"]

async def ga_credential(): return "fixture-ga-only"

@asynccontextmanager
async def client(url, token="outer-a", mode="auto"):
    async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}, trust_env=False, follow_redirects=False) as http:
        async with Client(streamable_http_client(url, http_client=http), mode=mode, cache=None) as mcp:
            yield mcp

async def count(url):
    async with httpx2.AsyncClient(trust_env=False) as http:
        return (await http.get(url + "/__fixture_count")).json()["tool_calls"]

def args(property_id="111"):
    return {"property_id": property_id, "date_ranges": [{"start_date": "2026-01-01", "end_date": "2026-01-31"}],
            "dimensions": ["eventName"], "metrics": ["eventCount"]}

@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_report_uses_only_fixed_ga_credentials(upstream, mode):
    app = create_probe_app(upstream + "/mcp", ga_credential, FixtureAccessStore())
    async with running(app) as url, client(url, mode=mode) as mcp:
        result = await mcp.call_tool("ga4_run_report", args())
        assert not result.is_error
        assert result.structured_content["data"]["report"]["rows"][0]["dimension_values"][0]["value"] == "fixture-111"
    assert await count(upstream) == 1

async def test_no_definitions_is_normal_and_does_not_block_report(upstream):
    async with running(create_probe_app(upstream + "/mcp", ga_credential, FixtureAccessStore())) as url, client(url) as mcp:
        context = await mcp.call_tool("bridge_get_context", {"property_id": "111"})
        assert not context.is_error
        assert context.structured_content["status"] == "not_configured"
        report = await mcp.call_tool("ga4_run_report", args())
        assert not report.is_error

async def test_private_property_never_reaches_upstream(upstream):
    async with running(create_probe_app(upstream + "/mcp", ga_credential, FixtureAccessStore())) as url, client(url) as mcp:
        before = await count(upstream)
        result = await mcp.call_tool("ga4_run_report", args("999"))
        assert result.is_error
        assert result.structured_content["error"]["code"] == "RESOURCE_NOT_ALLOWED"
        assert await count(upstream) == before

@pytest.mark.parametrize("name", ["create_key_event", "get_account_summaries", "unknown"])
async def test_unpublished_tool_is_not_forwarded(upstream, name):
    async with running(create_probe_app(upstream + "/mcp", ga_credential, FixtureAccessStore())) as url, client(url) as mcp:
        listed = {tool.name for tool in (await mcp.list_tools()).tools}
        assert name not in listed
        before = await count(upstream)
        with pytest.raises(MCPError) as caught:
            await mcp.call_tool(name, {"property_id": "111"})
        assert caught.value.error.code == -32602
        assert await count(upstream) == before

@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_concurrent_requests_keep_responses_separate(upstream, mode):
    class RecordingStore(FixtureAccessStore):
        def __init__(self):
            super().__init__(); self.pairs = []; self.barrier = threading.Barrier(2, timeout=5)
        def authorize(self, token, property_id=None):
            actor = super().authorize(token, property_id)
            if property_id is not None:
                self.barrier.wait()
                self.pairs.append((token, property_id))
            return actor
    store = RecordingStore()
    async with running(create_probe_app(upstream + "/mcp", ga_credential, store)) as url:
        async def run(token, property_id):
            async with client(url, token, mode=mode) as mcp:
                response = await mcp.call_tool("ga4_run_report", args(property_id))
                assert not response.is_error
                return response.structured_content["data"]["report"]["rows"][0]["dimension_values"][0]["value"]
        responses = await asyncio.gather(run("outer-a", "111"), run("outer-b", "222"))
        assert responses == ["fixture-111", "fixture-222"]
        assert sorted(store.pairs) == [("outer-a", "111"), ("outer-b", "222")]

async def test_stopping_a_connected_user_denies_next_http_request(upstream):
    store = FixtureAccessStore()
    async with running(create_probe_app(upstream + "/mcp", ga_credential, store)) as url, client(url) as mcp:
        await mcp.list_tools()
        before = await count(upstream)
        store.stopped.add("outer-a")
        async with httpx2.AsyncClient(trust_env=False) as http:
            response = await http.post(url, headers={"Authorization": "Bearer outer-a"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "ga4_run_report", "arguments": args()}})
            assert response.status_code == 403
        assert await count(upstream) == before


async def test_store_unavailable_is_503_without_upstream_access(upstream):
    class UnavailableStore(FixtureAccessStore):
        def authorize(self, token, property_id=None):
            raise RuntimeError("fixture-sensitive-store-detail")
    async with running(create_probe_app(upstream + "/mcp", ga_credential, UnavailableStore())) as url:
        async with httpx2.AsyncClient(trust_env=False) as http:
            response = await http.post(url, headers={"Authorization": "Bearer outer-a"}, json={})
            assert response.status_code == 503
            assert "fixture-sensitive-store-detail" not in response.text
        assert await count(upstream) == 0

async def test_ga_credential_failure_is_redacted_and_never_falls_back(upstream):
    async def unavailable(): raise RuntimeError("fixture-secret-do-not-return")
    async with running(create_probe_app(upstream + "/mcp", unavailable, FixtureAccessStore())) as url, client(url) as mcp:
        result = await mcp.call_tool("ga4_run_report", args())
        assert result.is_error
        assert result.structured_content["error"]["code"] == "UPSTREAM_UNAVAILABLE"
        assert "fixture-secret-do-not-return" not in json.dumps(result.structured_content)
        assert await count(upstream) == 0

async def test_injected_credentials_in_arguments_are_rejected(upstream):
    async with running(create_probe_app(upstream + "/mcp", ga_credential, FixtureAccessStore())) as url, client(url) as mcp:
        with pytest.raises(MCPError) as caught:
            await mcp.call_tool("ga4_run_report", {**args(), "access_token": "fixture-do-not-forward"})
        assert caught.value.error.code == -32602
        assert await count(upstream) == 0


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_resource_listing_store_failure_is_redacted(upstream, mode, caplog, capsys):
    class UnavailableListing(FixtureAccessStore):
        def resources(self): raise RuntimeError("fixture-private-listing-sentinel")
    async with running(create_probe_app(upstream + "/mcp", ga_credential, UnavailableListing())) as url, client(url, mode=mode) as mcp:
        response = await mcp.call_tool("bridge_list_resources", {})
        assert response.is_error
        assert response.structured_content["error"]["code"] == "STORE_UNAVAILABLE"
        assert "fixture-private-listing-sentinel" not in json.dumps(response.structured_content)
    captured = capsys.readouterr()
    assert "fixture-private-listing-sentinel" not in captured.err + captured.out + caplog.text
    assert await count(upstream) == 0
