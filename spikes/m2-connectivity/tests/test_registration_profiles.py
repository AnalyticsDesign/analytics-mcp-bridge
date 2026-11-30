"""Codex動的URIの厳密束縛・bounded登録・共有grantの停止と再起動を確認。"""
from copy import deepcopy
import pytest
from oauth_core import OAuthCore, OAuthError
from oauth_registration import RestrictedRegistration
from oauth_support import MemoryDocs

ISSUER = "https://bridge.example"
PROFILE = "codex_cli_loopback_v1"
URI = "http://127.0.0.1:54321/callback/aB012345_-xy"
VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
METADATA = {"client_name": "Codex", "application_type": "native", "token_endpoint_auth_method": "none",
    "scope": "bridge:read", "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"], "redirect_uris": [URI]}

@pytest.fixture
def env():
    store = MemoryDocs(); core = OAuthCore(store, ISSUER, now=lambda: 1000.0)
    store.atomic(lambda tx: tx.put("users", "reader", {"status": "active", "binding_status": "bound", "token_version": 1}))
    return core, store

def registration(core): return RestrictedRegistration(core, [], profiles=(PROFILE,))
def params(client_id, uri=URI):
    return {"client_id": client_id, "redirect_uri": uri, "resource": ISSUER + "/mcp", "scope": "bridge:read",
        "response_type": "code", "state": "client-state", "code_challenge": CHALLENGE, "code_challenge_method": "S256"}
def grant(core, client_id):
    code = core.issue_code("reader", core.validate_authorization(params(client_id)))
    return core.exchange_code(code, client_id=client_id, redirect_uri=URI, resource=core.resource, verifier=VERIFIER)
def profile_entry(store):
    entries = [(pair, data) for pair, data in store.docs.items() if pair[0] == "oauth_client_profiles"]
    assert len(entries) == 1
    return entries[0]

def test_observed_metadata_registers_fixed_response_without_per_client_document(env):
    core, store = env; registry = registration(core)
    assert len(store.docs) == 1  # constructor never writes
    response = registry.register(deepcopy(METADATA))
    assert {k: v for k, v in response.items() if k != "client_id"} == METADATA
    assert response["client_id"].startswith("dcrp-") and len(response["client_id"]) == 134
    assert not any(bucket == "oauth_clients" for bucket, _ in store.docs)
    _, record = profile_entry(store)
    assert record["enabled"] is True and set(record) == {"policy", "enabled"}
    assert core.authenticate_client({"client_id": response["client_id"]}, None)["name"] == "Codex"

def test_hundred_dynamic_registrations_keep_one_profile_and_port_does_not_change_id(env):
    core, store = env; registry = registration(core); ids = []
    for index in range(100):
        uri = f"http://127.0.0.1:{50000 + index}/callback/{index:012d}"
        ids.append(registry.register({**METADATA, "redirect_uris": [uri]})["client_id"])
    assert len(set(ids)) == 100 and len(store.docs) == 2
    first = registry.register(METADATA)["client_id"]
    for port in (1, 65535):
        assert registry.register({**METADATA, "redirect_uris": [URI.replace(":54321", f":{port}")]})["client_id"] == first

def test_authorization_allows_only_port_change_not_one_nonce_character(env):
    core, _ = env; client = registration(core).register(METADATA)["client_id"]
    assert core.validate_authorization(params(client, URI.replace(":54321", ":54322")))["client_id"] == client
    with pytest.raises(OAuthError): core.validate_authorization(params(client, URI[:-1] + "z"))

