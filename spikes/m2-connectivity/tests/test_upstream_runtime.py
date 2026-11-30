"""Deadline enforcement at real GAPIC callable/pager and ASGI boundaries."""
import asyncio
import json
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest
from google.analytics import admin_v1beta, data_v1beta
from google.api_core import exceptions, retry
from google.api_core.gapic_v1 import method
from google.auth.credentials import AnonymousCredentials

import upstream_runtime as runtime


@pytest.fixture
def clock(monkeypatch):
    values = [1000.0, 200.0]
    monkeypatch.setattr(runtime.time, "time", lambda: values[0])
    monkeypatch.setattr(runtime.time, "monotonic", lambda: values[1])
    return values


async def deadline_response(scope, receive, send):
    remaining = await asyncio.to_thread(runtime.remaining_timeout)
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": json.dumps(remaining).encode()})


@pytest.mark.parametrize("header,want", [(None, 45.0), ("1012.5", 12.5), ("9000", 45.0)])
async def test_asgi_deadline_clamps_and_reaches_worker_thread(clock, header, want):
    app = runtime.DeadlineMiddleware(deadline_response)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        headers = {} if header is None else {"x-bridge-deadline": header}
        response = await client.get("/mcp", headers=headers)
    assert response.status_code == 200
    assert response.json() == want
    with pytest.raises(exceptions.DeadlineExceeded, match="Upstream read deadline exceeded"):
        runtime.remaining_timeout()


@pytest.mark.parametrize("header", ["", "not-a-date", "nan", "inf", "-inf", "1000,1001"])
async def test_bad_deadline_is_fixed_400_without_echo(clock, header):
    app = runtime.DeadlineMiddleware(deadline_response)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        response = await client.get("/mcp", headers={"x-bridge-deadline": header})
    assert (response.status_code, response.text) == (400, "Invalid bridge deadline")


async def test_duplicate_deadline_headers_are_rejected(clock):
    app = runtime.DeadlineMiddleware(deadline_response)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        response = await client.get("/mcp", headers=[("x-bridge-deadline", "1020"), ("x-bridge-deadline", "1040")])
    assert response.status_code == 400


def test_gapic_read_forces_no_retry_and_remaining_timeout(clock):
    client = data_v1beta.BetaAnalyticsDataClient(credentials=AnonymousCredentials())
    calls = []
    def wire(request, *, timeout, **kwargs):
        calls.append(timeout)
        raise exceptions.ServiceUnavailable("transient")
    key = client.transport.run_report
    client.transport._wrapped_methods[key] = method.wrap_method(wire, default_retry=None, default_timeout=600)
    runtime.bound_client(client)
    token = runtime.request_deadline.set(210.0)
    try:
        with pytest.raises(exceptions.ServiceUnavailable):
            client.run_report({"property": "properties/1"}, timeout=500, retry=retry.Retry())
        assert calls == [10.0]
        clock[1] = 210.0
        with pytest.raises(exceptions.DeadlineExceeded, match="Upstream read deadline exceeded"):
            client.run_report({"property": "properties/1"})
        assert calls == [10.0]
    finally:
        runtime.request_deadline.reset(token)
        client.transport.close()


def test_real_admin_pager_rechecks_deadline_each_page(clock):
    client = admin_v1beta.AnalyticsAdminServiceClient(credentials=AnonymousCredentials())
    calls = []
    def wire(request, *, timeout, **kwargs):
        calls.append(timeout)
        if len(calls) == 1:
            clock[1] = 204.0
            return admin_v1beta.ListAccountSummariesResponse(account_summaries=[{"account": "accounts/1"}], next_page_token="second")
        clock[1] = 210.0
        return admin_v1beta.ListAccountSummariesResponse(account_summaries=[{"account": "accounts/2"}], next_page_token="third")
    key = client.transport.list_account_summaries
    client.transport._wrapped_methods[key] = method.wrap_method(wire, default_timeout=600)
    runtime.bound_client(client)
    token = runtime.request_deadline.set(210.0)
    try:
        pages = iter(client.list_account_summaries())
        assert next(pages).account == "accounts/1"
        assert next(pages).account == "accounts/2"
        with pytest.raises(exceptions.DeadlineExceeded):
            next(pages)
        assert calls == [10.0, 6.0]
    finally:
        runtime.request_deadline.reset(token)
        client.transport.close()


