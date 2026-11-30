"""製品ASGI入口の導入設定と認証境界。"""
from pathlib import Path
import sys
from types import SimpleNamespace

import httpx2
import pytest

from oauth_support import MemoryDocs
from product_fixtures import ConnectorFixture, CredentialFixture, SchedulerFixture, SinkFixture

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "apps/gateway"))

ORIGIN = "https://bridge.example"
CONFIG = {
    "project_id": "fixture-prod",
    "firestore_database": "fixture-db",
    "namespace": "3b862e23-0e7e-4b4f-b924-a351c6494862",
    "public_origin": ORIGIN,
    "google_client_id": "fixture.apps.googleusercontent.com",
    "runtime_service_account": "bridge-runtime@fixture-prod.iam.gserviceaccount.com",
    "reader_service_account": "ga-reader@fixture-prod.iam.gserviceaccount.com",
    "scheduler_service_account": "audit-scheduler@fixture-prod.iam.gserviceaccount.com",
}
ENV = {
    "GA4_BRIDGE_GOOGLE_CLIENT_SECRET": "fixture-secret",
    "BOOTSTRAP_ADMIN_EMAIL": "first-admin@gmail.com",
    "BOOTSTRAP_ADMIN_GOOGLE_SUB": "fixture-google-sub",
}


@pytest.mark.parametrize("override", [
    {"fixed_profile_user_ids": "reader0"},
    {"fixed_profile_user_ids": ["reader0", "reader0"]},
    {"fixed_profile_user_ids": ["invalid user"]},
    {"public_origin": "http://bridge.example"},
    {"public_origin": "https://bridge.example/"},
    {"reader_service_account": CONFIG["runtime_service_account"]},
    {"google_client_secret": ENV["GA4_BRIDGE_GOOGLE_CLIENT_SECRET"]},
    {"upstream_url": "https://other.example/mcp"},
    {"registration_templates": [{
        "client_name": 123, "redirect_uris": ["http://127.0.0.1/callback"], "token_endpoint_auth_method": "none",
    }]},
    {"registration_templates": [{
        "client_name": "Fixture", "redirect_uris": ["http://127.0.0.1/callback"],
        "token_endpoint_auth_method": "none", "unsupported": True,
    }]},
])
def test_invalid_deployment_configuration_is_rejected_without_details(override):
    from settings import ConfigurationError, GatewaySettings

    with pytest.raises(ConfigurationError) as error:
        GatewaySettings.from_dict({**CONFIG, **override}, environ=ENV)
    assert str(error.value) == "gateway_configuration_unavailable"
    assert error.value.__context__ is None


@pytest.fixture
def product():
    from product_app import create_app
    from settings import GatewaySettings

    store = MemoryDocs()
    connector = ConnectorFixture()
    settings = GatewaySettings.from_dict(CONFIG, environ=ENV)
    assert ENV["GA4_BRIDGE_GOOGLE_CLIENT_SECRET"] not in repr(settings)

    def build(google=None):
        return create_app(settings, store=store, credential_provider=CredentialFixture(),
                          connector=connector, google=google or SimpleNamespace(), audit_sink=SinkFixture(),
                          scheduler_verifier=SchedulerFixture())

    return store, connector, build


async def test_startup_bootstraps_only_admin_and_denies_anonymous_mcp(product):
    store, connector, build = product
    app = build()
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url=ORIGIN) as client:
        assert (await client.get("/health")).status_code == 503
        async with app.lifespan():
            health = await client.get("/health")
            assert health.status_code == 200 and "x-m2-process" not in health.headers
            metadata = await client.get("/.well-known/oauth-protected-resource/mcp")
            assert metadata.json()["resource"] == "https://bridge.example/mcp"
            denied = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert denied.status_code == 401
    assert [c[0] for c in connector.calls] == ["ready"]
    assert not [row for (bucket, _), row in store.docs.items() if bucket == "resources"]
    admins = [row for (bucket, _), row in store.docs.items() if bucket == "users"]
    assert [(row["role"], row["google_sub"]) for row in admins] == [("admin", "fixture-google-sub")]


