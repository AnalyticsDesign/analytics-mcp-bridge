"""検証済みGoogle identityの一度限りの紐付けと管理session。"""
import hmac
import re
import secrets
import time
from uuid import uuid4

from oauth_core import OAuthError, token_hash

GOOGLE_ISSUER = "https://accounts.google.com"

def normalize_email(value):
    if not isinstance(value, str): raise OAuthError("invalid_identity")
    email = value.strip()
    if (len(email) > 254 or not email.isascii() or not re.fullmatch(r"[^\s@]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", email)):
        raise OAuthError("invalid_identity")
    # 大文字小文字のみを揃える。Gmailのdot/plus/aliasは統合しない。
    return email.lower()

def identity_claims(claims):
    if (claims.get("iss") not in {GOOGLE_ISSUER, "accounts.google.com"} or claims.get("email_verified") is not True
            or not isinstance(claims.get("sub"), str) or not 1 <= len(claims["sub"]) <= 255):
        raise OAuthError("invalid_identity")
    return normalize_email(claims.get("email")), token_hash(GOOGLE_ISSUER + "\0" + claims["sub"])

def active_admin(user):
    return user.get("role") == "admin" and user.get("status") == "active" and user.get("binding_status") == "bound"

class IdentityCore:
    def __init__(self, store, origin, *, now=time.time):
        self.store, self.origin, self.now = store, origin, now

    def bootstrap(self, verified_claims, *, expected_email, expected_sub):
        """ローカルOIDCで固定したemail/subを導入手順だけが渡す。HTTPへ公開しない。"""
        email, subject = identity_claims(verified_claims)
        if (email != normalize_email(expected_email) or not isinstance(expected_sub, str)
                or not hmac.compare_digest(verified_claims["sub"].encode(), expected_sub.encode())):
            raise OAuthError("invalid_identity")
        def create(tx):
            if tx.get("organization", "control") is not None: return False
            if tx.get("email_index", token_hash(email)) or tx.get("subject_index", subject): raise OAuthError("invalid_identity")
            user_id = str(uuid4())
            tx.put("users", user_id, {"invitation_email": email, "google_issuer": GOOGLE_ISSUER,
                "google_sub": verified_claims["sub"], "binding_status": "bound", "role": "admin", "status": "active",
                "token_version": 1, "revision": 1})
            tx.put("email_index", token_hash(email), {"user_id": user_id})
            tx.put("subject_index", subject, {"user_id": user_id})
            tx.put("organization", "control", {"active_admin_count": 1, "bootstrap_completed": True, "revision": 1})
            return True
        return self.store.atomic(create)

    def _session(self, tx, raw, *, csrf=None, origin=None, mutation=False, admin=False):
        session = tx.get("admin_sessions", token_hash(raw))
        if (not session or session.get("revoked") is not False or session["expires_at"] <= self.now()
                or session["last_used_at"] + 1800 <= self.now()): raise OAuthError("access_denied")
        user = tx.get("users", session["user_id"])
        if (not user or user.get("status") != "active" or user.get("binding_status") != "bound"
                or user["token_version"] != session["token_version"] or (admin and not active_admin(user))):
            raise OAuthError("access_denied")
        if mutation and (origin != self.origin or not isinstance(csrf, str)
                or not hmac.compare_digest(token_hash(csrf), session["csrf_hash"])):
            raise OAuthError("access_denied")
        tx.put("admin_sessions", token_hash(raw), {**session, "last_used_at": self.now()})
        return session["user_id"], user

    def session(self, raw):
        def read(tx):
            user_id, user = self._session(tx, raw)
            return {"user_id": user_id, "role": user["role"], "revision": user["revision"]}
        return self.store.atomic(read)

    def invite(self, raw, csrf, origin, email, role):
        return self.store.atomic(lambda tx: self._invite_tx(tx, raw, csrf, origin, email, role))

    def _invite_tx(self, tx, raw, csrf, origin, email, role):
        normalized = normalize_email(email)
        if role not in {"admin", "user"}: raise OAuthError("invalid_request")
        user_id = str(uuid4())
        self._session(tx, raw, csrf=csrf, origin=origin, mutation=True, admin=True)
        if tx.get("email_index", token_hash(normalized)): raise OAuthError("invitation_exists")
        tx.put("users", user_id, {"invitation_email": normalized, "google_issuer": None, "google_sub": None,
            "binding_status": "invited", "role": role, "status": "active", "token_version": 1, "revision": 1})
        tx.put("email_index", token_hash(normalized), {"user_id": user_id})
        return user_id

    def login_verified(self, verified_claims):
        """Google signature/aud/expiry/nonceを検証したadapterからのみ呼ぶ内部API。"""
        email, subject = identity_claims(verified_claims)
        def login(tx):
            index = tx.get("subject_index", subject)
            if index:
                user_id = index["user_id"]
                user = tx.get("users", user_id)
                if (not user or user.get("binding_status") != "bound" or user.get("google_issuer") != GOOGLE_ISSUER
                        or user.get("google_sub") != verified_claims["sub"]): raise OAuthError("access_denied")
            else:
                invitation = tx.get("email_index", token_hash(email))
                if not invitation: raise OAuthError("access_denied")
                user_id = invitation["user_id"]
                user = tx.get("users", user_id)
                if (not user or user.get("status") != "active" or user.get("binding_status") != "invited"
                        or user["invitation_email"] != email): raise OAuthError("access_denied")
                if email.endswith("@gmail.com") or (isinstance(verified_claims.get("hd"), str) and verified_claims["hd"]):
                    control = tx.get("organization", "control")
                    user = {**user, "binding_status": "bound", "google_issuer": GOOGLE_ISSUER,
                        "google_sub": verified_claims["sub"], "revision": user["revision"] + 1}
                    if active_admin(user):
                        tx.put("organization", "control", {**control, "active_admin_count": control["active_admin_count"] + 1,
                            "revision": control["revision"] + 1})
                    tx.put("users", user_id, user)
                    tx.put("subject_index", subject, {"user_id": user_id})
                else:
                    # 候補をuser/subごとに固定する。email変更で既存候補の対象userを上書きしない。
                    candidate_key = token_hash(user_id + "\0" + subject)
                    index = tx.get("binding_candidate_index", candidate_key)
                    existing = tx.get("binding_candidates", index["candidate_id"]) if index else None
                    if existing and existing.get("status") == "pending":
                        return {"status": "pending_binding", "candidate_id": index["candidate_id"]}
                    candidate_id = str(uuid4())
                    tx.put("binding_candidates", candidate_id, {"user_id": user_id, "google_issuer": GOOGLE_ISSUER,
                        "google_sub": verified_claims["sub"], "subject_key": subject, "status": "pending", "observed_at": self.now()})
                    tx.put("binding_candidate_index", candidate_key, {"candidate_id": candidate_id})
                    return {"status": "pending_binding", "candidate_id": candidate_id}
            if user.get("status") != "active": raise OAuthError("access_denied")
            session, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            tx.put("admin_sessions", token_hash(session), {"user_id": user_id, "token_version": user["token_version"],
                "csrf_hash": token_hash(csrf), "created_at": self.now(), "last_used_at": self.now(),
                "expires_at": self.now() + 28800, "revoked": False})
            return {"status": "active", "session": session, "csrf": csrf}
        return self.store.atomic(login)

    def approve_binding(self, raw, csrf, origin, candidate_id, expected_revision):
        return self.store.atomic(lambda tx: self._approve_binding_tx(tx, raw, csrf, origin, candidate_id, expected_revision))

    def _approve_binding_tx(self, tx, raw, csrf, origin, candidate_id, expected_revision):
        self._session(tx, raw, csrf=csrf, origin=origin, mutation=True, admin=True)
        candidate = tx.get("binding_candidates", candidate_id)
        if not candidate or candidate.get("status") != "pending": raise OAuthError("access_denied")
        user = tx.get("users", candidate["user_id"])
        if (not user or user["status"] != "active" or user["binding_status"] != "invited"
                or user["revision"] != expected_revision or tx.get("subject_index", candidate["subject_key"])):
            raise OAuthError("revision_conflict")
        control = tx.get("organization", "control")
        updated = {**user, "binding_status": "bound", "google_issuer": candidate["google_issuer"],
            "google_sub": candidate["google_sub"], "revision": user["revision"] + 1}
        tx.put("users", candidate["user_id"], updated)
        tx.put("subject_index", candidate["subject_key"], {"user_id": candidate["user_id"]})
        tx.put("binding_candidates", candidate_id, {**candidate, "status": "approved"})
        if active_admin(updated):
            tx.put("organization", "control", {**control, "active_admin_count": control["active_admin_count"] + 1,
                "revision": control["revision"] + 1})

    def reject_binding(self, raw, csrf, origin, candidate_id, expected_revision):
        return self.store.atomic(lambda tx: self._reject_binding_tx(tx, raw, csrf, origin, candidate_id, expected_revision))

    def _reject_binding_tx(self, tx, raw, csrf, origin, candidate_id, expected_revision):
        self._session(tx, raw, csrf=csrf, origin=origin, mutation=True, admin=True)
        candidate = tx.get("binding_candidates", candidate_id)
        if not candidate or candidate.get("status") != "pending": raise OAuthError("access_denied")
        user = tx.get("users", candidate["user_id"])
        if (not user or user["binding_status"] != "invited" or user["revision"] != expected_revision):
            raise OAuthError("revision_conflict")
        tx.put("binding_candidates", candidate_id, {**candidate, "status": "rejected"})
        tx.put("users", candidate["user_id"], {**user, "revision": user["revision"] + 1})

    def update_user(self, raw, csrf, origin, user_id, expected_revision, *, status=None, role=None):
        return self.store.atomic(lambda tx: self._update_user_tx(tx, raw, csrf, origin, user_id, expected_revision, status=status, role=role))

    def _update_user_tx(self, tx, raw, csrf, origin, user_id, expected_revision, *, status=None, role=None):
        if ((status is None and role is None) or (status is not None and status not in {"active", "suspended"})
                or (role is not None and role not in {"admin", "user"}) or type(expected_revision) is not int):
            raise OAuthError("invalid_request")
        self._session(tx, raw, csrf=csrf, origin=origin, mutation=True, admin=True)
        user = tx.get("users", user_id)
        if not user or user["revision"] != expected_revision: raise OAuthError("revision_conflict")
        control = tx.get("organization", "control")
        changed = {**user, "status": status or user["status"], "role": role or user["role"],
            "token_version": user["token_version"] + 1, "revision": user["revision"] + 1}
        count = control["active_admin_count"] + int(active_admin(changed)) - int(active_admin(user))
        if count < 1: raise OAuthError("last_admin")
        tx.put("users", user_id, changed)
        tx.put("organization", "control", {**control, "active_admin_count": count, "revision": control["revision"] + 1})
        return changed["revision"]

    def logout(self, raw, csrf, origin):
        def revoke(tx):
            self._session(tx, raw, csrf=csrf, origin=origin, mutation=True)
            session = tx.get("admin_sessions", token_hash(raw))
            tx.put("admin_sessions", token_hash(raw), {**session, "revoked": True})
        self.store.atomic(revoke)
