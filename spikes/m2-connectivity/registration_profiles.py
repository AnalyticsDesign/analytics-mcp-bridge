"""明示導入profileのstateless DCR。URIのport以外をderived client IDへ束縛する。"""
from copy import deepcopy
from hashlib import sha256
import hmac
import re

import rfc8785

from oauth_policy import OAuthError

# policy変更は必ず別fingerprintになる。enabledだけを共有DB上で変更できる。
_CODEX_POLICY = {
    "profile": "codex_cli_loopback_v1",
    "client_name": "Codex",
    "application_type": "native",
    "token_endpoint_auth_method": "none",
    "scope": "bridge:read",
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "redirect_policy": {
        "scheme": "http", "host": "127.0.0.1", "port_min": 1, "port_max": 65535,
        "canonical_port": True, "path_pattern": "/callback/[A-Za-z0-9_-]{12}",
        "userinfo": False, "query": False, "fragment": False, "percent_encoding": False,
    },
}
_POLICY_BYTES = rfc8785.dumps(_CODEX_POLICY)
CODEX_PROFILE_FINGERPRINT = sha256(_POLICY_BYTES).hexdigest()
_PROFILE_NAME = "codex_cli_loopback_v1"
_REDIRECT = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/callback/([A-Za-z0-9_-]{12})")
# 既存v1のpolicy/bytes/fingerprintは変更しない。issuer-boundの共有callbackは
# 別policyとして明示導入し、既存grantと停止状態を独立して維持する。
_ISS_PROFILE_NAME = "codex_cli_loopback_iss_v1"
_ISS_CODEX_POLICY = deepcopy(_CODEX_POLICY)
_ISS_CODEX_POLICY["profile"] = _ISS_PROFILE_NAME
_ISS_CODEX_POLICY["redirect_policy"]["path_pattern"] = "/callback"
_ISS_POLICY_BYTES = rfc8785.dumps(_ISS_CODEX_POLICY)
CODEX_ISS_PROFILE_FINGERPRINT = sha256(_ISS_POLICY_BYTES).hexdigest()
_ISS_REDIRECT = re.compile(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/callback")
# policy, canonical bytes, fingerprint, raw redirect regexを同じentryで選ぶ。
_PROFILE_SPECS = {
    _PROFILE_NAME: (_CODEX_POLICY, _POLICY_BYTES, CODEX_PROFILE_FINGERPRINT, _REDIRECT),
    _ISS_PROFILE_NAME: (_ISS_CODEX_POLICY, _ISS_POLICY_BYTES, CODEX_ISS_PROFILE_FINGERPRINT, _ISS_REDIRECT),
}
_FINGERPRINT_SPECS = {spec[2]: spec for spec in _PROFILE_SPECS.values()}
_CLIENT_ID = re.compile(r"dcrp-([a-f0-9]{64})\.([a-f0-9]{64})")
_METADATA_KEYS = ("client_name", "application_type", "token_endpoint_auth_method", "scope", "grant_types", "response_types")


def validate_profiles(profiles):
    """起動時の設定検証のみ。core=NoneでもDBへ接続しない。"""
    if (not isinstance(profiles, (list, tuple))
            or any(not isinstance(name, str) or name not in _PROFILE_SPECS for name in profiles)):
        raise ValueError("Only explicit supported registration profile names are accepted")
    return tuple(profiles)


def parse_profile_redirect(uri, profile=_PROFILE_NAME):
    """正規化しない。raw URIを完全照合してportだけ除いたidentityを返す。"""
    if not isinstance(uri, str) or not isinstance(profile, str): return None
    spec = _PROFILE_SPECS.get(profile)
    if spec is None: return None
    matched = spec[3].fullmatch(uri)
    if not matched or int(matched[1]) > 65535: return None
    return "http://127.0.0.1" + uri[matched.end(1):]


def _profile_record_valid(record, policy_bytes=_POLICY_BYTES):
    if (not isinstance(record, dict) or set(record) != {"policy", "enabled"}
            or record.get("enabled") is not True): return False
    try:
        # dictの==だけではtrue/1などを同一とするためcanonical bytesを比べる。
        return rfc8785.dumps(record["policy"]) == policy_bytes
    except (TypeError, ValueError):
        return False


def register_profile(core, profile, metadata):
    """metadataが固定profileに合致した場合だけ1個の共有policyを導入する。"""
    if not isinstance(profile, str) or not isinstance(metadata, dict): return None
    spec = _PROFILE_SPECS.get(profile)
    if spec is None: return None
    policy, policy_bytes, fingerprint, _ = spec
    requested = metadata.get("redirect_uris")
    if not isinstance(requested, list) or len(requested) != 1: return None
    identity = parse_profile_redirect(requested[0], profile)
    if identity is None: return None
    accepted = {key: deepcopy(policy[key]) for key in _METADATA_KEYS}
    accepted["redirect_uris"] = [requested[0]]
    if metadata != accepted: return None
    client_id = "dcrp-" + fingerprint + "." + sha256(identity.encode()).hexdigest()
    def provision(tx):
        existing = tx.get("oauth_client_profiles", fingerprint)
        if existing is None:
            tx.put("oauth_client_profiles", fingerprint,
                {"policy": deepcopy(policy), "enabled": True})
        elif not _profile_record_valid(existing, policy_bytes):
            # 登録要求で停止を覆さない。壊れたpolicyも上書きしない。
            raise OAuthError("invalid_client_metadata")
    core.store.atomic(provision)
    return {**accepted, "client_id": client_id}


def resolve_profile_client(tx, client_id):
    """既知のpolicyだけを解釈する。登録設定を消しても既存grantは維持する。"""
    matched = _CLIENT_ID.fullmatch(client_id) if isinstance(client_id, str) else None
    if not matched or matched[1] not in _FINGERPRINT_SPECS: raise OAuthError("invalid_client")
    policy, policy_bytes, _, _ = _FINGERPRINT_SPECS[matched[1]]
    if not _profile_record_valid(tx.get("oauth_client_profiles", matched[1]), policy_bytes):
        raise OAuthError("invalid_client")
    return {"client_id": client_id, "name": policy["client_name"], "auth_method": "none", "secret_hash": None,
        "enabled": True, "profile_fingerprint": matched[1], "redirect_identity_hash": matched[2]}


def matches_profile_redirect(client, uri):
    fingerprint = client.get("profile_fingerprint")
    if not isinstance(fingerprint, str): return False
    spec = _FINGERPRINT_SPECS.get(fingerprint)
    if spec is None: return False
    identity = parse_profile_redirect(uri, spec[0]["profile"])
    expected = client.get("redirect_identity_hash")
    return (identity is not None and isinstance(expected, str)
        and hmac.compare_digest(sha256(identity.encode()).hexdigest(), expected))
