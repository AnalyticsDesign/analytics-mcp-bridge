#!/usr/bin/env python3
"""Verify a designated administrator through a loopback-only Google OIDC flow."""
import argparse
from getpass import getpass
import hmac
import json
import logging
from pathlib import Path
import re
import stat
import subprocess
import sys
from threading import Lock
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "spikes" / "m2-connectivity"))
from audit_outbox import quiet_request
from google_login_probe import CALLBACK, FlowError, GoogleIdentity, create_login_probe, digest
from identity_core import GOOGLE_ISSUER, identity_claims, normalize_email
from oauth_core import OAuthError


class LoopbackFlow:
    """Keep one launch and its browser-bound result in local process memory."""

    def __init__(self, *, now=time.time):
        self.now = now
        self.lock = Lock()
        self.pending = None
        self.result = None

    def put(self, state, data):
        with self.lock:
            self.pending = (digest(state), data)
            self.result = None

    def consume(self, state, cookie):
        with self.lock:
            if self.pending is None:
                raise FlowError()
            known_state, flow = self.pending
            if (flow["expires_at"] <= self.now() or not hmac.compare_digest(known_state, digest(state))
                    or not hmac.compare_digest(flow["cookie_hash"], digest(cookie))):
                raise FlowError()
            self.pending = None
            return flow

    def save_result(self, cookie, data):
        with self.lock:
            self.result = (digest(cookie), self.now() + 600, data)

    def get_result(self, cookie):
        with self.lock:
            if self.result is None:
                return None
            known_cookie, expiry, data = self.result
            return data if self.now() < expiry and hmac.compare_digest(known_cookie, digest(cookie)) else None


def capture_admin(claims, expected_email):
    email, _ = identity_claims(claims)
    if email != normalize_email(expected_email):
        raise OAuthError("invalid_identity")
    return {"iss": GOOGLE_ISSUER, "sub": claims["sub"], "email": email, "email_verified": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("project", "environment", "client-id", "secret-version"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--emit-claims", action="store_true",
                        help="Pipe verified claims to the recovery tool instead of adding bootstrap Secret versions.")
    args = parser.parse_args()

    def gcloud(*command, data=None):
        return subprocess.run(
            ["gcloud", *command, f"--project={args.project}", "--quiet"], input=data,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, check=True,
        ).stdout

    try:
        if (not re.fullmatch(r"[a-z][a-z0-9-]{2,18}[a-z0-9]", args.environment)
                or not re.fullmatch(r"[A-Za-z0-9_-]+\.apps\.googleusercontent\.com", args.client_id)
                or not re.fullmatch(r"[1-9][0-9]*", args.secret_version)
                or (args.emit_claims and not stat.S_ISFIFO(Path("/dev/fd/1").stat().st_mode))):
            raise ValueError("Invalid bootstrap options or claims destination")
        expected_email = normalize_email(getpass("Authorized administrator email: "))
        secret = gcloud("secrets", "versions", "access", args.secret_version,
                        f"--secret={args.environment}-google-oauth").decode("utf-8")
        google = GoogleIdentity(args.client_id, secret, CALLBACK, certificates_request=quiet_request)
        credentials = {}

        def remember(claims):
            if credentials:
                raise OAuthError("invalid_identity")
            credentials.update(capture_admin(claims, expected_email))

        import uvicorn

        for logger in ("authlib", "httpx", "httpcore", "google.auth"):
            logging.getLogger(logger).setLevel(logging.CRITICAL)
        print("Open http://127.0.0.1:8765/ on this computer. After verified=true, stop with Ctrl+C.", file=sys.stderr)
        try:
            uvicorn.run(create_login_probe(google, LoopbackFlow(), CALLBACK, on_verified=remember),
                        host="127.0.0.1", port=8765, access_log=False, log_config=None, proxy_headers=False)
        except KeyboardInterrupt:
            pass
        if not credentials:
            raise OAuthError("invalid_identity")
        if args.emit_claims:
            print(json.dumps(credentials))
            return
        version_name = gcloud("secrets", "versions", "add", f"{args.environment}-admin-identity",
                              "--data-file=-", "--format=value(name)",
                              data=json.dumps(credentials).encode()).decode("ascii").strip()
        if not re.fullmatch(r"projects/[a-z0-9-]+/secrets/[a-z0-9-]+/versions/[1-9][0-9]*", version_name):
            raise ValueError("Unexpected Secret Manager response")
        print(version_name)
    except (Exception, KeyboardInterrupt):
        parser.exit(1, "Administrator verification or Secret Manager staging failed. Check version metadata before retrying.\n")


if __name__ == "__main__":
    main()
