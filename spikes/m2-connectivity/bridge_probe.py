"""M2専用の境界試作。OAuth/監査/UIを実装した製品gatewayではない。"""
import asyncio
from contextvars import ContextVar
import json
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx2
from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from mcp import Client, types
from mcp.client.streamable_http import streamable_http_client
from mcp.server.lowlevel import Server
from mcp.shared.exceptions import MCPError
from starlette.responses import JSONResponse

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = {tool["name"]: tool for tool in json.loads((ROOT / "schemas/mcp-tools.json").read_text())["tools"]}
PROBE_TOOLS = ("bridge_list_resources", "ga4_run_report", "bridge_get_context")
_actor_token = ContextVar("probe_actor_token", default=None)

class AccessDenied(Exception):
    """認可拒否。tokenやproperty等の値を例外文へ含めない。"""
    def __init__(self, code): self.code = code; super().__init__(code)

def result(data=None, *, status="ok", error=None):
    payload = {"contract_version": "1.0", "request_id": str(uuid4()), "status": status, "warnings": []}
    if error is None: payload["data"] = data
    else:
        payload["status"] = "error"
        payload["error"] = {"code": error, "message": "Operation could not be completed.", "retryable": error in {"UPSTREAM_UNAVAILABLE", "STORE_UNAVAILABLE", "DEADLINE_EXCEEDED"}}
    return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(payload))],
        structured_content=payload, is_error=error is not None)

class AuthBoundary:
    def __init__(self, app, store): self.app, self.store = app, store
    async def __call__(self, scope, receive, send):
        if scope["type"] != "http": return await self.app(scope, receive, send)
        authorization = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        pieces = authorization.split()
        if len(pieces) != 2 or pieces[0].lower() != "bearer":
            return await JSONResponse({"error": "UNAUTHENTICATED"}, status_code=401)(scope, receive, send)
        token = pieces[1]
        try: await asyncio.to_thread(self.store.authorize, token)
        except AccessDenied:
            return await JSONResponse({"error": "USER_NOT_ALLOWED"}, status_code=403)(scope, receive, send)
        except Exception:
            return await JSONResponse({"error": "STORE_UNAVAILABLE"}, status_code=503)(scope, receive, send)
        marker = _actor_token.set(token)
        try: await self.app(scope, receive, send)
        finally: _actor_token.reset(marker)

def create_probe_app(upstream_url, credential_provider, access_store):
    """入口の資格情報を一切中継せず、固定GA資格情報で別HTTP接続を作る。"""
    parsed = urlsplit(upstream_url)
    if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.username or parsed.password
            or parsed.path != "/mcp" or parsed.query or parsed.fragment):
        raise ValueError("The upstream must be a fixed loopback MCP endpoint")

    async def list_tools(ctx=None, params=None):
        tools = [types.Tool(name=name, description=MANIFEST[name]["description"],
            input_schema=MANIFEST[name]["inputSchema"],
            annotations=types.ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True))
            for name in PROBE_TOOLS]
        return types.ListToolsResult(tools=tools)

    async def call_tool(ctx, params):
        name, arguments = params.name, params.arguments or {}
        if name not in PROBE_TOOLS:
            raise MCPError(-32602, "Tool is not published")
        try:
            Draft202012Validator(MANIFEST[name]["inputSchema"], format_checker=FormatChecker()).validate(arguments)
        except ValidationError:
            raise MCPError(-32602, "Invalid arguments") from None
        property_id = arguments.get("property_id")
        try: await asyncio.to_thread(access_store.authorize, _actor_token.get(), property_id)
        except AccessDenied: return result(error="RESOURCE_NOT_ALLOWED")
        except Exception: return result(error="STORE_UNAVAILABLE")
        if name == "bridge_list_resources":
            try:
                properties = await asyncio.to_thread(access_store.resources)
                return result({"resources": [{"connector_id": "ga4-main", "kind": "ga4_property", "external_id": "properties/" + p,
                    "property_id": p, "display_name": "Fixture " + p} for p in properties]})
            except Exception:
                return result(error="STORE_UNAVAILABLE")
        if name == "bridge_get_context":
            return result({"property_id": property_id, "company": None, "property": None}, status="not_configured")
        try:
            async with asyncio.timeout(120):
                ga_token = await credential_provider()
                if not isinstance(ga_token, str) or not ga_token:
                    return result(error="UPSTREAM_UNAUTHENTICATED")
                # 受信headers/_meta/session/SDK auth contextを引き継がない。cacheも要求間で共有しない。
                async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + ga_token}, trust_env=False,
                    follow_redirects=False, timeout=httpx2.Timeout(45, connect=5)) as http:
                    transport = streamable_http_client(upstream_url, http_client=http, max_sse_event_size=2 * 1024 * 1024)
                    async with Client(transport, cache=None, read_timeout_seconds=45) as upstream:
                        upstream_result = await upstream.call_tool("run_report", {**arguments,
                            "limit": arguments.get("limit", 1000), "return_property_quota": True})
                if upstream_result.is_error: return result(error="UPSTREAM_UNAVAILABLE")
                report = upstream_result.structured_content
                if report is None:
                    report = json.loads(next(c.text for c in upstream_result.content if c.type == "text"))
                rows = report.get("rows", [])
                total = report.get("row_count")
                offset = arguments.get("offset", 0)
                return result({"property_id": property_id, "report": report,
                    "page": {"offset": offset, "returned_rows": len(rows), "total_rows": total,
                        "has_more": offset + len(rows) < total if total is not None else len(rows) >= arguments.get("limit", 1000)}})
        except TimeoutError: return result(error="DEADLINE_EXCEEDED")
        except Exception:
            # 公式MCPの自由文例外/GA応答をログや利用者へ流さない。
            return result(error="UPSTREAM_UNAVAILABLE")

    server = Server(name="GA4 Bridge M2 Probe", on_list_tools=list_tools, on_call_tool=call_tool)
    return AuthBoundary(server.streamable_http_app(host="127.0.0.1", stateless_http=True,
        max_request_body_size=1024 * 1024), access_store)
