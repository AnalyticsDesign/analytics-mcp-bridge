"""grantの取り違え、再使用、期限・停止の抜けでこのsuiteが失敗する。"""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json

import pytest

from oauth_core import OAuthCore, OAuthError
from oauth_support import MemoryDocs

ISSUER = "https://bridge.example"
RESOURCE = ISSUER + "/mcp"
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"

def seed(store, bucket, key, data):
    store.atomic(lambda tx: tx.put(bucket, key, data))

@pytest.fixture
def setup_core():
    store = MemoryDocs(); clock = [1000.0]
    core = OAuthCore(store, ISSUER, now=lambda: clock[0])
    seed(store, "users", "reader", {"status": "active", "token_version": 1, "role": "user", "binding_status": "bound"})
    core.register_client("codex", "Codex fixture", ["http://127.0.0.1/callback"], "none")
    core.register_client("other", "Other fixture", ["https://other.example/callback"], "none")
    params = {"response_type": "code", "client_id": "codex", "redirect_uri": "http://127.0.0.1:54321/callback",
        "resource": RESOURCE, "scope": "bridge:read", "state": "client-state",
        "code_challenge": CHALLENGE, "code_challenge_method": "S256"}
    return core, store, clock, params

def issue(core, params):
    authorization = core.validate_authorization(params)
    return core.issue_code("reader", authorization)

def exchange(core, code, params, **changes):
    return core.exchange_code(code, client_id=params["client_id"], redirect_uri=params["redirect_uri"],
        resource=changes.get("resource", RESOURCE), verifier=changes.get("verifier", VERIFIER))

def test_code_exchange_access_and_hash_only_persistence(setup_core):
    core, store, clock, params = setup_core
    code = issue(core, params); token = exchange(core, code, params)
    assert token["scope"] == "bridge:read" and token["expires_in"] == 900
    assert token["token_type"] == "Bearer"
    assert core.authenticate(token["access_token"])["user_id"] == "reader"
    saved = json.dumps(list(store.docs.items()))
    for raw in [code, token["access_token"], token["refresh_token"]]:
        assert raw not in saved and len(raw) >= 43
    with pytest.raises(OAuthError, match="invalid_grant"): exchange(core, code, params)

@pytest.mark.parametrize("changes", [
    {"client_id": "other"}, {"redirect_uri": "http://127.0.0.1:54321/other"},
    {"resource": "https://other.example/mcp"}, {"verifier": "z" * 64}, {"verifier": "short"}])
def test_wrong_code_binding_does_not_consume_legitimate_code(setup_core, changes):
    core, store, clock, params = setup_core; code = issue(core, params)
    call = dict(client_id="codex", redirect_uri=params["redirect_uri"], resource=RESOURCE, verifier=VERIFIER)
    with pytest.raises(OAuthError): core.exchange_code(code, **{**call, **changes})
    assert core.authenticate(exchange(core, code, params)["access_token"])["user_id"] == "reader"

@pytest.mark.parametrize("changes", [{"response_type": "token"}, {"resource": "https://other/mcp"},
    {"scope": "admin"}, {"scope": "bridge:read admin"}, {"code_challenge_method": "plain"},
    {"code_challenge": "short"}, {"client_id": "unknown"}, {"redirect_uri": "http://localhost:54321/callback"},
    {"redirect_uri": "http://127.0.0.1:54321/callback/"}, {"redirect_uri": "http://127.0.0.1:54321/callback?next=evil"}])
def test_authorization_rejects_unapproved_or_insecure_requests(setup_core, changes):
    core, store, clock, params = setup_core
    with pytest.raises(OAuthError): core.validate_authorization({**params, **changes})

def test_registered_https_redirect_requires_exact_uri(setup_core):
    core, store, clock, params = setup_core
    for uri in ["https://other.example/callback/", "https://other.example:443/callback", "https://other.example/callback#fragment"]:
        with pytest.raises(OAuthError): core.validate_authorization({**params, "client_id": "other", "redirect_uri": uri})
    assert core.validate_authorization({**params, "client_id": "other", "redirect_uri": "https://other.example/callback"})["client_id"] == "other"

def test_concurrent_code_exchange_has_one_winner(setup_core):
    core, store, clock, params = setup_core; code = issue(core, params)
    def attempt():
        try: return exchange(core, code, params)
        except OAuthError: return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: attempt(), range(2)))
    assert sum(result is not None for result in outcomes) == 1

def test_refresh_rotation_reuse_revokes_entire_family(setup_core):
    core, store, clock, params = setup_core
    first = exchange(core, issue(core, params), params)
    second = core.refresh(first["refresh_token"], "codex", RESOURCE)
    assert second["refresh_token"] != first["refresh_token"]
    assert core.authenticate(second["access_token"])["user_id"] == "reader"
    with pytest.raises(OAuthError): core.refresh(first["refresh_token"], "codex", RESOURCE)
    for token in [first, second]:
        with pytest.raises(OAuthError): core.authenticate(token["access_token"])
        with pytest.raises(OAuthError): core.refresh(token["refresh_token"], "codex", RESOURCE)

def test_concurrent_refresh_reuse_invalidates_returned_winner(setup_core):
    core, store, clock, params = setup_core
    first = exchange(core, issue(core, params), params)
    def attempt():
        try: return core.refresh(first["refresh_token"], "codex", RESOURCE)
        except OAuthError: return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: attempt(), range(2)))
    assert sum(result is not None for result in outcomes) == 1
    winner = next(value for value in outcomes if value)
    with pytest.raises(OAuthError): core.authenticate(winner["access_token"])