async def test_restart_does_not_restore_original_admin(product):
    store, _, build = product
    app = build()
    async with app.lifespan():
        first = login(app, ENV["BOOTSTRAP_ADMIN_EMAIL"], ENV["BOOTSTRAP_ADMIN_GOOGLE_SUB"])
        app.identity.invite(first["session"], first["csrf"], ORIGIN, "replacement@gmail.com", "admin")
        replacement = login(app, "replacement@gmail.com", "replacement-sub")
        user = app.identity.session(first["session"])
        app.identity.update_user(replacement["session"], replacement["csrf"], ORIGIN,
                                 user["user_id"], user["revision"], status="suspended")
    async with build().lifespan():
        admins = [row["google_sub"] for (bucket, _), row in store.docs.items()
                  if bucket == "users" and row["status"] == "active" and row["role"] == "admin"]
        assert admins == ["replacement-sub"]


def login(app, email, subject):
    return app.identity.login_verified({
        "iss": "https://accounts.google.com", "email": email, "sub": subject, "email_verified": True,
    })


def test_product_entrypoint_fails_closed_when_config_is_absent(tmp_path):
    import os
    import subprocess

    env = {**os.environ, "GA4_BRIDGE_CONFIG": str(tmp_path / "missing.json")}
    executable = Path(__file__).resolve().parents[3] / "apps/gateway/main.py"
    result = subprocess.run([sys.executable, str(executable)], env=env, capture_output=True, timeout=5)
    assert (result.returncode, result.stdout, result.stderr) == (1, b"", b"")


