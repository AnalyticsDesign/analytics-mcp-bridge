"""Start the pinned official MCP on loopback with a per-request read budget.

The official sources remain unmodified. GAPIC private interfaces are deliberately
restricted to the versions in uv.lock; a dependency change must be revalidated.
This wrapper does not close request clients: cancelling an ASGI request does not
stop the official asyncio.to_thread worker, so closing from ASGI finally would
race a running RPC or its pager. Client/channel lifetime remains upstream-owned.
"""
from __future__ import annotations

import argparse
import contextvars
import functools
from importlib import metadata
import inspect
import json
import math
import os
import sys
import threading
import time

MAX_READ_SECONDS = 45.0
UPSTREAM_SHA = "7df9ffe45ded970ed5d3950cc035b6556ad31a9f"
_LOCKED_VERSIONS = {
    "google-api-core": "2.44.0",
    "google-analytics-admin": "0.30.2",
    "google-analytics-data": "0.23.3",
    "mcp": "2.3.0",
}
# Counts detect added/unwrapped methods at the pinned private GAPIC boundary.
_CLIENT_METHOD_COUNTS = {
    "google.analytics.admin_v1beta.services.analytics_admin_service.client.AnalyticsAdminServiceClient": 54,
    "google.analytics.admin_v1alpha.services.analytics_admin_service.client.AnalyticsAdminServiceClient": 156,
    "google.analytics.data_v1beta.services.beta_analytics_data.client.BetaAnalyticsDataClient": 11,
    "google.analytics.data_v1alpha.services.alpha_analytics_data.client.AlphaAnalyticsDataClient": 16,
}
request_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "bridge_upstream_monotonic_deadline", default=None
)
_install_lock = threading.Lock()


def remaining_timeout() -> float:
    """Fail closed outside a bounded request, including expired pager fetches."""
    from google.api_core.exceptions import DeadlineExceeded

    deadline = request_deadline.get()
    remaining = deadline - time.monotonic() if deadline is not None else 0.0
    if not math.isfinite(remaining) or remaining <= 0:
        raise DeadlineExceeded("Upstream read deadline exceeded")
    return min(MAX_READ_SECONDS, remaining)


