"""Cloud Run metadata identityから導入設定固定のGA readerへ偽装する。"""
import asyncio
import re
from datetime import timezone
import time
from types import SimpleNamespace

import requests

from google.auth import compute_engine, impersonated_credentials


_TARGET = "fixture-ga-reader@example-project.iam.gserviceaccount.com"
_SCOPES = ("https://www.googleapis.com/auth/analytics.readonly",)
_HTTP_TIMEOUT = 5
_REFRESH_MARGIN = 300


class CredentialUnavailable(Exception):
    """資格情報・Googleの応答本文を公開しない固定の失敗。"""
    def __init__(self):
        super().__init__("credential_unavailable")


class CredentialProvider:
    connector = "ga4-main"
    scopes = _SCOPES

    def __init__(self, *, source_credentials=None, request=None, clock=time.time, target_service_account=_TARGET):
        if not isinstance(target_service_account, str) or not re.fullmatch(
            r"[a-z][a-z0-9-]{4,28}[a-z0-9]@[a-z][a-z0-9-]{4,28}[a-z0-9]\.iam\.gserviceaccount\.com",
            target_service_account,
        ):
            raise CredentialUnavailable()
        self._target_service_account = target_service_account
        # ADC探索は使わない。内部DIにもuser ADCやSA秘密鍵を受け付けない。
        source = source_credentials if source_credentials is not None else compute_engine.Credentials()
        if not isinstance(source, compute_engine.Credentials):
            raise CredentialUnavailable()
        # google-authがuniverse探索用に別Requestを内部生成する経路を閉じる。
        self._source = source.with_universe_domain("googleapis.com")
        self._request = request if request is not None else self._quiet_request
        self._clock = clock
        self._token = None
        self._expires_at = 0
        self._refresh_task = None

    async def get(self, connector_id="ga4-main") -> str:
        if not isinstance(connector_id, str) or connector_id != self.connector:
            raise CredentialUnavailable()
        if self._token is not None and self._clock() < self._expires_at - _REFRESH_MARGIN:
            return self._token
        # await前にtaskを保存するため、同一event loop上の呼出しが発行を共有する。
        if self._refresh_task is None:
            self._refresh_task = asyncio.create_task(self._refresh())
            self._refresh_task.add_done_callback(self._finished)
        return await asyncio.shield(self._refresh_task)

    def _finished(self, task):
        if self._refresh_task is task:
            self._refresh_task = None
        # 全waiterがcancel済みでも、発行失敗を未回収task例外としてログに出さない。
        if not task.cancelled():
            task.exception()

    async def _refresh(self):
        result = await asyncio.to_thread(self._issue)
        if result is None:
            # except節の外で作り、秘密を含む元例外を__context__にも保持しない。
            raise CredentialUnavailable()
        token, expires_at = result
        self._token, self._expires_at = token, expires_at
        return token

    @staticmethod
    def _quiet_request(url, method="GET", body=None, headers=None, timeout=None, **kwargs):
        # google-authのRequestはDEBUG時にAuthorization/応答本文をログへ載せる。
        # HTTPだけを薄く適合させ、署名・IAM発行と応答解析はgoogle-authへ任せる。
        with requests.Session() as session:
            # metadata/IAMの経路・TLS検証をambient proxy/CA設定に委ねない。
            session.trust_env = False
            response = session.request(method, url, data=body, headers=headers,
                                       timeout=timeout, allow_redirects=False, **kwargs)
            return SimpleNamespace(status=response.status_code, data=response.content,
                                   headers=response.headers)

    def _bounded_request(self, *args, **kwargs):
        kwargs["timeout"] = _HTTP_TIMEOUT
        try:
            return self._request(*args, **kwargs)
        except Exception:
            # metadata側はTransportErrorの自由文をwarningへ載せるため、先に遮断する。
            pass
        raise CredentialUnavailable()

    def _issue(self):
        try:
            credentials = impersonated_credentials.Credentials(
                source_credentials=self._source,
                target_principal=self._target_service_account,
                target_scopes=list(self.scopes),
                lifetime=3600,
            )
            credentials.refresh(self._bounded_request)
            token, expiry = credentials.token, credentials.expiry
            if not isinstance(token, str) or not token or expiry is None:
                return None
            # google-authのIAM expiryはUTCのnaive datetime。
            expires_at = expiry.replace(tzinfo=timezone.utc).timestamp()
            if expires_at <= self._clock() + _REFRESH_MARGIN:
                return None
            return token, expires_at
        except Exception:
            # API本文・transport例外は境界外へ返さず、ログにも記録しない。
            return None


class BigQueryCredentialProvider(CredentialProvider):
    connector = "bigquery"
    scopes = ("https://www.googleapis.com/auth/bigquery",)

    def __init__(self, *, target_service_account, **kwargs):
        super().__init__(target_service_account=target_service_account, **kwargs)
