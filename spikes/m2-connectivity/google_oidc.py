"""Googleの本人確認専用client。GA4用資格情報やMCP OAuth tokenを発行しない。"""
import asyncio
import hmac
from urllib.parse import urlsplit

from authlib.integrations.httpx_client import AsyncOAuth2Client
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import id_token
import requests

class GoogleIdentityError(Exception): pass

class GoogleCodeExchange:
    def __init__(self, client_id, client_secret, callback_uri, *, transport=None, certificates_request=None):
        self.client_id, self.client_secret, self.callback_uri = client_id, client_secret, callback_uri
        self.transport = transport
        session = requests.Session(); session.trust_env = False
        bounded = GoogleRequest(session=session)
        self.certificates_request = certificates_request or (lambda url, **kw: bounded(url, timeout=10, **kw))

    def _client(self):
        return AsyncOAuth2Client(self.client_id, self.client_secret, redirect_uri=self.callback_uri,
            scope="openid email", code_challenge_method="S256", token_endpoint_auth_method="client_secret_post",
            transport=self.transport, trust_env=False, follow_redirects=False, timeout=15)

    async def authorization_url(self, state, flow):
        async with self._client() as client:
            url, _ = client.create_authorization_url("https://accounts.google.com/o/oauth2/v2/auth",
                state=state, nonce=flow["nonce"], code_verifier=flow["code_verifier"], prompt="select_account")
            return url

    async def verify_code(self, code, flow):
        try:
            async with self._client() as client:
                token = await client.fetch_token("https://oauth2.googleapis.com/token", code=code,
                    code_verifier=flow["code_verifier"])
            claims = await asyncio.to_thread(id_token.verify_oauth2_token, token["id_token"],
                self.certificates_request, self.client_id)
            nonce = claims.get("nonce")
            if (not isinstance(nonce, str) or not hmac.compare_digest(nonce.encode(), flow["nonce"].encode())
                    or claims.get("email_verified") is not True or not isinstance(claims.get("sub"), str)
                    or not claims["sub"] or not isinstance(claims.get("email"), str) or not claims["email"]):
                raise GoogleIdentityError("Identity verification failed")
            audience = claims.get("aud")
            if (("azp" in claims and claims["azp"] != self.client_id)
                    or (isinstance(audience, list) and len(audience) > 1 and claims.get("azp") != self.client_id)):
                raise GoogleIdentityError("Identity verification failed")
            return claims
        except Exception:
            # Google/HTTP/JWTの自由文にtoken等が含まれても、呼出し元へ出さない。
            raise GoogleIdentityError("Identity verification failed") from None

class GoogleOIDC(GoogleCodeExchange):
    def __init__(self, client_id, client_secret, origin, **options):
        parsed = urlsplit(origin)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment): raise ValueError("A fixed HTTPS origin is required")
        super().__init__(client_id, client_secret, origin + "/auth/google/callback", **options)