class DeadlineMiddleware:
    """Translate the trusted gateway's Unix deadline to a monotonic budget."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        values = [value for key, value in scope.get("headers", []) if key.lower() == b"x-bridge-deadline"]
        try:
            wall_now = time.time()
            if not values:
                budget = MAX_READ_SECONDS
            else:
                if len(values) != 1:
                    raise ValueError
                supplied = float(values[0].decode("ascii"))
                if not math.isfinite(supplied):
                    raise ValueError
                budget = min(MAX_READ_SECONDS, supplied - wall_now)
        except (ValueError, UnicodeError, OverflowError):
            await send({"type": "http.response.start", "status": 400, "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
            await send({"type": "http.response.body", "body": b"Invalid bridge deadline"})
            return
        token = request_deadline.set(time.monotonic() + budget)
        try:
            await self.app(scope, receive, send)
        finally:
            request_deadline.reset(token)


class _BoundRPC:
    def __init__(self, rpc):
        self.rpc = rpc

    def __call__(self, *args, **kwargs):
        # GAPIC's _GapicCallable recognizes retry=None as no retry. Overwrite
        # caller-provided values too; a pager retains this callable per page.
        kwargs["retry"] = None
        kwargs["timeout"] = remaining_timeout()
        return self.rpc(*args, **kwargs)


def bound_client(client):
    """Interpose each generated RPC without replacing generated pager logic."""
    from google.api_core.gapic_v1.method import _GapicCallable

    name = f"{type(client).__module__}.{type(client).__name__}"
    transport = getattr(client, "transport", None)
    wrapped = getattr(transport, "_wrapped_methods", None)
    expected_count = _CLIENT_METHOD_COUNTS.get(name)
    if type(wrapped) is not dict or expected_count is None or len(wrapped) != expected_count:
        raise RuntimeError("Unsupported GAPIC transport layout")
    if not all(callable(key) and isinstance(value, (_GapicCallable, _BoundRPC)) for key, value in wrapped.items()):
        raise RuntimeError("Unsupported GAPIC callable layout")
    for key, value in tuple(wrapped.items()):
        if not isinstance(value, _BoundRPC):
            wrapped[key] = _BoundRPC(value)
    return client


def verify_dependency_lock() -> None:
    """Reject dependency drift before using a private interposition point."""
    for name, expected in _LOCKED_VERSIONS.items():
        if metadata.version(name) != expected:
            raise RuntimeError("Upstream dependency lock mismatch")
    direct_url = metadata.distribution("analytics-mcp").read_text("direct_url.json")
    try:
        commit = json.loads(direct_url or "{}")["vcs_info"]["commit_id"]
    except (ValueError, KeyError, TypeError) as exc:
        raise RuntimeError("Upstream source lock unavailable") from exc
    if commit != UPSTREAM_SHA:
        raise RuntimeError("Upstream source lock mismatch")


def _install_client_boundary() -> None:
    from analytics_mcp.tools import client as official

    with _install_lock:
        create = official._ClientManager._create_client
        if not getattr(create, "_bridge_bounded", False):
            if tuple(inspect.signature(create).parameters) != ("self", "client_cls"):
                raise RuntimeError("Unsupported GAPIC client factory layout")

            @functools.wraps(create)
            def bounded_create(self, client_cls):
                # Keep the official request credentials; never fall back to ADC,
                # including if another local caller changes its global setting.
                if official._request_credentials.get() is None:
                    raise official.MissingCredentialsError("Request credentials required")
                remaining_timeout()
                return bound_client(create(self, client_cls))

            bounded_create._bridge_bounded = True
            official._ClientManager._create_client = bounded_create
        official.set_allow_write(False)
        official.set_require_request_credentials(True)


def _validate_environment() -> None:
    for name in ("ANALYTICS_MCP_ALLOW_WRITE", "ANALYTICS_MCP_OAUTH"):
        value = os.environ.get(name, "").strip().lower()
        if value not in ("", "0", "false", "no", "off"):
            raise ValueError("Unsafe upstream environment")
    if os.environ.get("ANALYTICS_MCP_ISSUER_URL", "").strip():
        raise ValueError("Upstream issuer URL is not configurable")


def build_bounded_http_app(port: int = 9001):
    """Build the ASGI application; port is internal/test-only, host is fixed."""
    _validate_environment()
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid internal upstream port")
    verify_dependency_lock()
    _install_client_boundary()
    from analytics_mcp.server import build_http_app

    args = argparse.Namespace(
        host="127.0.0.1", port=port, allow_write=False, oauth=False,
        issuer_url=None, stateless_http=True,
    )
    return DeadlineMiddleware(build_http_app(args))


def main(argv=None) -> int:
    """Start the one fixed upstream endpoint, silencing before official import."""
    # dup2 also covers native gRPC output; redirect_stdout alone does not.
    null_fd = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(null_fd, 1)
        os.dup2(null_fd, 2)
    finally:
        if null_fd not in (1, 2):
            os.close(null_fd)
    if list(sys.argv[1:] if argv is None else argv):
        return 2
    health = None
    exit_code = 0
    try:
        app = build_bounded_http_app()
        from upstream_health import UpstreamHealthServer
        import uvicorn

        # Platform probes cannot select the target host. Expose a separate,
        # health-only listener; the official MCP stays on loopback throughout.
        health = UpstreamHealthServer()
        health.start()
        uvicorn.run(app, host="127.0.0.1", port=9001, access_log=False, log_config=None)
    except Exception:
        exit_code = 1
    finally:
        if health is not None:
            try:
                health.close()
            except Exception:
                exit_code = 1
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