BAD_URIS = [
    URI.replace(":54321", ""), URI.replace(":54321", ":0"), URI.replace(":54321", ":65536"),
    URI.replace(":54321", ":054321"), URI.replace(":54321", ":+54321"), URI.replace(":54321", ":５４３２１"),
    URI + "?", URI + "?next=x", URI + "#", URI + "#fragment", URI + "/", URI + "/extra",
    URI.replace("http:", "HTTP:"), URI.replace("http:", "https:"), URI.replace("127.0.0.1", "localhost"),
    URI.replace("127.0.0.1", "127.0.0.2"), URI.replace("127.0.0.1", "127.1"), URI.replace("127.0.0.1", "[::1]"),
    URI.replace("127.0.0.1", "user@127.0.0.1"), URI.replace("127.0.0.1", "user:password@127.0.0.1"),
    URI.replace("aB", "%61B"), URI[:-1], URI + "z", URI + "\n", " " + URI,
    URI.replace("/callback/", "/callback//"), URI.replace("/callback/", "/elsewhere/"),
    URI.replace("aB", "a."), URI.replace("aB", "aé"), None, 1,
]
@pytest.mark.parametrize("uri", BAD_URIS)
def test_dcr_and_authorization_share_strict_uri_rejections(env, uri):
    core, _ = env; registry = registration(core); client = registry.register(METADATA)["client_id"]
    with pytest.raises(OAuthError): registry.register({**METADATA, "redirect_uris": [uri]})
    with pytest.raises(OAuthError): core.validate_authorization(params(client, uri))

@pytest.mark.parametrize("changes", [
    {"client_name": "codex"}, {"application_type": "web"}, {"token_endpoint_auth_method": "client_secret_basic"},
    {"scope": "bridge:read admin"}, {"grant_types": ["authorization_code"]}, {"response_types": ["token"]},
    {"redirect_uris": [URI, URI]}, {"redirect_uris": URI}, {"redirect_uris": []},
    {"client_uri": "https://external.example"}, {"logo_uri": "https://external.example"},
    {"jwks_uri": "https://external.example"}, {"client_id": "injected"}, {"scope": None},
])
def test_changed_or_unknown_metadata_is_rejected_without_writes(env, changes):
    core, store = env; before = deepcopy(store.docs)
    with pytest.raises(OAuthError): registration(core).register({**METADATA, **changes})
    assert store.docs == before

@pytest.mark.parametrize("missing", list(METADATA))
def test_profile_requires_all_observed_metadata(env, missing):
    core, store = env; metadata = deepcopy(METADATA); metadata.pop(missing)
    with pytest.raises(OAuthError): registration(core).register(metadata)
    assert len(store.docs) == 1

@pytest.mark.parametrize("profiles", [PROFILE, {PROFILE}, {"name": PROFILE}, ["unknown"], [1], None])
def test_only_explicit_enum_sequence_is_configurable(env, profiles):
    core, _ = env
    with pytest.raises(ValueError): RestrictedRegistration(core, [], profiles=profiles)

def test_constructor_is_offline_and_combined_config_count_is_bounded(env):
    template = {"client_name": "Static", "redirect_uris": ["https://static.example/callback"], "token_endpoint_auth_method": "none"}
    RestrictedRegistration(None, [template] * 7, profiles=[PROFILE])
    with pytest.raises(ValueError): RestrictedRegistration(None, [template] * 8, profiles=[PROFILE])

def test_profile_is_opt_in_and_unprovisioned_derived_id_does_not_authorize(env):
    core, store = env
    with pytest.raises(OAuthError): RestrictedRegistration(core, []).register(METADATA)
    client = registration(core).register(METADATA)["client_id"]
    pair, _ = profile_entry(store); store.atomic(lambda tx: tx.delete(*pair))
    with pytest.raises(OAuthError): core.validate_authorization(params(client))

@pytest.mark.parametrize("case", ["unknown_policy", "mutated_policy", "extra_policy_field", "missing_policy", "bad_enabled", "missing_enabled"])
def test_corrupt_profile_is_rejected_at_registration_and_resolution(env, case):
    core, store = env; registry = registration(core); client = registry.register(METADATA)["client_id"]
    pair, record = profile_entry(store)
    if case == "unknown_policy": client = "dcrp-" + "0" * 64 + client[69:]
    elif case == "mutated_policy": record["policy"]["client_name"] = "Imposter"
    elif case == "extra_policy_field": record["policy"]["extra"] = True
    elif case == "missing_policy": record.pop("policy")
    elif case == "bad_enabled": record["enabled"] = 1
    elif case == "missing_enabled": record.pop("enabled")
    store.atomic(lambda tx: tx.put(*pair, record))
    with pytest.raises(OAuthError): core.validate_authorization(params(client))
    if case != "unknown_policy":
        with pytest.raises(OAuthError): registry.register(METADATA)

