"""本人紐付けとブラウザsessionの失効・管理者保全を検証する。"""
from concurrent.futures import ThreadPoolExecutor
import json
import pytest

from identity_core import IdentityCore
from oauth_core import OAuthError
from oauth_support import MemoryDocs

ORIGIN = "https://bridge.example"
ADMIN = {"iss": "https://accounts.google.com", "sub": "verified-admin-subject", "email": "admin@gmail.com", "email_verified": True}

def verified(email, sub="reader-subject", **claims):
    return {"iss": "https://accounts.google.com", "email": email, "sub": sub, "email_verified": True, **claims}

@pytest.fixture
def setup_identity():
    store = MemoryDocs(); clock = [1000.0]
    identity = IdentityCore(store, ORIGIN, now=lambda: clock[0])
    assert identity.bootstrap(ADMIN, expected_email="admin@gmail.com", expected_sub="verified-admin-subject") is True
    admin = identity.login_verified(ADMIN)
    return identity, store, clock, admin

def invite(identity, admin, email, role="user"):
    return identity.invite(admin["session"], admin["csrf"], ORIGIN, email, role)

def update(identity, admin, user_id, revision, **changes):
    return identity.update_user(admin["session"], admin["csrf"], ORIGIN, user_id, revision, **changes)

def test_bootstrap_requires_pinned_verified_identity_and_never_regrants(setup_identity):
    identity, store, clock, admin = setup_identity
    assert identity.bootstrap(ADMIN, expected_email="admin@gmail.com", expected_sub=ADMIN["sub"]) is False
    for claims in [verified("other@gmail.com", ADMIN["sub"]), {**ADMIN, "sub": "self-asserted"}, {**ADMIN, "email_verified": False}]:
        fresh = IdentityCore(MemoryDocs(), ORIGIN)
        with pytest.raises(OAuthError): fresh.bootstrap(claims, expected_email="admin@gmail.com", expected_sub=ADMIN["sub"])

def test_gmail_invitation_binds_once_and_later_login_uses_sub(setup_identity):
    identity, store, clock, admin = setup_identity
    user_id = invite(identity, admin, " Reader@GMAIL.COM ")
    logged = identity.login_verified(verified("reader@gmail.com"))
    assert identity.session(logged["session"])["user_id"] == user_id
    changed = identity.login_verified(verified("new-address@gmail.com"))
    assert identity.session(changed["session"])["user_id"] == user_id
    with pytest.raises(OAuthError): identity.login_verified(verified("reader@gmail.com", "different-subject"))
    persisted = json.dumps(list(store.docs.items()))
    assert logged["session"] not in persisted and logged["csrf"] not in persisted

@pytest.mark.parametrize("email", ["reader.name@gmail.com", "reader+alias@gmail.com"])
def test_gmail_aliases_are_not_silently_merged(setup_identity, email):
    identity, store, clock, admin = setup_identity
    invite(identity, admin, "reader@gmail.com")
    with pytest.raises(OAuthError): identity.login_verified(verified(email))

def test_workspace_hd_auto_binding_and_external_mail_requires_admin_approval(setup_identity):
    identity, store, clock, admin = setup_identity
    workspace = invite(identity, admin, "reader@company.example")
    assert identity.session(identity.login_verified(verified("reader@company.example", hd="company.example"))["session"])["user_id"] == workspace
    external = invite(identity, admin, "outside@example.net")
    candidate = identity.login_verified(verified("outside@example.net", "outside-subject"))
    assert candidate["status"] == "pending_binding" and "session" not in candidate
    identity.approve_binding(admin["session"], admin["csrf"], ORIGIN, candidate["candidate_id"], 1)
    logged = identity.login_verified(verified("outside@example.net", "outside-subject"))
    assert identity.session(logged["session"])["user_id"] == external
    with pytest.raises(OAuthError): identity.approve_binding(admin["session"], admin["csrf"], ORIGIN, candidate["candidate_id"], 1)

def test_unregistered_unverified_and_wrong_issuer_identity_gets_no_session(setup_identity):
    identity, store, clock, admin = setup_identity
    invite(identity, admin, "reader@gmail.com")
    for claims in [verified("other@gmail.com"), verified("reader@gmail.com", email_verified=False), verified("reader@gmail.com", iss="https://evil.example")]:
        with pytest.raises(OAuthError): identity.login_verified(claims)

@pytest.mark.parametrize("elapsed", [1800, 28800])
def test_session_idle_and_absolute_expiry_do_not_wait_for_ttl(setup_identity, elapsed):
    identity, store, clock, admin = setup_identity
    if elapsed == 28800:
        for step in range(1, 17):
            clock[0] = 1000 + 1700 * step
            identity.session(admin["session"])
    clock[0] = 1000 + elapsed
    with pytest.raises(OAuthError): identity.session(admin["session"])

@pytest.mark.parametrize("failure", ["missing_csrf", "wrong_csrf", "missing_origin", "wrong_origin", "bearer_as_cookie"])
def test_mutations_require_session_csrf_and_exact_origin(setup_identity, failure):
    identity, store, clock, admin = setup_identity
    session, csrf, origin = admin["session"], admin["csrf"], ORIGIN
    if failure == "missing_csrf": csrf = None
    elif failure == "wrong_csrf": csrf = "wrong"
    elif failure == "missing_origin": origin = None
    elif failure == "wrong_origin": origin = "https://evil.example"
    else: session = "fixture-mcp-bearer"
    with pytest.raises(OAuthError): identity.invite(session, csrf, origin, "reader@gmail.com", "user")

