"""HTTPだけをfixtureにし、google-authのmetadata→IAM発行経路を通す。"""
import asyncio
from datetime import datetime, timezone
import json
import threading
import traceback
from types import SimpleNamespace
from urllib.parse import urlsplit

from google.auth import compute_engine
from google.oauth2 import credentials as user_credentials
from google.oauth2 import service_account
import pytest

from credential_provider import CredentialProvider, CredentialUnavailable

BASE_TIME = datetime(2030, 1, 1, tzinfo=timezone.utc).timestamp()
IAM_URL = ("https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
           "fixture-ga-reader@example-project.iam.gserviceaccount.com:generateAccessToken")


class IssuanceHTTP:
    """google-auth Request protocolの外部HTTP境界。実token/ネットワークは使わない。"""
    def __init__(self, clock):
        self.clock = clock
        self.calls = []
        self.iam_calls = 0
        self.failure = None
        self.started = threading.Event()
        self.release = threading.Event()
        self.block = False

    def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kwargs):
        self.calls.append((url, method, body, headers, timeout))
        if url == IAM_URL:
            self.iam_calls += 1
            self.started.set()
            if self.block:
                assert self.release.wait(3), "fixture release deadline exceeded"
            if self.failure:
                return SimpleNamespace(status=403, data=json.dumps({"error": self.failure}).encode(), headers={})
            expiry = datetime.fromtimestamp(self.clock() + 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            payload = {"accessToken": f"fixture-target-{self.iam_calls}", "expireTime": expiry}
            return SimpleNamespace(status=200, data=json.dumps(payload).encode(), headers={})
        path = urlsplit(url).path
        assert urlsplit(url).hostname == "metadata.google.internal"
        assert method == "GET"
        if path.endswith("/service-accounts/default/"):
            payload = {"email": "fixture-runtime@example.iam.gserviceaccount.com",
                       "scopes": ["https://www.googleapis.com/auth/cloud-platform"], "aliases": ["default"]}
        elif path.endswith("/service-accounts/default/token"):
            payload = {"access_token": "fixture-runtime-token", "expires_in": 3600, "token_type": "Bearer"}
        else:
            raise AssertionError("Unexpected fixture endpoint")
        return SimpleNamespace(status=200, data=json.dumps(payload).encode(), headers={"content-type": "application/json"})


@pytest.fixture(autouse=True)
def forbid_hidden_http(monkeypatch):
    # google-authの別経路がRequestを内部生成した場合も実通信前に失敗させる。
    from google.auth.transport import requests
    def forbidden(*args, **kwargs):
        raise AssertionError("HTTP outside injected request")
    monkeypatch.setattr(requests.Request, "__call__", forbidden)


@pytest.fixture
def issuance():
    now = [BASE_TIME]
    clock = lambda: now[0]
    http = IssuanceHTTP(clock)
    provider = CredentialProvider(source_credentials=compute_engine.Credentials(), request=http, clock=clock)
    return provider, http, now


async def test_google_auth_issues_only_fixed_reader_scope_lifetime_with_bounded_http(issuance):
    provider, http, _ = issuance
    assert await provider.get() == "fixture-target-1"
    iam = [call for call in http.calls if call[0] == IAM_URL]
    assert len(iam) == 1
    _, method, body, headers, _ = iam[0]
    assert method == "POST"
    assert json.loads(body) == {"delegates": None,
                                "scope": ["https://www.googleapis.com/auth/analytics.readonly"],
                                "lifetime": "3600s"}
    assert headers["authorization"] == "Bearer fixture-runtime-token"
    assert all(0 < call[4] <= 5 for call in http.calls)


async def test_default_source_ignores_user_adc_environment(monkeypatch, tmp_path):
    adc = tmp_path / "adc.json"
    adc.write_text(json.dumps({"type": "authorized_user", "client_id": "fixture", "client_secret": "fixture-secret",
                               "refresh_token": "fixture-refresh"}))
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc))
    http = IssuanceHTTP(lambda: BASE_TIME)
    provider = CredentialProvider(request=http, clock=lambda: BASE_TIME)
    assert await provider.get() == "fixture-target-1"
    assert any("metadata.google.internal" in call[0] for call in http.calls)


