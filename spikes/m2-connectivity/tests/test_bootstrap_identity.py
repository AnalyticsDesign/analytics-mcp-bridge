import pytest
from bootstrap_identity import BootstrapIdentity
from identity_core import IdentityCore
from oauth_core import OAuthError
from oauth_support import MemoryDocs

ADMIN = {"iss": "https://accounts.google.com", "sub": "fixture-admin", "email": "admin@gmail.com", "email_verified": True}

def test_pin_requires_approved_verified_email_and_is_immutable():
    docs = MemoryDocs(); pin = BootstrapIdentity(docs)
    with pytest.raises(OAuthError): pin.pin({**ADMIN, "email": "other@gmail.com"}, "admin@gmail.com")
    with pytest.raises(OAuthError): pin.pin({**ADMIN, "email_verified": False}, "admin@gmail.com")
    pin.pin({**ADMIN, "access_token": "fixture-never-store"}, "admin@gmail.com")
    assert "fixture-never-store" not in repr(docs.docs)
    pin.pin(ADMIN, "admin@gmail.com")
    with pytest.raises(OAuthError): pin.pin({**ADMIN, "sub": "different-subject"}, "admin@gmail.com")
    assert pin.load()["sub"] == "fixture-admin"

def test_runtime_bootstrap_uses_pin_and_does_not_accept_self_reported_subject():
    docs = MemoryDocs(); pin = BootstrapIdentity(docs)
    with pytest.raises(OAuthError): pin.load()
    pin.pin(ADMIN, "admin@gmail.com")
    verified = pin.load()
    identity = IdentityCore(docs, "https://bridge.example")
    assert identity.bootstrap(verified, expected_email=verified["email"], expected_sub=verified["sub"]) is True
    assert identity.session(identity.login_verified(ADMIN)["session"])["role"] == "admin"
