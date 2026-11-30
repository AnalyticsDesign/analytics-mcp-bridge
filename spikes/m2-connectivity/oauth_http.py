"""M2のOAuth HTTP境界。公開host・originは導入設定に固定する。"""
import asyncio
from contextlib import asynccontextmanager
from html import escape
import json
import re
import secrets
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from oauth_core import OAuthError
from oauth_flows import BrowserFlows
from oauth_registration import RestrictedRegistration

FLOW_COOKIE = "__Host-bridge_auth_flow"
SESSION_COOKIE = "__Host-bridge_session"
CSRF_COOKIE = "__Host-bridge_csrf"
DEFAULT_CSP = "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"

class InputError(Exception):
    def __init__(self, status=400): self.status = status

def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result: raise InputError()
        result[key] = value
    return result

def parameters(raw):
    try:
        if len(raw) > 16384 or re.search(r"%(?![0-9A-Fa-f]{2})", raw): raise InputError()
        return unique_pairs(parse_qsl(raw, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=32))
    except (ValueError, UnicodeError): raise InputError() from None

async def read_body(request, content_type):
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != content_type: raise InputError(415)
    body = b""
    async for piece in request.stream():
        if len(body) + len(piece) > 16384: raise InputError(413)
        body += piece
    try: return body.decode("utf-8")
    except UnicodeError: raise InputError() from None

async def form(request): return parameters(await read_body(request, "application/x-www-form-urlencoded"))

def one_header(request, name):
    values = request.headers.getlist(name)
    if len(values) > 1: raise InputError()
    return values[0] if values else None

def queryless_error(): return RedirectResponse("/auth/error", status_code=303)

def set_cookie(response, name, value, max_age):
    response.set_cookie(name, value, max_age=max_age, secure=True, httponly=True, samesite="lax", path="/")