async def test_token_is_cached_until_exactly_five_minutes_before_expiry(issuance):
    provider, http, now = issuance
    assert await provider.get() == "fixture-target-1"
    now[0] += 3299
    assert await provider.get("ga4-main") == "fixture-target-1"
    now[0] += 1
    assert await provider.get() == "fixture-target-2"
    assert http.iam_calls == 2


async def test_concurrent_callers_share_one_issuance_without_blocking_event_loop(issuance):
    provider, http, _ = issuance
    http.block = True
    calls = [asyncio.create_task(provider.get()) for _ in range(20)]
    try:
        assert await asyncio.to_thread(http.started.wait, 2)
        await asyncio.sleep(0)
        assert not any(task.done() for task in calls)
    finally:
        http.release.set()
    assert await asyncio.gather(*calls) == ["fixture-target-1"] * 20
    assert http.iam_calls == 1


async def test_cancelled_waiter_does_not_cancel_shared_issuance(issuance):
    provider, http, _ = issuance
    http.block = True
    cancelled = asyncio.create_task(provider.get())
    survivor = asyncio.create_task(provider.get())
    try:
        assert await asyncio.to_thread(http.started.wait, 2)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
    finally:
        http.release.set()
    assert await survivor == "fixture-target-1"
    assert http.iam_calls == 1


async def test_failure_is_fixed_secret_free_and_later_call_retries(issuance, caplog):
    provider, http, _ = issuance
    http.failure = "fixture-secret-and-api-free-text"
    with pytest.raises(CredentialUnavailable) as failure:
        await provider.get()
    rendered = "".join(traceback.format_exception(failure.value))
    assert str(failure.value) == "credential_unavailable"
    assert "fixture-secret" not in rendered + caplog.text
    assert failure.value.__cause__ is None
    assert failure.value.__context__ is None
    http.failure = None
    assert await provider.get() == "fixture-target-2"


async def test_refresh_failure_never_returns_old_token_even_before_actual_expiry(issuance):
    provider, http, now = issuance
    assert await provider.get() == "fixture-target-1"
    now[0] += 3300
    http.failure = "fixture-denied"
    with pytest.raises(CredentialUnavailable):
        await provider.get()


@pytest.mark.parametrize("connector", ["other", "ga4-main?scope=admin", None, {"target": "other"}])
async def test_unknown_connector_fails_without_contacting_google(issuance, connector):
    provider, http, _ = issuance
    with pytest.raises(CredentialUnavailable, match="^credential_unavailable$"):
        await provider.get(connector)
    assert http.calls == []


@pytest.mark.parametrize("override", [{"target_principal": "other@example.com"},
                                      {"scopes": ["https://www.googleapis.com/auth/cloud-platform"]},
                                      {"lifetime": 7200}])
async def test_callers_cannot_override_impersonation_policy(issuance, override):
    provider, http, _ = issuance
    with pytest.raises(TypeError):
        await provider.get(**override)
    with pytest.raises(TypeError):
        CredentialProvider(**override)
    assert http.calls == []


@pytest.mark.parametrize("source", [user_credentials.Credentials(token="fixture-user-token"),
    service_account.Credentials(signer=None, service_account_email="fixture-key@example.com",
                                token_uri="https://oauth2.googleapis.com/token")])
def test_user_adc_and_service_account_key_credentials_are_rejected(source):
    with pytest.raises(CredentialUnavailable, match="^credential_unavailable$"):
        CredentialProvider(source_credentials=source)


async def test_metadata_transport_error_cannot_leak_into_google_auth_warning(monkeypatch, caplog):
    from google.auth import exceptions
    from google.auth.compute_engine import _metadata
    # 壊れたtransportを繰り返す待機は検証対象ではない。
    monkeypatch.setattr(_metadata, "ExponentialBackoff", lambda **kwargs: range(1))
    def unavailable(**kwargs):
        raise exceptions.TransportError("fixture-secret-transport-free-text")
    provider = CredentialProvider(request=unavailable, clock=lambda: BASE_TIME)
    with pytest.raises(CredentialUnavailable):
        await provider.get()
    assert "fixture-secret" not in caplog.text


