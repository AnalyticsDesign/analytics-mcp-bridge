"""OAuth・管理HTTP・MCPを組み立てる共有ASGIアプリケーション。"""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from copy import deepcopy
import re
import time

from starlette.responses import JSONResponse
from starlette.routing import Route

from admin_http import admin_routes
from audit_auth import audit_routes
from audit_maintenance import AuditMaintenance
from audit_outbox import AuditOutbox
from definition_store import DefinitionStore
from gateway_mcp import create_gateway_mcp_app
from identity_core import IdentityCore
from mutation_executor import MutationExecutor
from oauth_core import OAuthCore
from oauth_http import create_oauth_app
from operation_store import OperationStore


class RuntimeStartupError(Exception):
    def __init__(self):
        super().__init__("runtime_startup_unavailable")


class _ManagedGateway:
    def __init__(self, runtime):
        self.runtime = runtime

    def lifespan(self):
        return self.runtime._startup_lifespan()

    async def __call__(self, scope, receive, send):
        if not self.runtime.ready:
            return await JSONResponse({"error": "UPSTREAM_UNAVAILABLE"}, status_code=503)(scope, receive, send)
        return await self.runtime.gateway(scope, receive, send)


class _StartupConnector:
    def __init__(self, runtime, connector):
        self.runtime, self.connector = runtime, connector

    async def ready(self, credential, deadline):
        bound = self.runtime._startup_deadline
        return await self.connector.ready(credential, min(deadline, bound) if bound is not None else deadline)

    async def execute(self, *args, **kwargs):
        return await self.connector.execute(*args, **kwargs)


class GatewayApplication:
    def __init__(self, settings, store, provider, connector, google, sink, verifier, now, *, owns_client=False, public_resource_labels=None, server_name='GA4 Bridge', admin_console=None, candidate_reader=None, reporting_names=None, bigquery=None, connection_profiles=None, view_reconciler=None, query_previewer=None, fixed_catalog=None):
        self.settings, self.store, self.provider, self.connector = settings, store, provider, connector
        self._reporting_names = reporting_names
        self.now, self._owns_client = now, owns_client
        self.ready, self._startup_deadline = False, None
        self.core = OAuthCore(store, settings.public_origin, now=now)
        self.identity = IdentityCore(store, settings.public_origin, now=now)
        self.definitions = DefinitionStore(now=now)
        self.operations = OperationStore(self.core, self.definitions, now=now, fixed_catalog=fixed_catalog)
        self.executor = MutationExecutor(self.identity, now=now)
        self.gateway = create_gateway_mcp_app(_StartupConnector(self, connector), self.operations, provider, server_name=server_name,
            ga4_enabled=lambda: store.atomic(self.operations.ga4_enabled), bigquery=bigquery,
            fixed_profile_user_ids=getattr(settings, 'fixed_profile_user_ids', None))
        self.maintenance = AuditMaintenance(self.operations, AuditOutbox(store, sink, now=now))
        async def health(request):
            return JSONResponse({"ready": self.ready}, status_code=200 if self.ready else 503)
        routes = [Route("/health", health),
                  *admin_routes(self.executor, self.definitions, resource_reader=self._resource_reader, candidate_reader=candidate_reader, connection_profiles=connection_profiles, view_reconciler=view_reconciler, query_previewer=query_previewer,
                                preview_reader=self._preview_metadata if admin_console is not None else None),
                  *audit_routes(self.maintenance, verifier)]
        if admin_console is not None:
            routes.extend(admin_console.routes())
        resource_reader = self.operations.published_resources if public_resource_labels is None else None
        self.http_app = create_oauth_app(self.core, self.identity, google, mcp_app=_ManagedGateway(self),
            registration_templates=deepcopy(settings.registration_templates),
            registration_profiles=settings.registration_profiles,
            public_resource_labels=public_resource_labels, public_resource_reader=resource_reader, extra_routes=routes,
            admin_renderer=admin_console.render if admin_console is not None else None)

    async def __call__(self, scope, receive, send):
        await self.http_app(scope, receive, send)

    async def _initialize_state(self):
        return None

    async def _after_manifest(self, state):
        return None

    def _startup_seconds(self):
        return 120

    @asynccontextmanager
    async def lifespan(self):
        starlette = self.http_app.router
        async with starlette.router.lifespan_context(starlette):
            yield

    async def _display(self, property_id, deadline):
        if not isinstance(property_id, str) or not re.fullmatch(r"[1-9][0-9]{0,29}", property_id):
            raise RuntimeStartupError()
        async with asyncio.timeout(max(0, deadline - time.monotonic())):
            credential = await self.provider.get("ga4-main")
            if not isinstance(credential, str) or not credential:
                raise RuntimeStartupError()
            result = await self.connector.execute("ga4_get_property", {"property_id": property_id}, credential, deadline)
        if (not isinstance(result, dict) or result.get("status") != "ok" or result.get("data", {}).get("property_id") != property_id):
            raise RuntimeStartupError()
        details = result["data"].get("property", {})
        if details.get("name") != "properties/" + property_id:
            raise RuntimeStartupError()
        display = details.get("display_name")
        if not isinstance(display, str) or not 1 <= len(display) <= 200:
            raise RuntimeStartupError()
        return display

    async def _preview_metadata(self, property_id):
        deadline = time.monotonic() + 10
        async with asyncio.timeout(10):
            credential = await self.provider.get("ga4-main")
            calls = [self.connector.execute(
                "ga4_get_custom_definitions", {"property_id": property_id}, credential, deadline,
            )]
            if self._reporting_names is not None:
                calls.append(self._reporting_names(property_id, credential, deadline))
            results = await asyncio.gather(*calls, return_exceptions=True)
        result = results[0]
        data = result.get("data") if isinstance(result, dict) and result.get("status") in {"ok", "partial"} else None
        full = results[1] if len(results) > 1 and isinstance(results[1], dict) else None
        if data is not None and data.get("property_id") == property_id:
            return {**data, "full_reporting_names": full}
        if full is None:
            return None
        return {"full_reporting_names": full, "sources": [], "reporting_dimensions": [],
                "reporting_metrics": [], "registered_dimensions": [], "registered_metrics": []}

    async def _resource_reader(self, property_id):
        return await self._display(property_id, time.monotonic() + 120)

    @asynccontextmanager
    async def _startup_lifespan(self):
        self.ready = False
        self._startup_deadline = time.monotonic() + self._startup_seconds()
        try:
            async with AsyncExitStack() as stack:
                failed = False
                try:
                    async with asyncio.timeout(max(0, self._startup_deadline - time.monotonic())):
                        state = await self._initialize_state()
                        await stack.enter_async_context(self.gateway.lifespan())
                        await self._after_manifest(state)
                except Exception:
                    failed = True
                if failed:
                    # 固定起動失敗をSDK TaskGroupへthrowせず、通常shutdownしてから返す。
                    try:
                        await stack.aclose()
                    except Exception:
                        pass
                    raise RuntimeStartupError()
                self.ready = True
                try:
                    yield
                finally:
                    self.ready = False
        finally:
            self._startup_deadline = None
            if self._owns_client:
                self.store.client.close()
