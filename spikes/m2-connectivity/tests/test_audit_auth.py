"""Scheduler Google署名JWTをlocal RSA fixtureで検証し、cookie/MCPを拒否。"""
import json
import time
from types import SimpleNamespace

from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization
from google.auth import crypt,jwt
import httpx2
import pytest
from starlette.applications import Starlette

from audit_auth import SchedulerVerifier, SchedulerAuthError, audit_routes

AUD="https://bridge.example/internal/audit-flush"
EMAIL="fixture-audit-scheduler@example-project.iam.gserviceaccount.com"

@pytest.fixture
def signed():
    key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
    private=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption())
    public=key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    signer=crypt.RSASigner.from_string(private,key_id="scheduler-fixture")
    def certificates(url,method="GET",**kwargs):
        assert url=="https://www.googleapis.com/oauth2/v1/certs" and kwargs["timeout"]==5
        return SimpleNamespace(status=200,data=json.dumps({"scheduler-fixture":public}).encode(),headers={})
    def token(**overrides):
        now=int(time.time())
        return jwt.encode(signer,{"iss":"https://accounts.google.com","aud":AUD,"iat":now,"exp":now+600,
            "sub":"fixture-scheduler-subject","email":EMAIL,"email_verified":True,**overrides}).decode()
    return SimpleNamespace(token=token,verifier=SchedulerVerifier(AUD,EMAIL,certificates_request=certificates))


async def test_google_signature_and_fixed_scheduler_identity_are_verified(signed):
    claims=await signed.verifier.verify(signed.token())
    assert claims["email"]==EMAIL


@pytest.mark.parametrize("changes",[{"iss":"https://evil.example"},{"aud":"https://bridge.example"},{"exp":1},{"email":"other@example-project.iam.gserviceaccount.com"},{"email_verified":False},{"email_verified":"true"},{"sub":""},{"aud":[AUD,"https://other.example"]}])
async def test_wrong_scheduler_claims_are_rejected(signed,changes):
    with pytest.raises(SchedulerAuthError): await signed.verifier.verify(signed.token(**changes))


async def test_invalid_signature_opaque_mcp_and_browser_tokens_are_rejected(signed):
    parts=signed.token().split("."); parts[2]=("A" if parts[2][0]!="A" else "B")+parts[2][1:]
    for raw in [".".join(parts),"opaque-mcp-bearer","browser-cookie",None]:
        with pytest.raises(SchedulerAuthError): await signed.verifier.verify(raw)


@pytest.mark.parametrize("url",["http://bridge.example","https://localhost/internal/audit-flush","https://127.0.0.1","https://[::1]","https://user@bridge.example","https://bridge.example?secret=x","https://bridge.example#fragment"])
def test_scheduler_audience_is_fixed_public_https_without_query(url):
    with pytest.raises(ValueError): SchedulerVerifier(url,EMAIL)


class Flush:
    def __init__(self): self.calls=0; self.fail=False
    async def flush(self):
        self.calls+=1
        if self.fail: raise RuntimeError("private-store-body")
        return {"sent":2,"failed":0}


async def test_flush_endpoint_accepts_only_scheduler_bearer_and_post(signed):
    flusher=Flush(); app=Starlette(routes=audit_routes(flusher,signed.verifier))
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),base_url="https://bridge.example") as client:
        for headers in [{},{"Cookie":"__Host-bridge_session=browser-cookie"},{"Authorization":"Bearer opaque-mcp-token"},{"Authorization":"Basic irrelevant"}]:
            response=await client.post("/internal/audit-flush",headers=headers)
            assert response.status_code==401 and flusher.calls==0
        assert (await client.get("/internal/audit-flush")).status_code==405
        response=await client.post("/internal/audit-flush",headers={"Authorization":"Bearer "+signed.token()})
        assert response.status_code==200 and response.json()=={"sent":2,"failed":0} and flusher.calls==1
        flusher.fail=True
        response=await client.post("/internal/audit-flush",headers={"Authorization":"Bearer "+signed.token()})
        assert response.status_code==503 and response.json()=={"error":"AUDIT_UNAVAILABLE"}
        assert "private-store-body" not in response.text


async def test_duplicate_bearer_headers_are_rejected_before_flush(signed):
    flusher=Flush(); app=Starlette(routes=audit_routes(flusher,signed.verifier))
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),base_url="https://bridge.example") as client:
        response=await client.post("/internal/audit-flush",headers=[("authorization","Bearer "+signed.token()),("authorization","Bearer opaque")])
        assert response.status_code==401 and flusher.calls==0