@pytest.mark.parametrize("client,resource", [("other", RESOURCE), ("codex", "https://other/mcp")])
def test_refresh_binding_mismatch_does_not_revoke_rightful_family(setup_core, client, resource):
    core, store, clock, params = setup_core
    first = exchange(core, issue(core, params), params)
    with pytest.raises(OAuthError): core.refresh(first["refresh_token"], client, resource)
    assert core.authenticate(first["access_token"])["user_id"] == "reader"
    assert core.refresh(first["refresh_token"], "codex", RESOURCE)["token_type"] == "Bearer"

def test_expiry_is_enforced_without_ttl_deletion_and_refresh_never_slides_past_30_days(setup_core):
    core, store, clock, params = setup_core
    expired_code = issue(core, params); clock[0] += 60
    with pytest.raises(OAuthError): exchange(core, expired_code, params)
    first = exchange(core, issue(core, params), params); started = clock[0]
    clock[0] += 900
    with pytest.raises(OAuthError): core.authenticate(first["access_token"])
    clock[0] = started + 30 * 86400 - 1
    second = core.refresh(first["refresh_token"], "codex", RESOURCE)
    clock[0] += 1
    with pytest.raises(OAuthError): core.refresh(second["refresh_token"], "codex", RESOURCE)

def test_suspension_and_reactivation_never_restore_old_grants(setup_core):
    core, store, clock, params = setup_core
    code = issue(core, params); first = exchange(core, issue(core, params), params)
    seed(store, "users", "reader", {"status": "suspended", "token_version": 2, "role": "user", "binding_status": "bound"})
    with pytest.raises(OAuthError): core.authenticate(first["access_token"])
    seed(store, "users", "reader", {"status": "active", "token_version": 2, "role": "user", "binding_status": "bound"})
    with pytest.raises(OAuthError): core.authenticate(first["access_token"])
    with pytest.raises(OAuthError): core.refresh(first["refresh_token"], "codex", RESOURCE)
    with pytest.raises(OAuthError): exchange(core, code, params)

def test_revocation_is_client_bound_and_idempotent(setup_core):
    core, store, clock, params = setup_core
    first = exchange(core, issue(core, params), params)
    core.revoke(first["refresh_token"], "other")
    assert core.authenticate(first["access_token"])["user_id"] == "reader"
    core.revoke(first["access_token"], "codex"); core.revoke(first["refresh_token"], "codex")
    core.revoke("unknown", "codex")
    with pytest.raises(OAuthError): core.authenticate(first["access_token"])

def test_disabled_client_invalidates_access_and_refresh(setup_core):
    core, store, clock, params = setup_core
    first = exchange(core, issue(core, params), params)
    def disable(tx):
        client = tx.get("oauth_clients", sha256(b"codex").hexdigest()); client["enabled"] = False; tx.put("oauth_clients", sha256(b"codex").hexdigest(), client)
    store.atomic(disable)
    with pytest.raises(OAuthError): core.authenticate(first["access_token"])
    with pytest.raises(OAuthError): core.refresh(first["refresh_token"], "codex", RESOURCE)


def basic(client, secret):
    import base64
    return "Basic " + base64.b64encode((client + ":" + secret).encode()).decode()

def test_client_authentication_uses_registered_method_and_hash_only_secret(setup_core):
    core, store, clock, params = setup_core
    secret = "fixture-confidential-client-secret-" + "x" * 40
    core.register_client("web", "Web fixture", ["https://web.example/callback"], "client_secret_basic", secret)
    assert core.authenticate_client({"client_id": "codex"}, None)["client_id"] == "codex"
    assert core.authenticate_client({}, basic("web", secret))["client_id"] == "web"
    assert core.authenticate_client({"client_id": "web"}, basic("web", secret))["client_id"] == "web"
    assert secret not in json.dumps(list(store.docs.items()))

@pytest.mark.parametrize("form,authorization", [
    ({"client_id": "web"}, None),
    ({"client_id": "web", "client_secret": "x" * 80}, None),
    ({}, basic("web", "wrong")),
    ({"client_id": "codex"}, basic("web", "wrong")),
    ({"client_id": "codex"}, basic("web", "x" * 80)),
    ({}, basic("codex", "unexpected")),
    ({"client_id": "codex", "client_secret": "unexpected"}, None),
    ({"client_id": "codex"}, "Bearer fixture"),
    ({"client_id": "unknown"}, None),
])
def test_client_authentication_never_falls_back_or_accepts_post_secret(setup_core, form, authorization):
    core, store, clock, params = setup_core
    core.register_client("web", "Web fixture", ["https://web.example/callback"], "client_secret_basic", "x" * 80)
    with pytest.raises(OAuthError, match="invalid_client"): core.authenticate_client(form, authorization)

@pytest.mark.parametrize("uri", ["http://external.example/callback", "https://*.example/callback", "https://web.example/callback#fragment"])
def test_client_registration_rejects_nonexact_or_insecure_redirects(setup_core, uri):
    core, store, clock, params = setup_core
    with pytest.raises(OAuthError): core.register_client("new", "Fixture", [uri], "none")


def test_unbound_invitation_cannot_receive_mcp_grant(setup_core):
    core, store, clock, params = setup_core
    seed(store, "users", "reader", {"status": "active", "binding_status": "invited", "token_version": 1, "role": "user"})
    with pytest.raises(OAuthError): issue(core, params)


def test_malformed_basic_auth_is_invalid_client_and_store_outage_is_not_hidden(setup_core):
    core, store, clock, params = setup_core
    with pytest.raises(OAuthError, match="invalid_client"):
        core.authenticate_client({}, "Basic /w==")
    def unavailable(callback): raise RuntimeError("fixture-store-unavailable")
    store.atomic = unavailable
    with pytest.raises(RuntimeError): core.authenticate_client({"client_id": "codex"}, None)