@pytest.mark.parametrize("client", ["dcrp-invalid", "dcrp-" + "a" * 64 + "." + "b" * 63, "DCRP-" + "a" * 64 + "." + "b" * 64])
def test_forged_or_malformed_client_cannot_authorize(env, client):
    core, _ = env; registration(core).register(METADATA)
    with pytest.raises(OAuthError): core.validate_authorization(params(client))

def test_code_requires_complete_client_and_authorized_port(env):
    core, _ = env; registry = registration(core); client = registry.register(METADATA)["client_id"]
    other = registry.register({**METADATA, "redirect_uris": [URI[:-1] + "z"]})["client_id"]
    code = core.issue_code("reader", core.validate_authorization(params(client)))
    for client_id, uri in [(other, URI), (client, URI.replace(":54321", ":54322"))]:
        with pytest.raises(OAuthError): core.exchange_code(code, client_id=client_id, redirect_uri=uri, resource=core.resource, verifier=VERIFIER)
    assert core.exchange_code(code, client_id=client, redirect_uri=URI, resource=core.resource, verifier=VERIFIER)["token_type"] == "Bearer"

def test_disabled_profile_blocks_access_refresh_and_dcr_without_reenable(env):
    core, store = env; registry = registration(core); client = registry.register(METADATA)["client_id"]
    token = grant(core, client); pair, record = profile_entry(store); record["enabled"] = False
    store.atomic(lambda tx: tx.put(*pair, record))
    with pytest.raises(OAuthError): core.authenticate(token["access_token"])
    with pytest.raises(OAuthError): core.refresh(token["refresh_token"], client, core.resource)
    with pytest.raises(OAuthError): registry.register(METADATA)
    assert store.docs[pair]["enabled"] is False

def test_restart_and_removing_registration_config_preserve_shared_refresh(env):
    core, store = env; client = registration(core).register(METADATA)["client_id"]; token = grant(core, client)
    restarted = OAuthCore(store, ISSUER, now=lambda: 1000.0); RestrictedRegistration(restarted, [])
    assert restarted.authenticate(token["access_token"])["client_id"] == client
    rotated = restarted.refresh(token["refresh_token"], client, restarted.resource)
    assert restarted.authenticate(rotated["access_token"])["user_id"] == "reader"

def test_static_dcr_keeps_one_client_and_existing_port_exception(env):
    core, _ = env
    template = {"client_name": "Static", "redirect_uris": ["http://127.0.0.1/callback"], "token_endpoint_auth_method": "none"}
    registry = RestrictedRegistration(core, [template], profiles=[PROFILE])
    first = registry.register({"client_name": "Static", "redirect_uris": ["http://127.0.0.1:50001/callback"]})
    second = registry.register({"client_name": "Static", "redirect_uris": ["http://127.0.0.1:50002/callback"]})
    assert first["client_id"] == second["client_id"] and first["client_id"].startswith("dcr-")
    assert core.validate_authorization(params(first["client_id"], "http://127.0.0.1:50003/callback"))["client_id"] == first["client_id"]
    with pytest.raises(OAuthError): registry.register({"client_name": "Static", "redirect_uris": ["http://127.0.0.1:50001/callback/other"]})

ISS_PROFILE = "codex_cli_loopback_iss_v1"
ISS_URI = "http://127.0.0.1:54321/callback"
ISS_METADATA = {**METADATA, "redirect_uris": [ISS_URI]}
LEGACY_FINGERPRINT = "0095f5ba7da3ebae0a9ff418a25be52cd3377e956a38f65d8c10d8b856a789a0"

def iss_registration(core): return RestrictedRegistration(core, [], profiles=(ISS_PROFILE,))

def test_issuer_bound_profile_is_explicit_and_legacy_fingerprint_is_unchanged(env):
    from registration_profiles import CODEX_PROFILE_FINGERPRINT
    core, store = env
    assert CODEX_PROFILE_FINGERPRINT == LEGACY_FINGERPRINT
    before = deepcopy(store.docs)
    RestrictedRegistration(None, [], profiles=[PROFILE, ISS_PROFILE])
    with pytest.raises(OAuthError): registration(core).register(ISS_METADATA)
    assert store.docs == before
    with pytest.raises(OAuthError): iss_registration(core).register(METADATA)
    assert store.docs == before
    client = iss_registration(core).register(ISS_METADATA)
    assert {k: v for k, v in client.items() if k != "client_id"} == ISS_METADATA
    assert client["client_id"].split(".")[0] != "dcrp-" + LEGACY_FINGERPRINT
    pair, record = profile_entry(store)
    assert record["policy"]["profile"] == ISS_PROFILE
    assert record["policy"]["redirect_policy"]["path_pattern"] == "/callback"
    assert pair[1] == client["client_id"][5:69]
    assert not any(bucket == "oauth_clients" for bucket, _ in store.docs)


