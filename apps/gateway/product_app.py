"""製品Gateway。設定と実行主体を環境単位で固定する。"""
import asyncio
from copy import deepcopy
import os
import time

from google.cloud import firestore

from functools import lru_cache

from bigquery_api import BigQueryAPI
from bigquery_connector import BigQueryConnector
from admin_console import AdminConsole
from resource_candidates import ResourceCandidates
from audit_auth import SchedulerVerifier
from audit_outbox import CloudLoggingSink, quiet_request
from credential_provider import BigQueryCredentialProvider, CredentialProvider
from fixed_catalog import product_catalog
from ga4_admin import GAAdminReader
from ga4_connector import GA4Connector
from gateway_application import GatewayApplication
from google_oidc import GoogleOIDC
from identity_core import GOOGLE_ISSUER
from oauth_store import FirestoreDocs
from runtime_credentials import RuntimeMetadataCredentials
from settings import ConfigurationError, GatewaySettings
from upstream_http import UpstreamHTTP


_UPSTREAM_URL = "http://127.0.0.1:9001/mcp"


class ProductGateway(GatewayApplication):
    def _require_completed_recovery(self, tx):
        marker = tx.get("organization", "recovery") or {}
        control = tx.get("organization", "control") or {}
        if (
            marker.get("operation_id") != self.settings.required_recovery_id
            or marker.get("database") != self.settings.firestore_database
            or marker.get("state") != "completed"
            or control.get("bootstrap_completed") is not True
        ):
            raise ConfigurationError()

    async def _initialize_state(self):
        if self.settings.required_recovery_id is not None:
            await asyncio.to_thread(self.store.atomic, self._require_completed_recovery)
            return
        # email/subは導入者が信頼したOIDC手順で確認した組を渡す。
        email, sub = self.settings.bootstrap_email, self.settings.bootstrap_sub
        verified_admin = {"iss": GOOGLE_ISSUER, "email": email, "sub": sub, "email_verified": True}
        await asyncio.to_thread(self.identity.bootstrap, verified_admin, expected_email=email, expected_sub=sub)


def create_app(settings, *, store=None, credential_provider=None, connector=None, google=None,
               audit_sink=None, scheduler_verifier=None, now=time.time, fixed_catalog=None, bigquery=None):
    if not isinstance(settings, GatewaySettings):
        raise ConfigurationError()
    settings = deepcopy(settings)
    settings.validate()
    owns_client = store is None
    if owns_client and os.environ.get("FIRESTORE_EMULATOR_HOST"):
        raise ConfigurationError()
    source = RuntimeMetadataCredentials(expected_account=settings.runtime_service_account)
    provider = credential_provider if credential_provider is not None else CredentialProvider(
        source_credentials=source, target_service_account=settings.reader_service_account,
    )
    admin_reader = GAAdminReader()
    adapter = connector if connector is not None else GA4Connector(UpstreamHTTP(_UPSTREAM_URL), admin_reader)
    oidc = google if google is not None else GoogleOIDC(
        settings.google_client_id, settings.google_client_secret, settings.public_origin,
        certificates_request=quiet_request,
    )
    sink = audit_sink if audit_sink is not None else CloudLoggingSink(
        source_credentials=source, project_id=settings.project_id, namespace=settings.namespace,
    )
    verifier = scheduler_verifier if scheduler_verifier is not None else SchedulerVerifier(
        settings.public_origin + "/internal/audit-flush", settings.scheduler_service_account,
        project_id=settings.project_id,
    )
    if owns_client:
        client = firestore.Client(project=settings.project_id, database=settings.firestore_database, credentials=source)
        store = FirestoreDocs(client, settings.namespace, product=True)
    @lru_cache(maxsize=32)
    def bq_credentials(account):
        return BigQueryCredentialProvider(source_credentials=source, target_service_account=account)

    def reconcile(row, view, publish, authorize):
        headers = {}
        source.before_request(quiet_request, "GET", "https://bigquery.googleapis.com/", headers)
        return BigQueryAPI().reconcile_view(row["source_project"], row["source_dataset"], view, publish,
                                            source.token, authorize=authorize)

    async def view_reconciler(row, view, publish, authorize):
        return await asyncio.to_thread(reconcile, row, view, publish, authorize)

    async def preview_query(config, job_id, query):
        token = await bq_credentials(config["fixed_account"]).get("bigquery")
        api = BigQueryAPI()
        ref = {"project": config["execution_project"], "location": config["location"],
               "job_id": job_id, "maximum_bytes_billed": config["maximum_bytes_billed"]}
        size = await asyncio.to_thread(api.estimate, ref, query["sql"], token, query["bindings"])
        await asyncio.to_thread(api.submit, ref, query["sql"], token, parameters=query["bindings"])
        page = await asyncio.to_thread(api.results, ref, token)
        return {"estimated_bytes": size, "complete": page.get("jobComplete") is True,
                "schema": page.get("schema", {}), "rows": page.get("rows", [])[:10]}

    if bigquery is None and settings.connection_profiles:
        bigquery = BigQueryConnector(store, bq_credentials, now=now)
    if fixed_catalog is None and settings.mcp_profile == "fixed":
        fixed_catalog = product_catalog(store, adapter, provider, bigquery)
    return ProductGateway(settings, store, provider, adapter, oidc, sink, verifier, now,
                          owns_client=owns_client, fixed_catalog=fixed_catalog, admin_console=AdminConsole(), bigquery=bigquery,
                          connection_profiles=settings.connection_profiles, view_reconciler=view_reconciler, query_previewer=preview_query,
                          candidate_reader=ResourceCandidates(provider, admin_reader).page,
                          reporting_names=admin_reader.reporting_names)