async def test_default_http_adapter_keeps_credentials_out_of_debug_logs(monkeypatch, caplog):
    import logging
    import requests
    http = IssuanceHTTP(lambda: BASE_TIME)
    def send(session, method, url, data=None, headers=None, timeout=None, **kwargs):
        response = http(url, method, data, headers, timeout)
        return SimpleNamespace(status_code=response.status, content=response.data, headers=response.headers)
    monkeypatch.setattr(requests.Session, "request", send)
    provider = CredentialProvider(clock=lambda: BASE_TIME)
    with caplog.at_level(logging.DEBUG):
        assert await provider.get() == "fixture-target-1"
    serialized_records = repr([record.__dict__ for record in caplog.records])
    assert "fixture-runtime-token" not in serialized_records
    assert "fixture-target-1" not in serialized_records
    assert http.iam_calls == 1


async def test_default_http_ignores_ambient_proxies_and_ca_bundles(monkeypatch):
    import requests
    monkeypatch.setenv("HTTP_PROXY", "http://fixture-proxy.invalid:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://fixture-proxy.invalid:8080")
    monkeypatch.setenv("ALL_PROXY", "http://fixture-proxy.invalid:8080")
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/fixture/ambient-ca.pem")
    monkeypatch.setenv("CURL_CA_BUNDLE", "/fixture/other-ambient-ca.pem")
    http = IssuanceHTTP(lambda: BASE_TIME)
    observed = []
    def send(session, prepared, **kwargs):
        # Session.requestの環境設定mergeは実物、外部socket境界だけを置き換える。
        observed.append((session.trust_env, kwargs))
        response = http(prepared.url, prepared.method, prepared.body, prepared.headers, kwargs["timeout"])
        return SimpleNamespace(status_code=response.status, content=response.data, headers=response.headers)
    monkeypatch.setattr(requests.Session, "send", send)
    assert await CredentialProvider(clock=lambda: BASE_TIME).get() == "fixture-target-1"
    assert len(observed) == 3  # metadata info/tokenとIAM発行。
    for trust_env, options in observed:
        assert trust_env is False
        assert options["proxies"] == {}
        assert options["verify"] is True
        assert options["cert"] is None
        assert options["timeout"] == 5
        assert options["allow_redirects"] is False


@pytest.mark.parametrize("identity_matches", [True, False])
async def test_configured_reader_requires_the_configured_runtime_identity(monkeypatch, identity_matches):
    from runtime_credentials import RuntimeMetadataCredentials

    runtime = "fixture-runtime@example.iam.gserviceaccount.com"
    reader = "fixture-reader@fixture-prod.iam.gserviceaccount.com"
    reader_url = (
        "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
        "fixture-reader@fixture-prod.iam.gserviceaccount.com:generateAccessToken"
    )
    clock = lambda: BASE_TIME
    http = IssuanceHTTP(clock)
    monkeypatch.setattr(RuntimeMetadataCredentials, "_request", staticmethod(http))

    def iam(url, **kwargs):
        assert url == reader_url
        return http(IAM_URL, **kwargs)

    expected = runtime if identity_matches else "wrong-runtime@fixture-prod.iam.gserviceaccount.com"
    provider = CredentialProvider(
        source_credentials=RuntimeMetadataCredentials(expected_account=expected),
        request=iam, clock=clock, target_service_account=reader,
    )
    if identity_matches:
        assert await provider.get() == "fixture-target-1"
        assert http.iam_calls == 1
    else:
        with pytest.raises(CredentialUnavailable):
            await provider.get()
        assert http.iam_calls == 0


async def test_bigquery_scope_isolated_from_ga_reader():
    from credential_provider import BigQueryCredentialProvider
    http = IssuanceHTTP(lambda: BASE_TIME)
    account = IAM_URL.split("/")[-1].split(":")[0]
    provider = BigQueryCredentialProvider(source_credentials=compute_engine.Credentials(), request=http,
                                          clock=lambda: BASE_TIME, target_service_account=account)
    with pytest.raises(CredentialUnavailable):
        await provider.get("ga4-main")
    assert await provider.get("bigquery") == "fixture-target-1"
    body = next(body for url, _, body, _, _ in http.calls if url == IAM_URL)
    assert json.loads(body)["scope"] == ["https://www.googleapis.com/auth/bigquery"]
