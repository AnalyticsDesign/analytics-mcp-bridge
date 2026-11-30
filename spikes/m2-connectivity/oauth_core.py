"""M2用OAuth grantの共有状態。HTTP/OIDC本人確認とは分けて検証する。"""
from hashlib import sha256
import hmac
import secrets
import time
from urllib.parse import urlsplit
from uuid import uuid4

from authlib.oauth2.rfc6749.authenticate_client import ClientAuthentication
from authlib.oauth2.rfc6749.errors import OAuth2Error

from oauth_policy import oauth_request, OAuthError, redirect_matches, valid_redirect, validate_pkce_authorization, validate_pkce_verifier

from registration_profiles import matches_profile_redirect, resolve_profile_client

SCOPE = "bridge:read"

def token_hash(raw):
    if not isinstance(raw, str) or not raw or len(raw) > 4096: raise OAuthError("invalid_grant")
    return sha256(raw.encode()).hexdigest()

class OAuthCore:
    def __init__(self, store, issuer, *, now=time.time):
        parsed = urlsplit(issuer)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment): raise ValueError("A fixed HTTPS origin is required")
        self.store, self.issuer, self.resource, self.now = store, issuer, issuer + "/mcp", now

    def register_client(self, client_id, name, redirects, auth_method, secret=None):
        """導入設定用。HTTPで任意clientを作るための公開APIではない。"""
        if (not isinstance(client_id, str) or not client_id or len(client_id) > 256
                or not isinstance(name, str) or not name or len(name) > 100
                or not isinstance(redirects, list) or not 1 <= len(redirects) <= 8
                or not all(valid_redirect(uri) for uri in redirects)
                or auth_method not in {"none", "client_secret_basic"}
                or (auth_method == "client_secret_basic" and (not isinstance(secret, str) or len(secret) < 43))
                or (auth_method == "none" and secret is not None)):
            raise OAuthError("invalid_client_metadata")
        record = {"client_id": client_id, "name": name, "redirect_uris": redirects, "auth_method": auth_method,
            "secret_hash": token_hash(secret) if secret is not None else None, "enabled": True}
        def register(tx):
            key = token_hash(client_id)
            if tx.get("oauth_clients", key) is not None: raise OAuthError("invalid_client_metadata")
            tx.put("oauth_clients", key, record)
        self.store.atomic(register)

    def _client(self, tx, client_id):
        client = tx.get("oauth_clients", token_hash(client_id))
        if client is None: return resolve_profile_client(tx, client_id)
        if not client or client.get("enabled") is not True: raise OAuthError("invalid_client")
        return client

    def authenticate_client(self, parameters, authorization):
        if "client_secret" in parameters: raise OAuthError("invalid_client")
        core = self
        class ClientView:
            def __init__(self, data): self.data = data
            def check_endpoint_auth_method(self, method, endpoint): return self.data["auth_method"] == method
            def check_client_secret(self, raw):
                expected = self.data.get("secret_hash")
                return isinstance(expected, str) and hmac.compare_digest(expected, token_hash(raw))
        def query(client_id):
            try: return ClientView(core.store.atomic(lambda tx: core._client(tx, client_id)))
            except OAuthError: return None
        request = oauth_request(self.issuer, parameters)
        request.headers = {"Authorization": authorization} if authorization else {}
        try:
            # Authorizationがある時にnoneへfallbackしない。認証方式は導入時の登録値に固定。
            client = ClientAuthentication(query)(request, ["client_secret_basic"] if authorization else ["none"])
            if parameters.get("client_id", client.data["client_id"]) != client.data["client_id"]:
                raise OAuthError("invalid_client")
            return client.data
        except (OAuth2Error, UnicodeError, OAuthError):
            raise OAuthError("invalid_client") from None

    def _authorization(self, tx, params):
        if (not isinstance(params, dict) or any(not isinstance(value, str) or len(value) > 2048 for value in params.values())
                or params.get("response_type") != "code" or params.get("resource") != self.resource
                or params.get("scope") != SCOPE or not params.get("state")):
            raise OAuthError("invalid_request")
        validate_pkce_authorization(self.issuer, params)
        client = self._client(tx, params.get("client_id"))
        if "profile_fingerprint" in client:
            accepted = matches_profile_redirect(client, params.get("redirect_uri"))
        else:
            accepted = any(redirect_matches(uri, params.get("redirect_uri")) for uri in client["redirect_uris"])
        if not accepted: raise OAuthError("invalid_request")
        return {key: params[key] for key in ("client_id", "redirect_uri", "resource", "scope", "state", "code_challenge")}

    def validate_authorization(self, params):
        return self.store.atomic(lambda tx: self._authorization(tx, params))

    def _user(self, tx, user_id, version=None):
        user = tx.get("users", user_id)
        if (not user or user.get("status") != "active" or user.get("binding_status") != "bound"
                or type(user.get("token_version")) is not int
                or (version is not None and user["token_version"] != version)):
            raise OAuthError("access_denied")
        return user

    def _issue_code_tx(self, tx, user_id, authorization):
        data = self._authorization(tx, {**authorization, "response_type": "code", "code_challenge_method": "S256"})
        user = self._user(tx, user_id)
        raw = secrets.token_urlsafe(32)
        tx.put("oauth_codes", token_hash(raw), {**data, "user_id": user_id,
            "token_version": user["token_version"], "expires_at": self.now() + 60, "used": False})
        return raw

    def issue_code(self, user_id, authorization):
        """検証済みsession＋同意を確認した内部境界。HTTPは同意consumeと同一txを使う。"""
        return self.store.atomic(lambda tx: self._issue_code_tx(tx, user_id, authorization))

    def _mint(self, tx, grant_id, grant):
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        common = {"grant_id": grant_id, "user_id": grant["user_id"], "client_id": grant["client_id"],
            "resource": self.resource, "scope": SCOPE, "token_version": grant["token_version"], "used": False}
        tx.put("oauth_tokens", token_hash(access), {**common, "kind": "access", "expires_at": min(self.now() + 900, grant["expires_at"])})
        tx.put("oauth_tokens", token_hash(refresh), {**common, "kind": "refresh", "expires_at": grant["expires_at"]})
        return {"access_token": access, "token_type": "Bearer", "expires_in": min(900, max(0, int(grant["expires_at"] - self.now()))),
            "refresh_token": refresh, "scope": SCOPE}

    def exchange_code(self, raw, *, client_id, redirect_uri, resource, verifier):
        def exchange(tx):
            self._client(tx, client_id)
            code = tx.get("oauth_codes", token_hash(raw))
            if (not code or code.get("used") is not False or code["expires_at"] <= self.now()
                    or code["client_id"] != client_id or code["redirect_uri"] != redirect_uri
                    or resource != self.resource or code["resource"] != resource): raise OAuthError("invalid_grant")
            validate_pkce_verifier(self.issuer, verifier, code["code_challenge"])
            self._user(tx, code["user_id"], code["token_version"])
            grant_id = str(uuid4())
            grant = {"user_id": code["user_id"], "client_id": client_id, "resource": resource, "scope": SCOPE,
                "token_version": code["token_version"], "expires_at": self.now() + 30 * 86400, "revoked": False}
            tx.put("oauth_codes", token_hash(raw), {**code, "used": True})
            tx.put("oauth_grants", grant_id, grant)
            return self._mint(tx, grant_id, grant)
        return self.store.atomic(exchange)

    def _token(self, tx, raw, kind, client_id=None, resource=None):
        token = tx.get("oauth_tokens", token_hash(raw))
        if (not token or token.get("kind") != kind or token["expires_at"] <= self.now()
                or (client_id is not None and token["client_id"] != client_id)
                or token["resource"] != self.resource or (resource is not None and resource != self.resource)):
            raise OAuthError("invalid_grant")
        self._client(tx, token["client_id"])
        grant = tx.get("oauth_grants", token["grant_id"])
        if (not grant or grant.get("revoked") is not False or grant["expires_at"] <= self.now()
                or any(token[key] != grant[key] for key in ("user_id", "client_id", "resource", "scope", "token_version"))):
            raise OAuthError("invalid_grant")
        self._user(tx, token["user_id"], token["token_version"])
        return token, grant

    def authenticate(self, raw):
        token, _ = self.store.atomic(lambda tx: self._token(tx, raw, "access"))
        return {key: token[key] for key in ("user_id", "client_id", "scope", "token_version")}

    def refresh(self, raw, client_id, resource):
        if resource != self.resource: raise OAuthError("invalid_grant")
        def rotate(tx):
            token, grant = self._token(tx, raw, "refresh", client_id, resource)
            if token.get("used") is not False:
                tx.put("oauth_grants", token["grant_id"], {**grant, "revoked": True})
                # 失効commitを例外でrollbackしない。外側で定型エラーへ変換する。
                return OAuthError("invalid_grant")
            tx.put("oauth_tokens", token_hash(raw), {**token, "used": True})
            return self._mint(tx, token["grant_id"], grant)
        result = self.store.atomic(rotate)
        if isinstance(result, OAuthError): raise result
        return result

    def revoke(self, raw, client_id):
        def revoke_family(tx):
            token = tx.get("oauth_tokens", token_hash(raw))
            if not token or token.get("client_id") != client_id: return
            grant = tx.get("oauth_grants", token["grant_id"])
            if grant: tx.put("oauth_grants", token["grant_id"], {**grant, "revoked": True})
        self.store.atomic(revoke_family)