class OAuthHTTPBoundary:
    def __init__(self, router, core, mcp_app, allowed_origins):
        self.router, self.core, self.mcp_app = router, core, mcp_app
        self.host = urlsplit(core.issuer).netloc
        self.origins = {core.issuer, *allowed_origins}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http": return await self.router(scope, receive, send)
        request = Request(scope)
        response_started = response_complete = False
        origin = None
        async def secured(message):
            nonlocal response_started, response_complete
            if message["type"] == "http.response.start":
                response_started = True
                # no-referrerはブラウザの同意POSTをOrigin:nullにする。同意HTMLだけ
                # same-originとし、外部へのReferer漏洩を防ぎつつ厳密なOrigin/CSRF検証を維持する。
                consent_html = request.method == "GET" and scope["path"] == "/oauth/consent" and message["status"] == 200
                admin_html = request.method == "GET" and scope["path"] == "/admin" and message["status"] == 200
                same_origin_page = consent_html or admin_html
                referrer_policy = b"same-origin" if same_origin_page else b"no-referrer"
                headers = message.get("headers", [])
                # 同意handlerが検証済みclientの戻り先だけを含むCSPを作る。重複policyの
                # intersectionで303先を再び拒否しない。他の応答は既定のself限定を維持する。
                csp = [] if same_origin_page and any(name.lower() == b"content-security-policy" for name, _ in headers) else [
                    (b"content-security-policy", DEFAULT_CSP.encode("ascii"))]
                message = {**message, "headers": [*headers, (b"cache-control", b"no-store"),
                    (b"referrer-policy", referrer_policy), *csp]}
            if message["type"] == "http.response.start" and origin in self.origins:
                message["headers"].extend([(b"access-control-allow-origin", origin.encode("ascii")), (b"vary", b"Origin"),
                    (b"access-control-expose-headers", b"WWW-Authenticate, MCP-Session-Id, MCP-Protocol-Version")])
            if message["type"] == "http.response.body" and not message.get("more_body", False): response_complete = True
            await send(message)
        try:
            host, origin = one_header(request, "host"), one_header(request, "origin")
            if host != self.host or (origin is not None and origin not in self.origins):
                return await JSONResponse({"error": "FORBIDDEN"}, status_code=403)(scope, receive, secured)
            if request.method == "OPTIONS" and origin is not None:
                method = one_header(request, "access-control-request-method")
                requested = one_header(request, "access-control-request-headers") or ""
                header_names = {name.strip().lower() for name in requested.split(",") if name.strip()}
                allowed_headers = {"authorization", "content-type", "accept", "mcp-protocol-version", "mcp-session-id", "last-event-id"}
                if method not in {"GET", "POST"} or header_names - allowed_headers:
                    return await JSONResponse({"error": "FORBIDDEN"}, status_code=403)(scope, receive, secured)
                return await Response(status_code=204, headers={"Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                    "Access-Control-Allow-Headers": ", ".join(sorted(allowed_headers))})(scope, receive, secured)
            if scope["path"] not in {"/mcp", "/mcp/"}:
                return await self.router(scope, receive, secured)
            auth = one_header(request, "authorization")
            parts = auth.split() if auth else []
            if len(parts) != 2 or parts[0].lower() != "bearer": raise OAuthError("invalid_grant")
            deadline = time.monotonic() + 120
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                actor = await asyncio.to_thread(self.core.authenticate, parts[1])
            return await self.mcp_app({**scope, "bridge_actor": actor, "bridge_deadline": deadline}, receive, secured)
        except InputError as exc:
            return await JSONResponse({"error": "invalid_request"}, status_code=exc.status)(scope, receive, secured)
        except OAuthError as exc:
            status = 403 if exc.code == "access_denied" else 401
            headers = {"WWW-Authenticate": 'Bearer resource_metadata="' + self.core.issuer + '/.well-known/oauth-protected-resource/mcp", scope="bridge:read"'} if status == 401 else {}
            return await JSONResponse({"error": "UNAUTHORIZED"}, status_code=status, headers=headers)(scope, receive, secured)
        except Exception:
            if response_started:
                if not response_complete: await secured({"type": "http.response.body", "body": b"", "more_body": False})
                return
            return await JSONResponse({"error": "STORE_UNAVAILABLE"}, status_code=503)(scope, receive, secured)

def create_oauth_app(core, identity, google, *, mcp_app, registration_templates=(), registration_profiles=(), public_resource_labels=(), public_resource_reader=None, allowed_origins=(), extra_routes=(), admin_renderer=None):
    flows = BrowserFlows(core, identity)

    def resource_labels(tx):
        if public_resource_reader is None:
            return public_resource_labels
        return [f"{row['display_name']} ({row['property_id']})" for row in public_resource_reader(tx)]
    registration = RestrictedRegistration(core, registration_templates, profiles=tuple(registration_profiles))

    async def resource_metadata(request):
        return JSONResponse({"resource": core.resource, "authorization_servers": [core.issuer], "scopes_supported": ["bridge:read"], "bearer_methods_supported": ["header"]})

    async def server_metadata(request):
        return JSONResponse({"issuer": core.issuer, "authorization_endpoint": core.issuer + "/oauth/authorize",
            "token_endpoint": core.issuer + "/oauth/token", "revocation_endpoint": core.issuer + "/oauth/revoke",
            "registration_endpoint": core.issuer + "/oauth/register", "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"], "scopes_supported": ["bridge:read"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none", "client_secret_basic"],
            "authorization_response_iss_parameter_supported": True})

    async def register(request):
        try:
            raw = await read_body(request, "application/json")
            metadata = json.loads(raw, object_pairs_hook=unique_pairs)
            result = await asyncio.to_thread(registration.register, metadata)
            return JSONResponse(result, status_code=201)
        except InputError as exc: return JSONResponse({"error": "invalid_client_metadata"}, status_code=exc.status)
        except (ValueError, OAuthError): return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)

    async def token(request):
        try:
            data = await form(request)
            if set(data) - {"grant_type", "client_id", "code", "redirect_uri", "resource", "code_verifier", "refresh_token", "scope", "client_secret"}: raise InputError()
            if data.get("resource") != core.resource: raise InputError()
            client = await asyncio.to_thread(core.authenticate_client, data, one_header(request, "authorization"))
            if data.get("scope", "bridge:read") != "bridge:read": raise OAuthError("invalid_scope")
            if data.get("grant_type") == "authorization_code":
                result = await asyncio.to_thread(core.exchange_code, data.get("code"), client_id=client["client_id"],
                    redirect_uri=data.get("redirect_uri"), resource=data.get("resource"), verifier=data.get("code_verifier"))
            elif data.get("grant_type") == "refresh_token":
                result = await asyncio.to_thread(core.refresh, data.get("refresh_token"), client["client_id"], data.get("resource"))
            else: raise OAuthError("unsupported_grant_type")
            return JSONResponse(result)
        except InputError as exc: return JSONResponse({"error": "invalid_request"}, status_code=exc.status)
        except OAuthError as exc:
            error = "invalid_grant" if exc.code == "access_denied" else exc.code
            return JSONResponse({"error": error}, status_code=401 if error == "invalid_client" else 400,
                headers={"WWW-Authenticate": 'Basic realm="bridge"'} if error == "invalid_client" else {})

    async def revoke(request):
        try:
            data = await form(request)
            if set(data) - {"token", "token_type_hint", "client_id", "client_secret"} or not data.get("token"): raise InputError()
            client = await asyncio.to_thread(core.authenticate_client, data, one_header(request, "authorization"))
            await asyncio.to_thread(core.revoke, data["token"], client["client_id"])
            return JSONResponse({})
        except InputError as exc: return JSONResponse({"error": "invalid_request"}, status_code=exc.status)
        except OAuthError as exc: return JSONResponse({"error": exc.code}, status_code=401 if exc.code == "invalid_client" else 400)

    async def begin_google(purpose, cookie, authorization=None):
        state, flow = await asyncio.to_thread(flows.begin_google, purpose, cookie, authorization)
        url = await google.authorization_url(state, flow)
        response = RedirectResponse(url, status_code=302)
        set_cookie(response, FLOW_COOKIE, cookie, 600)
        return response

    async def authorize(request):
        try:
            data = parameters(request.scope["query_string"].decode("utf-8"))
            # RFC 6749 §3.1: 未対応の追加hint（ChatGPTのui_locales等）は無視する。
            # 重複・構文・サイズ制限は上のparserで検証し、追加値はIdPや保存stateへ渡さない。
            data = {key: value for key, value in data.items() if key in {
                "response_type", "client_id", "redirect_uri", "resource", "scope", "state",
                "code_challenge", "code_challenge_method"}}
            authorization = await asyncio.to_thread(core.validate_authorization, data)
            cookie = secrets.token_urlsafe(32)
            session = request.cookies.get(SESSION_COOKIE)
            if session:
                try: await asyncio.to_thread(identity.session, session)
                except OAuthError: session = None
            if session:
                await asyncio.to_thread(flows.create_consent, session, cookie, authorization)
                response = RedirectResponse("/oauth/consent", status_code=303)
                set_cookie(response, FLOW_COOKIE, cookie, 600)
                return response
            return await begin_google("mcp_authorize", cookie, authorization)
        except (InputError, OAuthError, UnicodeError): return JSONResponse({"error": "invalid_request"}, status_code=400)

    async def admin_login(request): return await begin_google("admin_login", secrets.token_urlsafe(32))

    async def callback(request):
        try:
            data = parameters(request.scope["query_string"].decode("utf-8"))
            if not data.get("state") or not data.get("code") or data.get("error"): return queryless_error()
            cookie = request.cookies.get(FLOW_COOKIE)
            flow = await asyncio.to_thread(flows.consume_google, data["state"], cookie)
            claims = await google.verify_code(data["code"], flow)
            login = await asyncio.to_thread(identity.login_verified, claims)
            if login["status"] == "pending_binding": return RedirectResponse("/auth/pending", status_code=303)
            if flow["purpose"] == "mcp_authorize":
                await asyncio.to_thread(flows.create_consent, login["session"], cookie, flow["authorization"])
                location = "/oauth/consent"
            else: location = "/admin"
            response = RedirectResponse(location, status_code=303)
            set_cookie(response, SESSION_COOKIE, login["session"], 28800)
            set_cookie(response, CSRF_COOKIE, login["csrf"], 28800)
            return response
        except Exception: return queryless_error()

    async def consent(request):
        session, cookie = request.cookies.get(SESSION_COOKIE), request.cookies.get(FLOW_COOKIE)
        try:
            if request.method == "POST":
                data = await form(request)
                if set(data) != {"csrf", "decision", "consent_id"}: raise OAuthError("access_denied")
                result = await asyncio.to_thread(flows.finish_consent, session, cookie, data["csrf"], one_header(request, "origin"), data["decision"], data["consent_id"])
                uri = urlsplit(result["redirect_uri"])
                params = parse_qsl(uri.query, keep_blank_values=True) + [("state", result["state"]), ("iss", core.issuer)]
                params.append(("code", result["code"]) if result["code"] else ("error", "access_denied"))
                return RedirectResponse(urlunsplit(uri._replace(query=urlencode(params))), status_code=303)
            info = await asyncio.to_thread(flows.consent, session, cookie, resource_labels)
            html = '<h1>接続を許可しますか</h1><p>' + escape(info["client_name"]) + '</p><p>戻り先: ' + escape(urlsplit(info["redirect_uri"]).netloc) + '</p><p>管理者が公開した共通の読取範囲</p><ul>'
            html += ''.join('<li>' + escape(value) + '</li>' for value in info["resource_labels"]) + '</ul>'
            html += '<form method="post" action="/oauth/consent"><input type="hidden" name="consent_id" value="' + escape(info["consent_id"], quote=True) + '"><input type="hidden" name="csrf" value="' + escape(request.cookies.get(CSRF_COOKIE, ''), quote=True) + '"><button name="decision" value="approve">許可する</button><button name="decision" value="deny">拒否する</button></form>'
            target = urlsplit(info["redirect_uri"])
            form_origin = target.scheme + "://" + target.netloc
            # 登録済みURIでも、CSPの構文区切りを含むauthorityはheaderへ入れない。
            if not re.fullmatch(r"https?://[A-Za-z0-9.:[\]-]+", form_origin): raise InputError()
            policy = DEFAULT_CSP.replace("form-action 'self'", "form-action 'self' " + form_origin)
            return HTMLResponse(html, headers={"Content-Security-Policy": policy})
        except InputError as exc: return JSONResponse({"error": "invalid_request"}, status_code=exc.status)
        except OAuthError: return JSONResponse({"error": "FORBIDDEN"}, status_code=403)

    async def admin(request):
        session = request.cookies.get(SESSION_COOKIE)
        if not session:
            if admin_renderer is not None: return RedirectResponse("/admin/login", status_code=303)
            return JSONResponse({"error": "UNAUTHENTICATED"}, status_code=401)
        try: actor = await asyncio.to_thread(identity.session, session)
        except OAuthError:
            if admin_renderer is not None: return RedirectResponse("/admin/login", status_code=303)
            return JSONResponse({"error": "FORBIDDEN"}, status_code=403)
        if actor["role"] != "admin": return JSONResponse({"error": "FORBIDDEN"}, status_code=403)
        if admin_renderer is not None:
            return admin_renderer(request.cookies.get(CSRF_COOKIE, ""))
        return HTMLResponse('<h1>管理者認証</h1><p>管理者の本人確認が完了しました。</p>')

    async def logout(request):
        try:
            data = await form(request)
            if set(data) != {"csrf"}: raise InputError()
            await asyncio.to_thread(identity.logout, request.cookies.get(SESSION_COOKIE), data["csrf"], one_header(request, "origin"))
            response = RedirectResponse("/admin/signed-out" if admin_renderer is not None else "/admin/login", status_code=303)
            response.delete_cookie(SESSION_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
            response.delete_cookie(CSRF_COOKIE, path="/", secure=True, httponly=True, samesite="lax")
            return response
        except InputError as exc: return JSONResponse({"error": "invalid_request"}, status_code=exc.status)
        except OAuthError: return JSONResponse({"error": "FORBIDDEN"}, status_code=403)

    async def error(request): return JSONResponse({"error": "LOGIN_FAILED"}, status_code=400)
    async def pending(request): return HTMLResponse('<h1>管理者による本人確認を待っています</h1>', status_code=403)

    async def unavailable(request, exc): return JSONResponse({"error": "STORE_UNAVAILABLE"}, status_code=503)

    routes = [Route("/.well-known/oauth-protected-resource", resource_metadata), Route("/.well-known/oauth-protected-resource/mcp", resource_metadata),
        Route("/.well-known/oauth-authorization-server", server_metadata), Route("/oauth/register", register, methods=["POST"]),
        Route("/oauth/token", token, methods=["POST"]), Route("/oauth/revoke", revoke, methods=["POST"]),
        Route("/oauth/authorize", authorize), Route("/auth/google/callback", callback), Route("/oauth/consent", consent, methods=["GET", "POST"]),
        Route("/admin/login", admin_login), Route("/admin/logout", logout, methods=["POST"]), Route("/admin", admin),
        Route("/auth/error", error), Route("/auth/pending", pending)]
    paths={route.path for route in routes}
    for route in extra_routes:
        if not isinstance(route, Route) or route.path in paths: raise ValueError("Conflicting HTTP route")
        paths.add(route.path)
        routes.append(route)
    @asynccontextmanager
    async def lifespan(app):
        managed = getattr(mcp_app, "lifespan", None)
        if managed is None:
            yield
        else:
            async with managed():
                yield

    return OAuthHTTPBoundary(Starlette(routes=routes, exception_handlers={Exception: unavailable}, lifespan=lifespan), core, mcp_app, allowed_origins)
