"""M2 OAuthの固定resource/redirect/PKCE方針。暗号検証はAuthlibへ委譲。"""
from types import SimpleNamespace
from urllib.parse import urlsplit

from authlib.oauth2.rfc6749 import OAuth2Request
from authlib.oauth2.rfc6749.requests import BasicOAuth2Payload
from authlib.oauth2.rfc7636 import CodeChallenge

class OAuthError(Exception):
    def __init__(self, code): self.code = code; super().__init__(code)

class CoreRequest(OAuth2Request):
    @property
    def form(self): return self.payload.data

class S256Challenge(CodeChallenge):
    SUPPORTED_CODE_CHALLENGE_METHOD = ["S256"]

def oauth_request(issuer, parameters):
    request = CoreRequest("POST", issuer + "/oauth/token")
    request.payload = BasicOAuth2Payload(parameters)
    request.auth_method = "none"
    return request

def validate_pkce_authorization(issuer, parameters):
    if parameters.get("code_challenge_method") != "S256" or not parameters.get("code_challenge"):
        raise OAuthError("invalid_request")
    try:
        S256Challenge().validate_code_challenge(SimpleNamespace(request=oauth_request(issuer, parameters)), None)
    except Exception:
        raise OAuthError("invalid_request") from None

def validate_pkce_verifier(issuer, verifier, challenge):
    request = oauth_request(issuer, {"code_verifier": verifier})
    request.authorization_code = SimpleNamespace(code_challenge=challenge, code_challenge_method="S256")
    try: S256Challenge().validate_code_verifier(SimpleNamespace(request=request), None)
    except Exception: raise OAuthError("invalid_grant") from None

def valid_redirect(uri):
    if (not isinstance(uri, str) or len(uri) > 2048 or "*" in uri
            or any(ord(character) <= 32 or ord(character) == 127 for character in uri)): return False
    try:
        parsed = urlsplit(uri)
        port = parsed.port
        return bool(parsed.hostname and not parsed.username and not parsed.password and not parsed.fragment
            and (parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1"})))
    except ValueError: return False

def redirect_matches(registered, requested):
    if not valid_redirect(requested): return False
    if registered == requested: return True
    a, b = urlsplit(registered), urlsplit(requested)
    # RFC8252の例外はloopbackのportだけ。query/path/host表記の正規化やwildcardはしない。
    def without_port(parsed):
        host = "[::1]" if parsed.hostname == "::1" else parsed.hostname
        return parsed._replace(netloc=host).geturl()
    return (a.scheme == b.scheme == "http" and a.hostname == b.hostname and a.hostname in {"127.0.0.1", "::1"}
        and without_port(a) == without_port(b))
