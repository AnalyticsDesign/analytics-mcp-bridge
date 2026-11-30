"""復元で過去の特権と接続情報を切り離す。"""
from pathlib import Path
import sys

import pytest

from identity_core import GOOGLE_ISSUER, IdentityCore
from oauth_core import OAuthError, token_hash
from oauth_support import MemoryDocs

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "infra" / "cloud-run"))
from recovery_reset import reset
from recovery_reset import AUTH_COLLECTIONS


ADMIN = {"iss": GOOGLE_ISSUER, "email": "admin@example.com", "sub": "verified-admin", "email_verified": True}
OTHER = {"iss": GOOGLE_ISSUER, "email": "other@gmail.com", "sub": "other", "email_verified": True}
ORIGIN = "https://bridge.example"
RECOVERY = "9df6c4ac-b731-4c1a-ae97-5fda280e5a4e"


def setup():
    docs = MemoryDocs()
    identity = IdentityCore(docs, ORIGIN)
    identity.bootstrap(ADMIN, expected_email=ADMIN["email"], expected_sub=ADMIN["sub"])
    admin = identity.login_verified(ADMIN)
    identity.invite(admin["session"], admin["csrf"], ORIGIN, OTHER["email"], "admin")
    other = identity.login_verified(OTHER)
    for bucket in AUTH_COLLECTIONS:
        docs.docs[(bucket, "old-credential")] = {"private": "old"}
    docs.docs[("definition_versions", "fixture")] = {"canonical_json": "test"}
    return docs, identity, admin, other


def test_offline_reset_keeps_definition_and_only_verified_admin():
    docs, identity, admin, other = setup()
    result = reset(docs, ADMIN, recovery_id=RECOVERY, database="example-restore-first")
    assert result["users"] == 2
    assert docs.docs[("organization", "control")]["active_admin_count"] == 1
    rows = [row for (bucket, _), row in docs.docs.items() if bucket == "users"]
    assert sorted((row["status"], row["token_version"]) for row in rows) == [("active", 2), ("suspended", 2)]
    assert all((bucket, "old-credential") not in docs.docs for bucket in AUTH_COLLECTIONS)
    assert docs.docs[("definition_versions", "fixture")] == {"canonical_json": "test"}
    assert docs.docs[("audit_outbox", RECOVERY + "-admin")]["event"]["action"] == "recovery_reset"
    for session in (admin["session"], other["session"]):
        with pytest.raises(OAuthError):
            identity.session(session)
    assert identity.login_verified(ADMIN)["status"] == "active"
    with pytest.raises(OAuthError):
        identity.login_verified(OTHER)


def test_reset_rejects_unverified_admin_and_same_id_retry_preserves_new_session():
    docs, identity, _, _ = setup()
    with pytest.raises(OAuthError):
        reset(docs, {**ADMIN, "sub": "wrong"}, recovery_id=RECOVERY, database="example-restore-first")
    assert docs.docs[("organization", "control")]["active_admin_count"] == 2

    reset(docs, ADMIN, recovery_id=RECOVERY, database="example-restore-first")
    session = identity.login_verified(ADMIN)["session"]
    assert reset(docs, ADMIN, recovery_id=RECOVERY, database="example-restore-first")["already_completed"] is True
    assert ("admin_sessions", token_hash(session)) in docs.docs


def test_second_recovery_can_start_from_previous_clone_but_never_reuse_same_target():
    from copy import deepcopy

    first, _, _, _ = setup()
    reset(first, ADMIN, recovery_id=RECOVERY, database="example-restore-first")
    next_recovery = "bd479ef4-c133-4d27-b435-9e2b46a6c512"
    with pytest.raises(ValueError):
        reset(first, ADMIN, recovery_id=next_recovery, database="example-restore-first")

    second = MemoryDocs()
    second.docs = deepcopy(first.docs)
    assert reset(second, ADMIN, recovery_id=next_recovery, database="example-restore-second")["users"] == 2
    assert second.docs[("organization", "recovery")]["operation_id"] == next_recovery
    assert second.docs[("audit_outbox", RECOVERY + "-admin")]["event"]["action"] == "recovery_reset"


def test_overlapping_retry_does_not_invalidate_post_recovery_session():
    base, identity, _, _ = setup()
    target = "example-restore-first"
    original_atomic = base.atomic
    activated = {}

    def interleave(callback):
        result = original_atomic(callback)
        marker = base.docs.get(("organization", "recovery"))
        if marker and marker["state"] == "in_progress" and not activated:
            activated["started"] = True
            reset(base, ADMIN, recovery_id=RECOVERY, database=target)
            activated["session"] = identity.login_verified(ADMIN)["session"]
            activated["versions"] = [row["token_version"] for (bucket, _), row in base.docs.items() if bucket == "users"]
        return result

    base.atomic = interleave
    assert reset(base, ADMIN, recovery_id=RECOVERY, database=target)["already_completed"] is True
    assert identity.session(activated["session"])["role"] == "admin"
    assert [row["token_version"] for (bucket, _), row in base.docs.items() if bucket == "users"] == activated["versions"]