async def test_registered_user_reads_only_explicitly_published_property(upstream):
    from conftest import running
    from ga4_connector import GA4Connector
    from product_app import create_app
    from settings import GatewaySettings
    from test_boundary import count
    from test_ga4_bridge_integration import DirectAdminFixture
    from test_gateway_mcp import EXAMPLES, VERIFIER, client as mcp_session, payload
    from test_oauth_http import GoogleFixture, PARAMS, READER, authorize
    from upstream_http import UpstreamHTTP
    from uuid import uuid4

    class Reader:
        async def get(self, connector_id):
            assert connector_id == "ga4-main"
            return "fixture-ga-only"

    template = {
        "client_name": "Product fixture", "redirect_uris": ["http://127.0.0.1/callback"],
        "token_endpoint_auth_method": "none",
    }
    app = create_app(
        GatewaySettings.from_dict({**CONFIG, "registration_templates": [template]}, environ=ENV),
        store=MemoryDocs(), credential_provider=Reader(),
        connector=GA4Connector(UpstreamHTTP(upstream + "/mcp"), DirectAdminFixture()),
        google=GoogleFixture(), audit_sink=SinkFixture(), scheduler_verifier=SchedulerFixture(),
    )
    async with running(app) as uri:
        admin = login(app, ENV["BOOTSTRAP_ADMIN_EMAIL"], ENV["BOOTSTRAP_ADMIN_GOOGLE_SUB"])
        app.identity.invite(admin["session"], admin["csrf"], ORIGIN, READER["email"], "user")
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url=ORIGIN) as oauth_browser:
            registration = await oauth_browser.post("/oauth/register", json=template)
            assert registration.status_code == 201, registration.text
            client_id = registration.json()["client_id"]
            code = await authorize(oauth_browser, {**PARAMS, "client_id": client_id})
            response = await oauth_browser.post("/oauth/token", data={
                "grant_type": "authorization_code", "client_id": client_id, "code": code,
                "redirect_uri": PARAMS["redirect_uri"], "resource": ORIGIN + "/mcp", "code_verifier": VERIFIER,
            })
            assert response.status_code == 200, response.text
            token = response.json()["access_token"]
            analyst_session = oauth_browser.cookies["__Host-bridge_session"]
        env = SimpleNamespace(tokens={"alice": token})
        admin_base = "/api/admin/v1"
        property_id = "123456789"
        publication = f"{admin_base}/resources/ga4-main/ga4_property/{property_id}"

        async with (
            httpx2.AsyncClient(transport=transport, base_url=ORIGIN) as browser,
            mcp_session(uri, env) as mcp,
        ):
            browser.cookies.set("__Host-bridge_session", analyst_session)
            assert (await browser.get(admin_base + "/resources")).status_code == 403
            browser.cookies.set("__Host-bridge_session", admin["session"])

            async def publish(published, revision):
                headers = {"Origin": ORIGIN, "X-CSRF-Token": admin["csrf"], "Idempotency-Key": str(uuid4())}
                result = await browser.put(publication, headers=headers,
                                           json={"published": published, "expected_revision": revision})
                assert result.status_code == 200, result.text

            assert payload(await mcp.call_tool("bridge_list_resources", {}))["data"]["resources"] == []
            baseline = await count(upstream)
            request = EXAMPLES["ga4_run_report"]["input"]
            denied = await mcp.call_tool("ga4_run_report", request)
            assert payload(denied)["error"]["code"] == "RESOURCE_NOT_ALLOWED"
            assert await count(upstream) == baseline

            await publish(True, 0)
            resources = payload(await mcp.call_tool("bridge_list_resources", {}))["data"]["resources"]
            assert [row["property_id"] for row in resources] == [property_id]
            context = payload(await mcp.call_tool("bridge_get_context", {"property_id": property_id}))
            assert context["status"] == "not_configured"
            report = payload(await mcp.call_tool("ga4_run_report", request))
            assert report["data"]["report"]["rows"][0]["dimension_values"][0]["value"] == "fixture-123456789"
            definitions = payload(await mcp.call_tool("ga4_get_custom_definitions", {"property_id": property_id}))
            assert len(definitions["data"]["sources"]) == 3
            event_tool = "ga4_list_observed_events"
            event_query = {
                "property_id": property_id, "start_date": "2025-02-01", "end_date": "2025-02-02", "page_size": 1,
            }
            first_page = payload(await mcp.call_tool(event_tool, event_query))["data"]
            assert first_page["period"] == {
                "start_date": "2025-02-01", "end_date": "2025-02-02", "time_zone": "Asia/Tokyo",
            }
            assert first_page["events"] == [{"event_name": "first_event", "event_count": "22"}]
            assert first_page["page"]["has_more"] and first_page["page"]["next_offset"] == 1
            assert not first_page["completeness"]["pagination_complete"]
            continuation = {**event_query, "offset": 1}
            last_page = payload(await mcp.call_tool(event_tool, continuation))["data"]
            assert last_page["events"] == [{"event_name": "second_event", "event_count": "22"}]
            assert last_page["page"]["next_offset"] is None
            assert last_page["completeness"]["pagination_complete"]

            before_revoke = await count(upstream)
            await publish(False, 1)
            assert payload(await mcp.call_tool("bridge_list_resources", {}))["data"]["resources"] == []
            denied = await mcp.call_tool("ga4_run_report", request)
            assert payload(denied)["error"]["code"] == "RESOURCE_NOT_ALLOWED"
            denied = await mcp.call_tool(event_tool, continuation)
            assert payload(denied)["error"]["code"] == "RESOURCE_NOT_ALLOWED"
            assert await count(upstream) == before_revoke

            user = app.identity.session(analyst_session)
            suspended = await browser.patch(
                admin_base + "/users/" + user["user_id"],
                headers={"Origin": ORIGIN, "X-CSRF-Token": admin["csrf"], "Idempotency-Key": str(uuid4())},
                json={"status": "suspended", "expected_revision": user["revision"]},
            )
            assert suspended.status_code == 200, suspended.text
            result = await browser.post("/mcp", headers={"Authorization": "Bearer " + token},
                                        json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
            assert result.status_code == 403 and result.json() == {"error": "UNAUTHORIZED"}


def test_product_rejects_firestore_emulator_before_creating_client(monkeypatch):
    import product_app
    from settings import ConfigurationError, GatewaySettings

    monkeypatch.setenv("FIRESTORE_EMULATOR_HOST", "127.0.0.1:8000")
    def unexpected(**kwargs):
        pytest.fail("Firestore client must not be created")
    monkeypatch.setattr(product_app.firestore, "Client", unexpected)
    with pytest.raises(ConfigurationError):
        product_app.create_app(GatewaySettings.from_dict(CONFIG, environ=ENV))


async def test_oauth_consent_displays_only_current_public_property_names(product):
    from test_oauth_http import GoogleFixture, PARAMS, READER, google_callback
    from uuid import uuid4

    _, connector, build = product
    connector.display_name = "公開 <集計>"
    app = build(google=GoogleFixture())
    transport = httpx2.ASGITransport(app=app)
    async with (
        app.lifespan(),
        httpx2.AsyncClient(transport=transport, base_url=ORIGIN) as browser,
        httpx2.AsyncClient(transport=transport, base_url=ORIGIN) as admin_browser,
    ):
        admin = login(app, ENV["BOOTSTRAP_ADMIN_EMAIL"], ENV["BOOTSTRAP_ADMIN_GOOGLE_SUB"])
        app.identity.invite(admin["session"], admin["csrf"], ORIGIN, READER["email"], "user")
        app.core.register_client("codex", "Codex fixture", ["http://127.0.0.1/callback"], "none")
        admin_browser.cookies.set("__Host-bridge_session", admin["session"])
        start = await browser.get("/oauth/authorize", params=PARAMS)
        assert (await google_callback(browser, start)).headers["location"] == "/oauth/consent"

        async def publish(published, revision):
            path = "/api/admin/v1/resources/ga4-main/ga4_property/123"
            headers = {"Origin": ORIGIN, "X-CSRF-Token": admin["csrf"], "Idempotency-Key": str(uuid4())}
            response = await admin_browser.put(path, headers=headers,
                                               json={"published": published, "expected_revision": revision})
            assert response.status_code == 200, response.text

        page = await browser.get("/oauth/consent")
        assert page.status_code == 200 and "公開 &lt;集計&gt;" not in page.text
        await publish(True, 0)
        page = await browser.get("/oauth/consent")
        assert "公開 &lt;集計&gt; (123)" in page.text
        assert "公開 <集計>" not in page.text
        await publish(False, 1)
        assert "公開 &lt;集計&gt;" not in (await browser.get("/oauth/consent")).text


async def test_admin_console_is_served_only_to_current_admin(product):
    from html import unescape
    import re

    _, _, build = product
    app = build()
    transport = httpx2.ASGITransport(app=app)
    async with app.lifespan(), httpx2.AsyncClient(transport=transport, base_url=ORIGIN) as browser:
        anonymous = await browser.get("/admin")
        assert anonymous.status_code == 303 and anonymous.headers["location"] == "/admin/login"
        admin = login(app, ENV["BOOTSTRAP_ADMIN_EMAIL"], ENV["BOOTSTRAP_ADMIN_GOOGLE_SUB"])
        app.identity.invite(admin["session"], admin["csrf"], ORIGIN, "reader@gmail.com", "user")
        reader = login(app, "reader@gmail.com", "reader-sub")
        browser.cookies.set("__Host-bridge_session", reader["session"])
        assert (await browser.get("/admin")).status_code == 403
        browser.cookies.set("__Host-bridge_session", admin["session"])
        browser.cookies.set("__Host-bridge_csrf", admin["csrf"])
        response = await browser.get("/admin")
        assert response.status_code == 200 and "GA4 Bridge 管理" in response.text
        csrf = re.search(r'<meta name="bridge-csrf" content="([^"]+)">', response.text)
        assert csrf and unescape(csrf[1]) == admin["csrf"]
        assert response.headers["cache-control"] == "no-store"
        assert "script-src 'self'" in response.headers["content-security-policy"]
        assert (await browser.get("/admin/assets/admin.js")).status_code == 200


async def test_mcp_reads_only_published_versions_and_audits_committed_operations(product):
    import json
    from conftest import running
    from test_gateway_mcp import VERIFIER, client as mcp_session, payload
    from uuid import uuid4

    store, _, build = product
    app = build()
    async with running(app) as uri:
        admin = login(app, ENV["BOOTSTRAP_ADMIN_EMAIL"], ENV["BOOTSTRAP_ADMIN_GOOGLE_SUB"])
        admin_id = app.identity.session(admin["session"])["user_id"]
        uid = app.identity.invite(admin["session"], admin["csrf"], ORIGIN, "reader@gmail.com", "user")
        login(app, "reader@gmail.com", "reader-m4-sub")
        callback = "http://127.0.0.1/callback"
        app.core.register_client("fixture", "Fixture", [callback], "none")
        code = app.core.issue_code(uid, app.core.validate_authorization({
            "response_type": "code", "client_id": "fixture", "redirect_uri": callback,
            "resource": app.core.resource, "scope": "bridge:read", "state": "fixture",
            "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM", "code_challenge_method": "S256",
        }))
        token = app.core.exchange_code(code, client_id="fixture", redirect_uri=callback, resource=app.core.resource,
                                       verifier=VERIFIER)["access_token"]
        env = SimpleNamespace(tokens={"alice": token})
        pid = "123456789"
        base = "/api/admin/v1"
        transport = httpx2.ASGITransport(app=app)

        async with httpx2.AsyncClient(transport=transport, base_url=ORIGIN) as browser, mcp_session(uri, env) as mcp:
            browser.cookies.set("__Host-bridge_session", admin["session"])

            async def write(method, path, body):
                return await browser.request(method, base + path, json=body, headers={
                    "Origin": ORIGIN, "X-CSRF-Token": admin["csrf"], "Idempotency-Key": str(uuid4()),
                })

            async def context():
                return payload(await mcp.call_tool("bridge_get_context", {"property_id": pid}))

            resource = "/resources/ga4-main/ga4_property/" + pid
            assert (await write("PUT", resource, {"expected_revision": 0, "published": True})).status_code == 200
            assert (await context())["status"] == "not_configured"
            history = "/definition-streams/company/publications"
            company = {"schema_version": "1.0", "document_kind": "company",
                       "company": {"name": "会社", "business_context": "private-fixture-definition-fragment"}}
            first = (await write("POST", "/definition-versions", company)).json()["data"]["version_id"]
            assert (await context())["status"] == "not_configured"
            assert (await write("POST", history, {"version_id": first, "expected_revision": 0, "action": "publish"})).status_code == 200
            assert (await context())["data"]["company"]["version_id"] == first
            assert (await write("POST", "/definition-versions", {**company, "schema_version": "invalid"})).status_code == 422
            assert (await context())["data"]["company"]["version_id"] == first
            second_document = {**company, "company": {"name": "新版", "business_context": "changed"}}
            second = (await write("POST", "/definition-versions", second_document)).json()["data"]["version_id"]
            assert (await context())["data"]["company"]["version_id"] == first
            assert (await write("POST", history, {"version_id": second, "expected_revision": 1, "action": "publish"})).status_code == 200

            prop = json.loads((Path(__file__).resolve().parents[3] / "config/examples/ga4-definition.json").read_text())
            property_version = (await write("POST", "/definition-versions", prop)).json()["data"]["version_id"]
            property_history = "/definition-streams/ga4-main:ga4_property:" + pid + "/publications"
            assert (await write("POST", property_history, {"version_id": property_version,
                                 "expected_revision": 0, "action": "publish"})).status_code == 200
            value = await context()
            assert value["data"]["company"]["version_id"] == second
            assert value["data"]["property"]["version_id"] == property_version
            assert (await write("POST", history, {"version_id": first, "expected_revision": 2, "action": "rollback"})).status_code == 200
            assert (await context())["data"]["company"]["document"] == company
            assert (await write("PUT", resource, {"expected_revision": 1, "published": False})).status_code == 200
            assert (await context())["error"]["code"] == "RESOURCE_NOT_ALLOWED"
            action = await browser.post("/internal/audit-flush", headers={"Authorization": "Bearer fixture-scheduler-token"})
            assert action.status_code == 200, action.text

        sink = app.maintenance.outbox.sink
        by_action = {}
        for event in sink.events:
            by_action.setdefault(event["action"], []).append(event)
        rollbacks = by_action["definition_rollback"]
        assert [(event["actor_id"], event["target_id"], event["revision"]) for event in rollbacks] == [
            (admin_id, "company", 3),
        ]
        mcp_events = by_action["bridge_get_context"]
        assert any(event["actor_id"] == uid and event["outcome"] == "completed"
                   and event["resource_ref"]["external_id"] == "properties/" + pid for event in mcp_events)
        text = json.dumps(sink.events)
        for value in [token, admin["session"], admin["csrf"], "reader@gmail.com", "private-fixture-definition-fragment"]:
            assert value not in text


async def test_product_logout_ends_session_before_offering_explicit_sign_in(product):
    _, _, build = product
    app = build()
    transport = httpx2.ASGITransport(app=app)
    async with app.lifespan(), httpx2.AsyncClient(transport=transport, base_url=ORIGIN) as browser:
        admin = login(app, ENV["BOOTSTRAP_ADMIN_EMAIL"], ENV["BOOTSTRAP_ADMIN_GOOGLE_SUB"])
        browser.cookies.set("__Host-bridge_session", admin["session"], domain="bridge.example", path="/")
        response = await browser.post("/admin/logout", data={"csrf": admin["csrf"]}, headers={"Origin": ORIGIN})
        assert response.status_code == 303
        assert response.headers["location"] == "/admin/signed-out"
        page = await browser.get("/admin/signed-out")
        assert page.status_code == 200 and 'href="/admin/login"' in page.text
        stale = await browser.get("/admin", headers={"Cookie": "__Host-bridge_session=" + admin["session"]})
        assert stale.status_code == 303


async def test_restored_database_refuses_startup_until_matching_reset_completed(product):
    from gateway_application import RuntimeStartupError
    from product_app import create_app
    from settings import GatewaySettings

    store, connector, _ = product
    recovery_id = "9df6c4ac-b731-4c1a-ae97-5fda280e5a4e"
    settings = GatewaySettings.from_dict({**CONFIG, "required_recovery_id": recovery_id}, environ=ENV)

    def build():
        return create_app(settings, store=store, credential_provider=CredentialFixture(),
                          connector=connector, google=SimpleNamespace(), audit_sink=SinkFixture(),
                          scheduler_verifier=SchedulerFixture())

    for marker in (None, {"operation_id": recovery_id, "state": "in_progress"},
                   {"operation_id": CONFIG["namespace"], "state": "completed"}):
        store.docs[("organization", "recovery")] = marker
        app = build()
        with pytest.raises(RuntimeStartupError):
            async with app.lifespan():
                pytest.fail("Restored gateway started without a completed recovery marker")
    store.docs[("organization", "control")] = {"bootstrap_completed": True}
    store.docs[("organization", "recovery")] = {"operation_id": recovery_id, "state": "completed",
                                                     "database": CONFIG["firestore_database"]}
    app = build()
    async with app.lifespan(), httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=ORIGIN) as client:
        assert (await client.get("/health")).status_code == 200


