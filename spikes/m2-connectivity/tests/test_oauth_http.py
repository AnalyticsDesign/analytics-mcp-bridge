"""外部IdPだけをfixture化し、HTTP→共有state→token認証を実行する。"""
import re
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2 as httpx
import pytest
from starlette.responses import JSONResponse

from identity_core import IdentityCore
from oauth_core import OAuthCore
from oauth_http import create_oauth_app, FLOW_COOKIE, SESSION_COOKIE, CSRF_COOKIE
from oauth_support import MemoryDocs

ORIGIN = "https://bridge.example"
RESOURCE = ORIGIN + "/mcp"
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
PARAMS = {"response_type": "code", "client_id": "codex", "redirect_uri": "http://127.0.0.1:54321/callback",
    "resource": RESOURCE, "scope": "bridge:read", "state": "outer-state-+/%value",
    "code_challenge": "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM", "code_challenge_method": "S256"}
ADMIN = {"iss": "https://accounts.google.com", "sub": "fixture-admin", "email": "admin@gmail.com", "email_verified": True}
READER = {"iss": "https://accounts.google.com", "sub": "fixture-reader", "email": "reader@gmail.com", "email_verified": True}

class GoogleFixture:
    def __init__(self): self.claims, self.failure = READER, False
    async def authorization_url(self, state, flow):
        return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({"state": state, "nonce": flow["nonce"]})
    async def verify_code(self, code, flow):
        if self.failure: raise RuntimeError("fixture-secret-provider-error")
        if code != "google-fixture-code": raise ValueError("Unexpected fixture code")
        return self.claims

@pytest.fixture
def environment():
    docs = MemoryDocs(); clock = [1000.0]
    core = OAuthCore(docs, ORIGIN, now=lambda: clock[0])
    identity = IdentityCore(docs, ORIGIN, now=lambda: clock[0])
    identity.bootstrap(ADMIN, expected_email=ADMIN["email"], expected_sub=ADMIN["sub"])
    admin = identity.login_verified(ADMIN)
    reader_id = identity.invite(admin["session"], admin["csrf"], ORIGIN, READER["email"], "user")
    core.register_client("codex", "Codex fixture", ["http://127.0.0.1/callback"], "none")
    core.register_client("other", "Other <img src=x> fixture", ["https://other.example/callback"], "none")
    google = GoogleFixture()
    async def mcp(scope, receive, send):
        return await JSONResponse({"actor": scope["bridge_actor"]["user_id"]})(scope, receive, send)
    app = create_oauth_app(core, identity, google, mcp_app=mcp,
        registration_templates=[{"client_name": "Approved Codex", "redirect_uris": ["http://127.0.0.1/callback"], "token_endpoint_auth_method": "none"}],
        public_resource_labels=["GA4 property 123456789"])
    return dict(app=app, core=core, identity=identity, google=google, docs=docs, clock=clock, reader_id=reader_id, admin=admin)

def client(env):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=env["app"]), base_url=ORIGIN, follow_redirects=False)

async def google_callback(browser, start):
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    return await browser.get("/auth/google/callback", params={"state": state, "code": "google-fixture-code"})

def consent_fields(page):
    return dict(re.findall(r'name="([^"]+)" value="([^"]*)"', page.text))

async def current_fields(browser): return consent_fields(await browser.get("/oauth/consent"))

async def authorize(browser, params=PARAMS, *, return_fields=False):
    start = await browser.get("/oauth/authorize", params=params)
    assert start.status_code == 302
    assert urlsplit(start.headers["location"]).netloc == "accounts.google.com"
    callback = await google_callback(browser, start)
    assert callback.status_code == 303 and callback.headers["location"] == "/oauth/consent"
    page = await browser.get("/oauth/consent")
    assert page.status_code == 200
    fields = consent_fields(page)
    accepted = await browser.post("/oauth/consent", data={**fields, "decision": "approve"}, headers={"Origin": ORIGIN})
    assert accepted.status_code == 303
    query = parse_qs(urlsplit(accepted.headers["location"]).query)
    assert query["state"] == [params["state"]] and query["iss"] == [ORIGIN]
    return (query["code"][0], fields) if return_fields else query["code"][0]

