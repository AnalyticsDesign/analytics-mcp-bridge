"""信頼したローカルOIDCで再確認した初期管理者だけをDBへ固定する。"""
import hmac
import time

from identity_core import GOOGLE_ISSUER, identity_claims, normalize_email
from oauth_core import OAuthError

class BootstrapIdentity:
    def __init__(self, store): self.store = store

    def pin(self, verified_claims, expected_email):
        email, _ = identity_claims(verified_claims)
        if email != normalize_email(expected_email): raise OAuthError("invalid_identity")
        record = {"iss": GOOGLE_ISSUER, "sub": verified_claims["sub"], "email": email,
            "email_verified": True, "source": "verified-local-google-oidc", "verified_at": time.time()}
        def save(tx):
            existing = tx.get("bootstrap_identity", "verified_admin")
            if existing:
                identity_claims(existing)
                if (existing.get("source") != record["source"] or existing["email"] != email
                        or not hmac.compare_digest(existing["sub"].encode(), record["sub"].encode())):
                    raise OAuthError("invalid_identity")
                return
            tx.put("bootstrap_identity", "verified_admin", record)
        self.store.atomic(save)

    def load(self):
        record = self.store.atomic(lambda tx: tx.get("bootstrap_identity", "verified_admin"))
        if not record or record.get("source") != "verified-local-google-oidc": raise OAuthError("invalid_identity")
        identity_claims(record)
        return {key: record[key] for key in ("iss", "sub", "email", "email_verified")}