def test_unknown_gapic_shape_fails_closed():
    with pytest.raises(RuntimeError, match="GAPIC"):
        runtime.bound_client(SimpleNamespace(transport=SimpleNamespace(_wrapped_methods={})))


@pytest.mark.parametrize("env_name", ["ANALYTICS_MCP_ALLOW_WRITE", "ANALYTICS_MCP_OAUTH"])
@pytest.mark.parametrize("value", ["1", "TRUE", "yes", "on", "unexpected"])
def test_unsafe_environment_refused(monkeypatch, env_name, value):
    monkeypatch.setenv(env_name, value)
    with pytest.raises(ValueError):
        runtime.build_bounded_http_app()


def test_build_uses_loopback_readonly_stateless_and_requires_token(monkeypatch):
    from analytics_mcp import server
    captured = []
    monkeypatch.setattr(server, "build_http_app", lambda args: captured.append(args) or deadline_response)
    runtime.build_bounded_http_app(port=9191)
    args, = captured
    assert vars(args) == dict(host="127.0.0.1", port=9191, allow_write=False, oauth=False, issuer_url=None, stateless_http=True)
    from analytics_mcp.tools import client as official
    with pytest.raises(official.MissingCredentialsError):
        official.create_data_api_client()


def test_source_and_dependency_lock_refuses_changed_version(monkeypatch):
    monkeypatch.setattr(runtime.metadata, "version", lambda name: "99.0")
    with pytest.raises(RuntimeError, match="lock"):
        runtime.verify_dependency_lock()


@pytest.mark.parametrize("arg", ["--host=0.0.0.0", "--port=9191", "--oauth", "--allow-write", "--issuer-url=https://public.example", "--health-host=attacker.example", "--health-port=9192", "--upstream-url=https://attacker.example"])
def test_startup_refuses_arbitrary_cli_and_keeps_streams_silent(arg):
    proc = subprocess.run([sys.executable, runtime.__file__, arg], capture_output=True, text=True, timeout=20)
    assert proc.returncode != 0
    assert proc.stdout == proc.stderr == ""


async def test_expired_incoming_budget_never_reaches_wire(clock):
    app = runtime.DeadlineMiddleware(deadline_response)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
        with pytest.raises(exceptions.DeadlineExceeded, match="Upstream read deadline exceeded"):
            await client.get("/mcp", headers={"x-bridge-deadline": "999"})


async def test_real_official_http_has_only_reads_and_rejects_missing_token(monkeypatch):
    app = runtime.build_bounded_http_app()
    async with app.app.router.lifespan_context(app.app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:9001", headers={"accept": "application/json, text/event-stream"}) as client:
            listing = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            raw = listing.text
            assert listing.status_code == 200
            assert '"get_property_details"' in raw
            assert '"create_key_event"' not in raw
            response = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_property_details", "arguments": {"property_id": 1}}})
            assert response.status_code == 200
            assert "Missing OAuth access token" in response.text
            assert '"isError":true' in response.text


async def test_startup_factory_interposition_binds_all_rpc_and_thread_context(clock):
    runtime.build_bounded_http_app()
    from analytics_mcp.tools import client as official
    client = data_v1beta.BetaAnalyticsDataClient(credentials=AnonymousCredentials())
    calls = []
    def wire(request, *, timeout, **kwargs):
        calls.append(timeout)
        return data_v1beta.RunReportResponse(row_count=17)
    client.transport._wrapped_methods[client.transport.run_report] = method.wrap_method(wire, default_timeout=600)
    # AnonymousCredentials is a non-user fixture. It never creates an access token.
    credential_token = official._request_credentials.set(AnonymousCredentials())
    deadline_token = runtime.request_deadline.set(211.0)
    try:
        def worker():
            bounded = official._client_manager._create_client(lambda **kwargs: client)
            return bounded.run_report({"property": "properties/1"}).row_count
        assert await asyncio.to_thread(worker) == 17
        assert calls == [11.0]
    finally:
        official._request_credentials.reset(credential_token)
        runtime.request_deadline.reset(deadline_token)
        client.transport.close()