def test_both_profiles_remain_bounded_and_port_is_only_ignored_component(env):
    core, store = env
    registry = RestrictedRegistration(core, [], profiles=[PROFILE, ISS_PROFILE])
    legacy_client = registry.register(METADATA)["client_id"]
    clients = [registry.register({**ISS_METADATA, "redirect_uris": [ISS_URI.replace(":54321", f":{port}")]})["client_id"]
               for port in [1, 65535, *range(50000, 50100)]]
    assert len(set(clients)) == 1 and legacy_client != clients[0]
    profiles = [(key, value) for (bucket, key), value in store.docs.items() if bucket == "oauth_client_profiles"]
    assert len(profiles) == 2 and len(store.docs) == 3
    assert {entry[1]["policy"]["profile"] for entry in profiles} == {PROFILE, ISS_PROFILE}
    assert core.validate_authorization(params(clients[0], ISS_URI.replace(":54321", ":54322")))["client_id"] == clients[0]


ISS_BAD_URIS = [
    URI, ISS_URI.replace(":54321", ""), ISS_URI.replace(":54321", ":0"),
    ISS_URI.replace(":54321", ":65536"), ISS_URI.replace(":54321", ":054321"),
    ISS_URI.replace(":54321", ":+54321"), ISS_URI.replace(":54321", ":５４３２１"),
    ISS_URI + "?", ISS_URI + "?next=x", ISS_URI + "#", ISS_URI + "#fragment",
    ISS_URI + "/", ISS_URI + "/extra", ISS_URI + "\n", " " + ISS_URI,
    ISS_URI.replace("http:", "HTTP:"), ISS_URI.replace("http:", "https:"),
    ISS_URI.replace("127.0.0.1", "localhost"), ISS_URI.replace("127.0.0.1", "127.0.0.2"),
    ISS_URI.replace("127.0.0.1", "127.1"), ISS_URI.replace("127.0.0.1", "[::1]"),
    ISS_URI.replace("127.0.0.1", "user@127.0.0.1"),
    ISS_URI.replace("127.0.0.1", "user:password@127.0.0.1"),
    ISS_URI.replace("/callback", "/%63allback"), ISS_URI.replace("/callback", "//callback"),
    ISS_URI.replace("/callback", "/other"), None, 1,
]
@pytest.mark.parametrize("uri", ISS_BAD_URIS)
def test_issuer_bound_profile_rejects_noncanonical_uri_at_registration_and_authorization(env, uri):
    core, store = env; registry = iss_registration(core)
    client = registry.register(ISS_METADATA)["client_id"]; before = deepcopy(store.docs)
    with pytest.raises(OAuthError): registry.register({**ISS_METADATA, "redirect_uris": [uri]})
    with pytest.raises(OAuthError): core.validate_authorization(params(client, uri))
    assert store.docs == before


@pytest.mark.parametrize("change", [
    {"client_name": "codex"}, {"application_type": "web"}, {"token_endpoint_auth_method": "client_secret_basic"},
    {"scope": "bridge:read admin"}, {"grant_types": ["authorization_code"]}, {"response_types": ["token"]},
    {"redirect_uris": [ISS_URI, ISS_URI]}, {"redirect_uris": ISS_URI}, {"redirect_uris": []},
    {"client_uri": "https://external.example"}, {"scope": None},
])
def test_issuer_bound_profile_requires_exact_seven_metadata_fields(env, change):
    core, store = env; before = deepcopy(store.docs)
    with pytest.raises(OAuthError): iss_registration(core).register({**ISS_METADATA, **change})
    assert store.docs == before