async def exchange(browser, code):
    return await browser.post("/oauth/token", data={"grant_type": "authorization_code", "client_id": "codex", "resource": RESOURCE,
        "code": code, "redirect_uri": PARAMS["redirect_uri"], "code_verifier": VERIFIER})

async def test_401_challenge_and_discovery_name_exact_issuer_resource_and_pkce(environment):
    async with client(environment) as browser:
        denied = await browser.post("/mcp", json={})
        assert denied.status_code == 401
        assert 'resource_metadata="https://bridge.example/.well-known/oauth-protected-resource/mcp"' in denied.headers["www-authenticate"]
        a = (await browser.get("/.well-known/oauth-protected-resource/mcp")).json()
        b = (await browser.get("/.well-known/oauth-protected-resource")).json()
        assert a == b and a["resource"] == RESOURCE and a["authorization_servers"] == [ORIGIN]
        metadata = (await browser.get("/.well-known/oauth-authorization-server")).json()
        assert metadata["issuer"] == ORIGIN and metadata["authorization_endpoint"] == ORIGIN + "/oauth/authorize"
        assert metadata["code_challenge_methods_supported"] == ["S256"]
        assert metadata["authorization_response_iss_parameter_supported"] is True
        assert metadata["token_endpoint_auth_methods_supported"] == ["none", "client_secret_basic"]
        assert not metadata.get("client_id_metadata_document_supported", False)

