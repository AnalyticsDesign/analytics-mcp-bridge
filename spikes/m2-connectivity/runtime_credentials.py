"""指定したCloud Run実行SAのmetadata資格情報だけを使う。"""
import threading
from urllib.parse import urlsplit

from google.auth import compute_engine

from audit_outbox import quiet_request
from credential_provider import CredentialUnavailable


class RuntimeMetadataCredentials(compute_engine.Credentials):
    """SDKが渡すtransportを使わず、metadataだけをquiet/5秒で更新する。"""
    def __init__(self, *args, expected_account=None, **kwargs):
        kwargs["universe_domain"] = "googleapis.com"
        super().__init__(*args, **kwargs)
        self._expected_account = expected_account
        self._refresh_lock = threading.Lock()

    def _make_copy(self):
        copied = super()._make_copy()
        copied._expected_account = self._expected_account
        return copied

    @staticmethod
    def _request(url, **kwargs):
        return quiet_request(url, **kwargs)

    def _safe_request(self, url, **kwargs):
        parsed = urlsplit(url)
        if (parsed.scheme != "http" or parsed.hostname != "metadata.google.internal"
                or parsed.username or parsed.password or parsed.fragment
                or not parsed.path.startswith("/computeMetadata/v1/instance/service-accounts/")):
            raise CredentialUnavailable()
        kwargs["timeout"] = 5
        try:
            response = self._request(url, **kwargs)
            if response.status == 200:
                return response
        except Exception:
            pass
        # metadataのTransportError warningへ応答本文・自由文を渡さない。
        raise CredentialUnavailable()

    def refresh(self, request):
        succeeded = False
        try:
            with self._refresh_lock:
                super().refresh(self._safe_request)
                if self.service_account_email != self._expected_account:
                    self.token = self.expiry = None
                    raise CredentialUnavailable()
                succeeded = True
        except Exception:
            pass
        if not succeeded:
            raise CredentialUnavailable()