@pytest.mark.parametrize("missing", list(ISS_METADATA))
def test_issuer_bound_profile_rejects_each_missing_field_without_writes(env, missing):
    core, store = env; before = deepcopy(store.docs); metadata = deepcopy(ISS_METADATA); metadata.pop(missing)
    with pytest.raises(OAuthError): iss_registration(core).register(metadata)
    assert store.docs == before


def test_profile_clients_paths_and_fingerprints_cannot_be_crossed(env):
    core, _ = env; registry = RestrictedRegistration(core, [], profiles=[PROFILE, ISS_PROFILE])
    old = registry.register(METADATA)["client_id"]; new = registry.register(ISS_METADATA)["client_id"]
    for client, uri in [(old, ISS_URI), (new, URI), (old[:70] + new[70:], URI), (new[:70] + old[70:], ISS_URI)]:
        with pytest.raises(OAuthError): core.validate_authorization(params(client, uri))


def test_issuer_bound_code_exchange_requires_exact_port_and_complete_profile_client(env):
    core, _ = env; registry = RestrictedRegistration(core, [], profiles=[PROFILE, ISS_PROFILE])
    old = registry.register(METADATA)["client_id"]; new = registry.register(ISS_METADATA)["client_id"]
    code = core.issue_code("reader", core.validate_authorization(params(new, ISS_URI)))
    for client, uri in [(old, ISS_URI), (new, ISS_URI.replace(":54321", ":54322")), (new, URI)]:
        with pytest.raises(OAuthError): core.exchange_code(code, client_id=client, redirect_uri=uri, resource=core.resource, verifier=VERIFIER)
    assert core.exchange_code(code, client_id=new, redirect_uri=ISS_URI, resource=core.resource, verifier=VERIFIER)["token_type"] == "Bearer"


@pytest.mark.parametrize("case", ["disabled", "unknown_policy", "mutated_policy", "extra_policy_field", "missing_policy", "bad_enabled", "missing_enabled", "legacy_policy"])
def test_issuer_bound_stopped_or_corrupt_profile_denies_without_repairing(env, case):
    core, store = env; registry = iss_registration(core); client = registry.register(ISS_METADATA)["client_id"]
    code = core.issue_code("reader", core.validate_authorization(params(client, ISS_URI)))
    token = core.exchange_code(code, client_id=client, redirect_uri=ISS_URI, resource=core.resource, verifier=VERIFIER)
    pair, record = profile_entry(store)
    if case == "disabled": record["enabled"] = False
    elif case == "unknown_policy": record["policy"]["profile"] = "unknown"
    elif case == "mutated_policy": record["policy"]["client_name"] = "Imposter"
    elif case == "extra_policy_field": record["policy"]["extra"] = True
    elif case == "missing_policy": record.pop("policy")
    elif case == "bad_enabled": record["enabled"] = 1
    elif case == "missing_enabled": record.pop("enabled")
    elif case == "legacy_policy":
        from registration_profiles import _CODEX_POLICY
        record["policy"] = deepcopy(_CODEX_POLICY)
    store.atomic(lambda tx: tx.put(*pair, record)); before = deepcopy(store.docs)
    with pytest.raises(OAuthError): core.authenticate(token["access_token"])
    with pytest.raises(OAuthError): core.refresh(token["refresh_token"], client, core.resource)
    with pytest.raises(OAuthError): core.validate_authorization(params(client, ISS_URI))
    with pytest.raises(OAuthError): registry.register(ISS_METADATA)
    assert store.docs == before


def test_enabling_new_profile_does_not_change_existing_grants_and_new_grants_survive_restart(env):
    core, store = env; old = registration(core).register(METADATA)["client_id"]; old_token = grant(core, old)
    new = iss_registration(core).register(ISS_METADATA)["client_id"]
    code = core.issue_code("reader", core.validate_authorization(params(new, ISS_URI)))
    new_token = core.exchange_code(code, client_id=new, redirect_uri=ISS_URI, resource=core.resource, verifier=VERIFIER)
    restarted = OAuthCore(store, ISSUER, now=lambda: 1000.0); RestrictedRegistration(restarted, [])
    for client, token in [(old, old_token), (new, new_token)]:
        assert restarted.authenticate(token["access_token"])["client_id"] == client
        rotated = restarted.refresh(token["refresh_token"], client, restarted.resource)
        assert restarted.authenticate(rotated["access_token"])["user_id"] == "reader"