async def test_full_browser_flow_consent_code_exchange_refresh_and_bearer_boundary(environment):
    async with client(environment) as browser:
        code = await authorize(browser)
        token = await exchange(browser, code)
        assert token.status_code == 200 and token.headers["cache-control"] == "no-store"
        values = token.json()
        mcp = await browser.post("/mcp", headers={"Authorization": "Bearer " + values["access_token"]}, json={})
        assert mcp.status_code == 200 and mcp.json()["actor"] == environment["reader_id"]
        assert (await browser.post("/mcp", json={})).status_code == 401  # CookieはBearerの代用にならない。
        assert (await exchange(browser, code)).status_code == 400
        updated = await browser.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": "codex", "resource": RESOURCE, "refresh_token": values["refresh_token"]})
        assert updated.status_code == 200
        assert (await browser.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": "codex", "resource": RESOURCE, "refresh_token": values["refresh_token"]})).status_code == 400
        assert (await browser.post("/mcp", headers={"Authorization": "Bearer " + updated.json()["access_token"]}, json={})).status_code == 401
        for name in [SESSION_COOKIE, CSRF_COOKIE, FLOW_COOKIE]:
            cookie = next(c for c in browser.cookies.jar if c.name == name)
            assert cookie.secure and cookie.path == "/"
        assert token.headers["referrer-policy"] == "no-referrer"

@pytest.mark.parametrize("extensions", [
    {"ui_locales": "ja-JP"},
    {"ui_locales": "ja-JP en-US", "future_client_hint": "fixture-ignored-hint"},
])
async def test_authorize_ignores_extensions_through_login_consent_and_token_exchange(environment, extensions):
    # OAuth追加hintがGoogleへ渡ったり、同意・codeへ保存される回帰も検出する。
    async with client(environment) as browser:
        code = await authorize(browser, {**PARAMS, **extensions})
        assert (await exchange(browser, code)).status_code == 200
        again = await browser.get("/oauth/authorize", params={**PARAMS, **extensions})
        assert again.status_code == 303 and again.headers["location"] == "/oauth/consent"
        assert (await browser.get("/oauth/consent")).status_code == 200
    for record in environment["docs"].docs.values():
        assert not set(extensions).intersection(record.get("authorization") or {})
        assert not set(extensions).intersection(record)


@pytest.mark.parametrize("changes", [
    {"redirect_uri": "https://evil.example/callback"},
    {"resource": "https://evil.example/mcp"},
    {"scope": "bridge:write"},
    {"code_challenge_method": "plain"},
    {"code_challenge": "short"},
    {"client_id": "unregistered"},
    {"state": ""},
])
async def test_authorize_extensions_never_relax_security_validation(environment, changes):
    async with client(environment) as browser:
        response = await browser.get("/oauth/authorize", params={**PARAMS, "ui_locales": "ja-JP", **changes})
        assert response.status_code == 400 and "location" not in response.headers
    assert not any(bucket == "oauth_states" for bucket, key in environment["docs"].docs)


@pytest.mark.parametrize("suffix", ["&ui_locales=ja-JP&ui_locales=en-US", "&hint=%ZZ", "&hint=%FF",
    "&hint=" + "x" * 16385, "".join(f"&hint{i}=x" for i in range(33))])
async def test_authorize_extensions_still_obey_query_parser_limits(environment, suffix):
    async with client(environment) as browser:
        response = await browser.get("/oauth/authorize?" + urlencode(PARAMS) + suffix)
        assert response.status_code == 400 and "location" not in response.headers


async def test_consent_html_preserves_same_origin_browser_form_submission(environment):
    # no-referrerは実ChromeのPOST Originをnullにし、正しい同意も403になる。
    async with client(environment) as browser:
        start = await browser.get("/oauth/authorize", params=PARAMS)
        assert start.headers["referrer-policy"] == "no-referrer"
        callback = await google_callback(browser, start)
        assert callback.headers["referrer-policy"] == "no-referrer"
        page = await browser.get("/oauth/consent")
        assert page.status_code == 200 and page.headers["referrer-policy"] == "same-origin"
        assert len(page.headers.get_list("referrer-policy")) == 1
        assert "form-action 'self'" in page.headers["content-security-policy"]
        accepted = await browser.post("/oauth/consent", data={**consent_fields(page), "decision": "approve"},
            headers={"Origin": ORIGIN})
        assert accepted.status_code == 303
        assert accepted.headers["referrer-policy"] == "no-referrer"


@pytest.mark.parametrize("which, expected_origin", [
    ("codex", "http://127.0.0.1:54321"),
    ("other", "https://other.example"),
    ("chatgpt", "https://chatgpt.com"),
])
async def test_consent_form_csp_allows_only_registered_callback_origin(environment, which, expected_origin):
    params = dict(PARAMS)
    if which == "other":
        params.update(client_id="other", redirect_uri="https://other.example/callback")
    elif which == "chatgpt":
        environment["core"].register_client("chatgpt", "ChatGPT", ["https://chatgpt.com/connector_platform_oauth_redirect"], "none")
        params.update(client_id="chatgpt", redirect_uri="https://chatgpt.com/connector_platform_oauth_redirect")
    async with client(environment) as browser:
        await google_callback(browser, await browser.get("/oauth/authorize", params=params))
        page = await browser.get("/oauth/consent", params={"redirect_uri": "https://evil.example/callback"})
        assert page.status_code == 200
        policies = page.headers.get_list("content-security-policy")
        assert len(policies) == 1
        actions = next(part.strip().split() for part in policies[0].split(";") if part.strip().startswith("form-action "))
        assert actions == ["form-action", "'self'", expected_origin]
        assert "evil.example" not in policies[0]
        assert "default-src 'none'" in policies[0] and "frame-ancestors 'none'" in policies[0]


async def test_consent_csp_rejects_unsafe_registered_authority_before_rendering(environment):
    uri = "https://other.example;report-to.example/callback"
    environment["core"].register_client("unsafe", "Unsafe fixture", [uri], "none")
    async with client(environment) as browser:
        await google_callback(browser, await browser.get("/oauth/authorize", params={**PARAMS, "client_id": "unsafe", "redirect_uri": uri}))
        page = await browser.get("/oauth/consent")
        assert page.status_code == 400
        assert page.headers["referrer-policy"] == "no-referrer"
        assert "report-to.example" not in page.headers["content-security-policy"]
    assert not any(bucket == "oauth_codes" for bucket, key in environment["docs"].docs)


async def test_non_form_and_forbidden_consent_responses_keep_no_referrer(environment):
    async with client(environment) as browser:
        for path, status in [("/oauth/consent", 403), ("/admin", 401),
                             ("/.well-known/oauth-authorization-server", 200)]:
            response = await browser.get(path)
            assert response.status_code == status
            assert response.headers["referrer-policy"] == "no-referrer"
        await google_callback(browser, await browser.get("/oauth/authorize", params=PARAMS))
        response = await browser.post("/oauth/consent", data={**await current_fields(browser), "decision": "approve"},
            headers={"Origin": "null"})
        assert response.status_code == 403
        assert response.headers["referrer-policy"] == "no-referrer"
        assert not any(bucket == "oauth_codes" for bucket, key in environment["docs"].docs)


async def test_login_alone_never_issues_code_and_existing_login_still_requires_client_consent(environment):
    async with client(environment) as browser:
        start = await browser.get("/oauth/authorize", params=PARAMS)
        callback = await google_callback(browser, start)
        assert callback.headers["location"] == "/oauth/consent"
        assert not any(bucket == "oauth_codes" for bucket, key in environment["docs"].docs)
        assert (await browser.post("/oauth/consent", data={**await current_fields(browser), "decision": "approve", "csrf": "wrong"}, headers={"Origin": ORIGIN})).status_code == 403
        await browser.post("/oauth/consent", data={**await current_fields(browser), "decision": "approve"}, headers={"Origin": ORIGIN})
        other = await browser.get("/oauth/authorize", params={**PARAMS, "client_id": "other", "redirect_uri": "https://other.example/callback"})
        assert other.status_code == 303 and other.headers["location"] == "/oauth/consent"
        page = await browser.get("/oauth/consent")
        assert "Other &lt;img src=x&gt; fixture" in page.text and "<img src=x>" not in page.text
        assert "123456789" in page.text
        denied = await browser.post("/oauth/consent", data={**consent_fields(page), "decision": "deny"}, headers={"Origin": ORIGIN})
        query = parse_qs(urlsplit(denied.headers["location"]).query)
        assert query["error"] == ["access_denied"] and "code" not in query

async def test_transferred_google_callback_and_replay_do_not_authenticate_another_browser(environment):
    async with client(environment) as rightful, client(environment) as attacker:
        start = await rightful.get("/oauth/authorize", params=PARAMS)
        bad = await google_callback(attacker, start)
        assert bad.status_code == 303 and bad.headers["location"] == "/auth/error"
        assert SESSION_COOKIE not in attacker.cookies
        good = await google_callback(rightful, start)
        assert good.headers["location"] == "/oauth/consent"
        replay = await google_callback(rightful, start)
        assert replay.headers["location"] == "/auth/error"

@pytest.mark.parametrize("case", ["expired", "wrong_purpose", "unregistered", "provider_error", "missing_state", "duplicate_state"])
async def test_google_failure_is_queryless_and_never_creates_session(environment, case, caplog):
    async with client(environment) as browser:
        start = await browser.get("/oauth/authorize", params=PARAMS)
        state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
        if case == "expired": environment["clock"][0] += 600
        elif case == "wrong_purpose":
            for (bucket, key), record in environment["docs"].docs.items():
                if bucket == "oauth_states": record["purpose"] = "unknown-purpose"
        elif case == "unregistered": environment["google"].claims = {**READER, "email": "unknown@gmail.com"}
        elif case == "provider_error": environment["google"].failure = True
        params = [("state", state), ("code", "google-fixture-code")]
        if case == "missing_state": params = [("code", "google-fixture-code")]
        elif case == "duplicate_state": params.append(("state", state))
        result = await browser.get("/auth/google/callback", params=params)
        assert result.status_code == 303 and result.headers["location"] == "/auth/error"
        assert SESSION_COOKIE not in browser.cookies
        assert "fixture-secret-provider-error" not in result.text + caplog.text

async def test_external_mail_pending_binding_has_no_browser_or_mcp_token(environment):
    env = environment
    env["identity"].invite(env["admin"]["session"], env["admin"]["csrf"], ORIGIN, "outside@example.net", "user")
    env["google"].claims = {**READER, "email": "outside@example.net"}
    async with client(env) as browser:
        response = await google_callback(browser, await browser.get("/oauth/authorize", params=PARAMS))
        assert response.headers["location"] == "/auth/pending"
        assert SESSION_COOKIE not in browser.cookies
        assert not any(bucket == "oauth_codes" for bucket, key in env["docs"].docs)

async def test_admin_login_flow_cannot_be_repurposed_to_issue_mcp_code(environment):
    env = environment; env["google"].claims = ADMIN
    async with client(env) as browser:
        callback = await google_callback(browser, await browser.get("/admin/login"))
        assert callback.headers["location"] == "/admin"
        assert (await browser.get("/admin")).status_code == 200
        assert (await browser.post("/oauth/consent", data={**await current_fields(browser), "decision": "approve"}, headers={"Origin": ORIGIN})).status_code == 403
        assert not any(bucket == "oauth_codes" for bucket, key in env["docs"].docs)

async def test_user_and_bearer_cannot_enter_admin_and_stopping_user_blocks_new_requests(environment):
    env = environment
    async with client(env) as browser:
        token = (await exchange(browser, await authorize(browser))).json()["access_token"]
        assert (await browser.get("/admin")).status_code == 403
        async with client(env) as bearer:
            assert (await bearer.get("/admin", headers={"Authorization": "Bearer " + token})).status_code == 401
        env["identity"].update_user(env["admin"]["session"], env["admin"]["csrf"], ORIGIN, env["reader_id"], 2, status="suspended")
        assert (await browser.post("/mcp", headers={"Authorization": "Bearer " + token}, json={})).status_code == 403
        assert (await browser.get("/oauth/consent")).status_code == 403

@pytest.mark.parametrize("origin", [None, "null", "https://evil.example"])
async def test_consent_requires_exact_origin(environment, origin):
    async with client(environment) as browser:
        await google_callback(browser, await browser.get("/oauth/authorize", params=PARAMS))
        response = await browser.post("/oauth/consent", data={**await current_fields(browser), "decision": "approve"}, headers={"Origin": origin} if origin else {})
        assert response.status_code == 403
        assert not any(bucket == "oauth_codes" for bucket, key in environment["docs"].docs)

@pytest.mark.parametrize("suffix", ["&client_id=other", "&resource=https%3A%2F%2Fevil.example", "&redirect_uri=https%3A%2F%2Fevil.example"])
async def test_duplicate_authorize_parameters_are_rejected_before_google(environment, suffix):
    async with client(environment) as browser:
        response = await browser.get("/oauth/authorize?" + urlencode(PARAMS) + suffix)
        assert response.status_code == 400 and "location" not in response.headers

async def test_limited_dcr_is_bounded_and_never_registers_unknown_redirects(environment):
    metadata = {"client_name": "Approved Codex", "redirect_uris": ["http://127.0.0.1:54321/callback"], "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}
    async with client(environment) as browser:
        first = await browser.post("/oauth/register", json=metadata)
        assert first.status_code == 201
        again = await browser.post("/oauth/register", json={**metadata, "redirect_uris": ["http://127.0.0.1:54322/callback"]})
        assert again.status_code == 201 and first.json()["client_id"] == again.json()["client_id"]
        assert "client_secret" not in first.json()
        for changes in [{"client_name": "Unapproved"}, {"redirect_uris": ["https://evil.example/callback"]}, {"redirect_uris": ["http://localhost:54321/callback"]}, {"token_endpoint_auth_method": "client_secret_post"}]:
            denied = await browser.post("/oauth/register", json={**metadata, **changes})
            assert denied.status_code == 400

@pytest.mark.parametrize("body", ["grant_type=authorization_code&client_id=codex&client_id=other", "grant_type=authorization_code&resource=one&resource=two", "grant_type=authorization_code&code=%FF", "grant_type=authorization_code&code=%ZZ"])
async def test_token_endpoint_rejects_duplicate_or_malformed_form(environment, body):
    async with client(environment) as browser:
        response = await browser.post("/oauth/token", content=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert response.status_code == 400 and response.json()["error"] == "invalid_request"

async def test_unknown_host_origin_oversized_input_and_db_failure_are_fail_closed(environment, caplog):
    async with client(environment) as browser:
        assert (await browser.get("/.well-known/oauth-authorization-server", headers={"Host": "evil.example"})).status_code == 403
        assert (await browser.post("/mcp", headers={"Origin": "https://evil.example"}, json={})).status_code == 403
        assert (await browser.post("/oauth/token", content="x" * 16385, headers={"Content-Type": "application/x-www-form-urlencoded"})).status_code == 413
        def unavailable(callback): raise RuntimeError("fixture-sensitive-database-detail")
        environment["docs"].atomic = unavailable
        response = await browser.post("/mcp", headers={"Authorization": "Bearer fixture"}, json={})
        assert response.status_code == 503
        assert "fixture-sensitive-database-detail" not in response.text + caplog.text


async def test_refresh_requires_explicit_resource_and_bad_basic_auth_advertises_method(environment):
    async with client(environment) as browser:
        token = (await exchange(browser, await authorize(browser))).json()
        missing = await browser.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": "codex", "refresh_token": token["refresh_token"]})
        assert missing.status_code == 400
        still_valid = await browser.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": "codex", "resource": RESOURCE, "refresh_token": token["refresh_token"]})
        assert still_valid.status_code == 200
        bad = await browser.post("/oauth/token", data={"grant_type": "refresh_token", "resource": RESOURCE, "refresh_token": "fixture"}, headers={"Authorization": "Basic /w=="})
        assert bad.status_code == 401 and bad.headers["www-authenticate"].startswith("Basic ")

@pytest.mark.parametrize("path,method,payload", [("/admin/login", "GET", None), ("/oauth/register", "POST", {"client_name": "Approved Codex", "redirect_uris": ["http://127.0.0.1:54321/callback"]}), ("/oauth/authorize", "GET", PARAMS)])
async def test_router_db_failure_returns_one_safe_503_without_provider_details(environment, path, method, payload, caplog):
    def unavailable(callback): raise RuntimeError("fixture-sensitive-store-detail")
    environment["docs"].atomic = unavailable
    async with client(environment) as browser:
        response = await browser.request(method, path, params=payload if method == "GET" else None, json=payload if method == "POST" else None)
        assert response.status_code == 503
        assert response.json() == {"error": "STORE_UNAVAILABLE"}
        assert "fixture-sensitive-store-detail" not in response.text + caplog.text

async def test_consent_replay_after_success_has_no_second_code(environment):
    async with client(environment) as browser:
        code, fields = await authorize(browser, return_fields=True)
        again = await browser.post("/oauth/consent", data={**fields, "decision": "approve"}, headers={"Origin": ORIGIN})
        assert again.status_code == 403
        assert len([key for bucket, key in environment["docs"].docs if bucket == "oauth_codes"]) == 1

async def test_logout_cannot_be_triggered_by_get_or_wrong_origin(environment):
    env = environment; env["google"].claims = ADMIN
    async with client(env) as browser:
        await google_callback(browser, await browser.get("/admin/login"))
        assert (await browser.get("/admin/logout")).status_code == 405
        assert (await browser.post("/admin/logout", data={"csrf": browser.cookies.get(CSRF_COOKIE)})).status_code == 403
        assert (await browser.get("/admin")).status_code == 200
        assert (await browser.post("/admin/logout", data={"csrf": browser.cookies.get(CSRF_COOKIE)}, headers={"Origin": ORIGIN})).status_code == 303
        assert (await browser.get("/admin")).status_code == 401


async def test_old_consent_page_cannot_approve_a_different_tab_client(environment):
    async with client(environment) as browser:
        await authorize(browser)
        first = await browser.get("/oauth/authorize", params=PARAMS)
        assert first.headers["location"] == "/oauth/consent"
        page_a = await browser.get("/oauth/consent")
        import re
        fields_a = dict(re.findall(r'name="([^"]+)" value="([^"]*)"', page_a.text))
        before = len([key for bucket, key in environment["docs"].docs if bucket == "oauth_codes"])
        second = await browser.get("/oauth/authorize", params={**PARAMS, "client_id": "other", "redirect_uri": "https://other.example/callback"})
        assert second.headers["location"] == "/oauth/consent"
        stale = await browser.post("/oauth/consent", data={**fields_a, "decision": "approve"}, headers={"Origin": ORIGIN})
        assert stale.status_code == 403
        assert len([key for bucket, key in environment["docs"].docs if bucket == "oauth_codes"]) == before

async def test_approved_cross_origin_browser_gets_only_explicit_cors_permissions(environment):
    async def mcp(scope, receive, send): return await JSONResponse({"ok": True})(scope, receive, send)
    environment["app"] = create_oauth_app(environment["core"], environment["identity"], environment["google"], mcp_app=mcp,
        allowed_origins=["https://approved.example"])
    async with client(environment) as browser:
        headers = {"Origin": "https://approved.example", "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization,content-type,mcp-protocol-version"}
        preflight = await browser.options("/mcp", headers=headers)
        assert preflight.status_code == 204
        assert preflight.headers["access-control-allow-origin"] == "https://approved.example"
        assert "POST" in preflight.headers["access-control-allow-methods"]
        assert preflight.headers.get("access-control-allow-credentials") != "true"
        discovery = await browser.get("/.well-known/oauth-authorization-server", headers={"Origin": "https://approved.example"})
        assert discovery.headers["access-control-allow-origin"] == "https://approved.example"
        denied = await browser.post("/mcp", json={}, headers={"Origin": "https://approved.example"})
        assert denied.status_code == 401 and "WWW-Authenticate" in denied.headers["access-control-expose-headers"]
        evil = await browser.options("/mcp", headers={**headers, "Origin": "https://evil.example"})
        assert evil.status_code == 403 and "access-control-allow-origin" not in evil.headers
        assert (await browser.options("/mcp", headers={**headers, "Access-Control-Request-Headers": "x-unapproved-header"})).status_code == 403


async def test_nonascii_consent_id_is_rejected_without_server_error(environment):
    async with client(environment) as browser:
        await google_callback(browser, await browser.get("/oauth/authorize", params=PARAMS))
        fields = await current_fields(browser)
        denied = await browser.post("/oauth/consent", data={**fields, "decision": "approve", "consent_id": "別の同意"}, headers={"Origin": ORIGIN})
        assert denied.status_code == 403
        valid = await browser.post("/oauth/consent", data={**fields, "decision": "approve"}, headers={"Origin": ORIGIN})
        assert valid.status_code == 303 and "code=" in valid.headers["location"]


async def test_registration_profile_is_only_enabled_by_server_configuration(environment):
    env = environment
    metadata = {"client_name": "Codex", "application_type": "native", "token_endpoint_auth_method": "none",
        "scope": "bridge:read", "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "redirect_uris": ["http://127.0.0.1:54321/callback/abcDEF12_-34"]}
    async with client(env) as browser:
        assert (await browser.post("/oauth/register", json=metadata)).status_code == 400
        assert (await browser.post("/oauth/register", json={**metadata, "_meta": {"registration_profiles": ["codex_cli_loopback_v1"]}})).status_code == 400
    profiles = ["codex_cli_loopback_v1"]
    app = create_oauth_app(env["core"], env["identity"], env["google"], mcp_app=env["app"].mcp_app,
                           registration_profiles=profiles)
    profiles.clear()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as browser:
        accepted = await browser.post("/oauth/register", json=metadata)
        assert accepted.status_code == 201
        assert accepted.json()["client_id"].startswith("dcrp-")
        assert (await browser.post("/oauth/register", json={**metadata, "_meta": {"registration_profiles": ["codex_cli_loopback_v1"]}})).status_code == 400
