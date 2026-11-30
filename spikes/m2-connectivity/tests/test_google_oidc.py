from urllib.parse import parse_qs, urlsplit
import pytest
from google_oidc import GoogleOIDC

@pytest.mark.parametrize("origin", ["http://bridge.example", "https://bridge.example/path", "https://user@bridge.example", "https://bridge.example?target=evil", "https://bridge.example#fragment"])
def test_public_oidc_requires_fixed_https_origin(origin):
    with pytest.raises(ValueError): GoogleOIDC("fixture-client", "fixture-secret", origin)

async def test_google_redirect_is_server_configured_and_scopes_are_identity_only():
    identity = GoogleOIDC("fixture-client", "fixture-secret", "https://bridge.example")
    url = await identity.authorization_url("fixture-state", {"nonce": "fixture-nonce", "code_verifier": "v" * 64})
    query = parse_qs(urlsplit(url).query)
    assert query["redirect_uri"] == ["https://bridge.example/auth/google/callback"]
    assert query["scope"] == ["openid email"] and query["code_challenge_method"] == ["S256"]
    assert query["state"] == ["fixture-state"] and "client_secret" not in query