def test_general_user_cannot_invite_update_or_approve_binding(setup_identity):
    identity, store, clock, admin = setup_identity
    user_id = invite(identity, admin, "reader@gmail.com")
    reader = identity.login_verified(verified("reader@gmail.com"))
    with pytest.raises(OAuthError): invite(identity, reader, "another@gmail.com")
    with pytest.raises(OAuthError): update(identity, reader, user_id, 2, role="admin")
    with pytest.raises(OAuthError): identity.approve_binding(reader["session"], reader["csrf"], ORIGIN, "candidate", 1)

def test_stopping_user_invalidates_browser_session_and_reactivation_does_not_restore_it(setup_identity):
    identity, store, clock, admin = setup_identity
    user_id = invite(identity, admin, "reader@gmail.com"); logged = identity.login_verified(verified("reader@gmail.com"))
    assert update(identity, admin, user_id, 2, status="suspended") == 3
    with pytest.raises(OAuthError): identity.session(logged["session"])
    with pytest.raises(OAuthError): identity.login_verified(verified("reader@gmail.com"))
    assert update(identity, admin, user_id, 3, status="active") == 4
    with pytest.raises(OAuthError): identity.session(logged["session"])
    assert identity.session(identity.login_verified(verified("reader@gmail.com"))["session"])["user_id"] == user_id

def test_last_admin_cannot_be_suspended_or_demoted(setup_identity):
    identity, store, clock, admin = setup_identity
    user_id = identity.session(admin["session"])["user_id"]
    for changes in [{"status": "suspended"}, {"role": "user"}]:
        with pytest.raises(OAuthError, match="last_admin"): update(identity, admin, user_id, 1, **changes)

def test_parallel_admin_demotion_preserves_exactly_one_active_admin(setup_identity):
    identity, store, clock, admin = setup_identity
    second_id = invite(identity, admin, "second@gmail.com", "admin")
    second = identity.login_verified(verified("second@gmail.com", "second-subject"))
    first_id = identity.session(admin["session"])["user_id"]
    def demote(arguments):
        session, user_id, revision = arguments
        try: return update(identity, session, user_id, revision, role="user")
        except OAuthError: return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(demote, [(admin, first_id, 1), (second, second_id, 2)]))
    assert sum(result is not None for result in results) == 1
    count = store.atomic(lambda tx: tx.get("organization", "control"))["active_admin_count"]
    assert count == 1

def test_wrong_revision_cannot_overwrite_user_or_change_admin_count(setup_identity):
    identity, store, clock, admin = setup_identity
    user_id = invite(identity, admin, "reader@gmail.com")
    with pytest.raises(OAuthError, match="revision_conflict"): update(identity, admin, user_id, 99, role="admin")
    assert store.atomic(lambda tx: tx.get("organization", "control"))["active_admin_count"] == 1

def test_admin_demotion_invalidates_old_session_before_next_management_change(setup_identity):
    identity, store, clock, admin = setup_identity
    second_id = invite(identity, admin, "second@gmail.com", "admin")
    second = identity.login_verified(verified("second@gmail.com", "second-subject"))
    update(identity, admin, second_id, 2, role="user")
    with pytest.raises(OAuthError): invite(identity, second, "another@gmail.com")

def test_logout_requires_csrf_and_revokes_only_browser_session(setup_identity):
    identity, store, clock, admin = setup_identity
    with pytest.raises(OAuthError): identity.logout(admin["session"], "wrong", ORIGIN)
    assert identity.session(admin["session"])["user_id"]
    identity.logout(admin["session"], admin["csrf"], ORIGIN)
    with pytest.raises(OAuthError): identity.session(admin["session"])


def test_external_candidate_cannot_move_to_another_invitation_before_approval(setup_identity):
    identity, store, clock, admin = setup_identity
    first_id = invite(identity, admin, "first@example.net", "user")
    second_id = invite(identity, admin, "second@example.net", "admin")
    first = identity.login_verified(verified("first@example.net", "same-subject"))
    second = identity.login_verified(verified("second@example.net", "same-subject"))
    assert first["candidate_id"] != second["candidate_id"]
    identity.approve_binding(admin["session"], admin["csrf"], ORIGIN, first["candidate_id"], 1)
    assert store.atomic(lambda tx: tx.get("users", first_id))["binding_status"] == "bound"
    assert store.atomic(lambda tx: tx.get("users", second_id))["binding_status"] == "invited"
    assert store.atomic(lambda tx: tx.get("organization", "control"))["active_admin_count"] == 1
    with pytest.raises(OAuthError): identity.approve_binding(admin["session"], admin["csrf"], ORIGIN, second["candidate_id"], 1)


def test_repeated_pending_login_preserves_candidate_and_rejection_allows_new_attempt(setup_identity):
    identity, store, clock, admin = setup_identity
    user_id = invite(identity, admin, "outside@example.net")
    google = verified("outside@example.net", "outside-subject")
    first = identity.login_verified(google)
    again = identity.login_verified(google)
    assert again["candidate_id"] == first["candidate_id"]
    identity.reject_binding(admin["session"], admin["csrf"], ORIGIN, first["candidate_id"], 1)
    with pytest.raises(OAuthError): identity.approve_binding(admin["session"], admin["csrf"], ORIGIN, first["candidate_id"], 1)
    retried = identity.login_verified(google)
    assert retried["candidate_id"] != first["candidate_id"]
    identity.approve_binding(admin["session"], admin["csrf"], ORIGIN, retried["candidate_id"], 2)
    assert identity.session(identity.login_verified(google)["session"])["user_id"] == user_id