def test_bootstrap_identity_secret_is_one_verified_pair():
    import json

    from settings import ConfigurationError, GatewaySettings

    claims = {"iss": "https://accounts.google.com", "email_verified": True,
              "email": "correct@example.com", "sub": "atomic-google-sub"}
    env = {**ENV, "BOOTSTRAP_ADMIN_IDENTITY": json.dumps(claims)}
    settings = GatewaySettings.from_dict(CONFIG, environ=env)
    assert (settings.bootstrap_email, settings.bootstrap_sub) == (claims["email"], claims["sub"])

    invalid = {**env, "BOOTSTRAP_ADMIN_IDENTITY": json.dumps({**claims, "email_verified": False})}
    with pytest.raises(ConfigurationError):
        GatewaySettings.from_dict(CONFIG, environ=invalid)


def test_bigquery_profiles_reject_shared_service_identities():
    from settings import GatewaySettings, ConfigurationError
    profile = {"execution_project":"billing-project", "source_project":"source-project",
               "source_dataset":"source", "location":"asia-northeast1", "maximum_bytes_billed":10485760,
               "views":["source-project.public.sales"], "free_account":"reader-free@source-project.iam.gserviceaccount.com",
               "fixed_account":"reader-fixed@source-project.iam.gserviceaccount.com"}
    assert GatewaySettings.from_dict({**CONFIG, "connection_profiles":{"demo": profile}}, environ=ENV).connection_profiles
    with pytest.raises(ConfigurationError):
        GatewaySettings.from_dict({**CONFIG, "connection_profiles":{"demo": profile, "second": profile}}, environ=ENV)


def test_bigquery_profiles_cannot_own_the_same_upstream_view_grant():
    from settings import GatewaySettings, ConfigurationError
    profile = {"execution_project":"billing-project","source_project":"source-project","source_dataset":"src",
               "location":"asia-northeast1","maximum_bytes_billed":10485760,"views":["source-project.pub.sales"],
               "free_account":"reader-free@source-project.iam.gserviceaccount.com","fixed_account":"reader-fixed@source-project.iam.gserviceaccount.com"}
    second = {**profile, "free_account":"second-free@source-project.iam.gserviceaccount.com",
              "fixed_account":"second-fixed@source-project.iam.gserviceaccount.com"}
    with pytest.raises(ConfigurationError):
        GatewaySettings.from_dict({**CONFIG, "connection_profiles":{"one":profile,"two":second}}, environ=ENV)
