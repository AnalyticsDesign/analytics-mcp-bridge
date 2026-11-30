"""Scheduler専用Google署名ID token認証と固定flush endpoint。"""
import asyncio
import ipaddress
import re
from urllib.parse import urlsplit

from google.oauth2 import id_token
from starlette.responses import JSONResponse
from starlette.routing import Route

from audit_outbox import quiet_request


class SchedulerAuthError(Exception):
    def __init__(self): super().__init__("Scheduler authentication failed")


class SchedulerVerifier:
    def __init__(self, audience, scheduler_email, *, certificates_request=None, project_id="example-project"):
        parsed = urlsplit(audience)
        hostname = parsed.hostname or ""
        try: loopback = ipaddress.ip_address(hostname).is_loopback
        except ValueError: loopback = hostname == "localhost" or hostname.endswith(".localhost")
        if parsed.scheme != "https" or not hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or loopback:
            raise ValueError("A fixed public HTTPS scheduler audience is required")
        if not isinstance(scheduler_email, str) or not re.fullmatch(rf"[a-z][a-z0-9-]{{4,28}}[a-z0-9]@{re.escape(project_id)}\.iam\.gserviceaccount\.com", scheduler_email):
            raise ValueError("A fixed scheduler service account is required")
        self.audience, self.scheduler_email = audience, scheduler_email
        self._certificates_request = certificates_request if certificates_request is not None else quiet_request

    def _request(self, url, **kwargs):
        if url != "https://www.googleapis.com/oauth2/v1/certs": raise SchedulerAuthError()
        kwargs["timeout"] = 5
        return self._certificates_request(url, **kwargs)

    def _verify(self, raw):
        try:
            if not isinstance(raw, str) or not raw or len(raw) > 16384 or raw.count(".") != 2: return None
            claims = id_token.verify_oauth2_token(raw, self._request, self.audience)
            if (claims.get("iss") not in {"https://accounts.google.com", "accounts.google.com"}
                    or claims.get("aud") != self.audience or claims.get("email") != self.scheduler_email
                    or claims.get("email_verified") is not True or not isinstance(claims.get("sub"), str) or not claims["sub"]):
                return None
            return claims
        except Exception:
            return None

    async def verify(self, raw):
        claims = await asyncio.to_thread(self._verify, raw)
        if claims is None: raise SchedulerAuthError()
        return claims


def audit_routes(flusher, verifier):
    async def flush(request):
        values = request.headers.getlist("authorization")
        parts = values[0].split() if len(values) == 1 else []
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return JSONResponse({"error": "UNAUTHORIZED"}, status_code=401)
        try:
            await verifier.verify(parts[1])
        except Exception:
            return JSONResponse({"error": "UNAUTHORIZED"}, status_code=401)
        try:
            return JSONResponse(await flusher.flush())
        except Exception:
            return JSONResponse({"error": "AUDIT_UNAVAILABLE"}, status_code=503)
    return [Route("/internal/audit-flush", flush, methods=["POST"])]
