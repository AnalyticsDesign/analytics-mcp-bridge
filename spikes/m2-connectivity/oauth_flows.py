"""Google stateと外側OAuth consentを用途別に保存し、ブラウザへ結合する。"""
import hmac
import secrets
from uuid import uuid4

from oauth_core import OAuthError, token_hash

class BrowserFlows:
    def __init__(self, core, identity):
        if core.store is not identity.store: raise ValueError("A single shared store is required")
        self.core, self.identity, self.store = core, identity, core.store

    def begin_google(self, purpose, cookie, authorization=None):
        if purpose not in {"admin_login", "mcp_authorize"}: raise OAuthError("invalid_request")
        if purpose == "mcp_authorize": authorization = self.core.validate_authorization({**authorization,
            "response_type": "code", "code_challenge_method": "S256"})
        state = secrets.token_urlsafe(32)
        flow = {"purpose": purpose, "cookie_hash": token_hash(cookie), "nonce": secrets.token_urlsafe(32),
            "code_verifier": secrets.token_urlsafe(48), "expires_at": self.core.now() + 600,
            "used": False, "authorization": authorization}
        self.store.atomic(lambda tx: tx.put("oauth_states", token_hash(state), flow))
        return state, flow

    def consume_google(self, state, cookie):
        def consume(tx):
            record = tx.get("oauth_states", token_hash(state))
            if (not record or record.get("used") is not False or record["expires_at"] <= self.core.now()
                    or record.get("purpose") not in {"admin_login", "mcp_authorize"}
                    or not hmac.compare_digest(record["cookie_hash"], token_hash(cookie))): raise OAuthError("access_denied")
            tx.put("oauth_states", token_hash(state), {key: value for key, value in {**record, "used": True}.items()
                if key not in {"nonce", "code_verifier"}})
            return record
        return self.store.atomic(consume)

    def create_consent(self, session, cookie, authorization):
        def create(tx):
            user_id, user = self.identity._session(tx, session)
            data = self.core._authorization(tx, {**authorization, "response_type": "code", "code_challenge_method": "S256"})
            tx.put("oauth_consents", token_hash(cookie), {"purpose": "mcp_consent", "consent_id": str(uuid4()), "session_hash": token_hash(session),
                "user_id": user_id, "token_version": user["token_version"], "authorization": data,
                "expires_at": self.core.now() + 600, "used": False})
        self.store.atomic(create)

    def _consent(self, tx, session, cookie):
        user_id, user = self.identity._session(tx, session)
        flow = tx.get("oauth_consents", token_hash(cookie))
        if (not flow or flow.get("purpose") != "mcp_consent" or flow.get("used") is not False
                or flow["expires_at"] <= self.core.now() or flow["session_hash"] != token_hash(session)
                or flow["user_id"] != user_id or flow["token_version"] != user["token_version"]): raise OAuthError("access_denied")
        return flow

    def consent(self, session, cookie, resource_labels):
        def read(tx):
            flow = self._consent(tx, session, cookie)
            client = self.core._client(tx, flow["authorization"]["client_id"])
            return {
                "client_name": client["name"], "redirect_uri": flow["authorization"]["redirect_uri"],
                "consent_id": flow["consent_id"], "resource_labels": resource_labels(tx),
            }
        return self.store.atomic(read)

    def finish_consent(self, session, cookie, csrf, origin, decision, consent_id):
        if decision not in {"approve", "deny"}: raise OAuthError("invalid_request")
        def finish(tx):
            user_id, _ = self.identity._session(tx, session, csrf=csrf, origin=origin, mutation=True)
            flow = self._consent(tx, session, cookie)
            if not isinstance(consent_id, str) or not hmac.compare_digest(flow["consent_id"].encode(), consent_id.encode()):
                raise OAuthError("access_denied")
            authorization = flow["authorization"]
            # redirectの許可が途中で変わっていても、保存済みの古い値で外部へ戻さない。
            self.core._authorization(tx, {**authorization, "response_type": "code", "code_challenge_method": "S256"})
            code = self.core._issue_code_tx(tx, user_id, authorization) if decision == "approve" else None
            tx.put("oauth_consents", token_hash(cookie), {**flow, "used": True})
            return {"redirect_uri": authorization["redirect_uri"], "state": authorization["state"], "code": code}
        return self.store.atomic(finish)
