"""Authenticated product MCP calls use real catalog, validator, job ledger, and REST adapter."""
from types import SimpleNamespace
from uuid import uuid4

import pytest
import requests

from bigquery_api import BigQueryAPI
from bigquery_connector import BigQueryConnector
from bigquery_queries import SavedQueries
from conftest import running
from test_gateway_mcp import client
from test_operation_store import setup
from test_product_gateway import CONFIG, ENV
from product_fixtures import ConnectorFixture, CredentialFixture, SchedulerFixture, SinkFixture
from tool_contracts import ToolFailure


VIEW = "source-project.published.sales"
SQL = f"SELECT COUNT(*) FROM `{VIEW}`"
SCOPE = {"connection_id": "sales"}
CFG = {"kind": "bigquery", "enabled": True, "acl_state": "verified", "scope_revision": 1,
       "execution_project": "billing-project", "location": "asia-northeast1", "maximum_bytes_billed": 1024,
       "published_views": [VIEW], "free_account": "free", "fixed_account": "fixed"}
SEARCH = "bridge_search_operations"
RUN = "bridge_run_operation"
READ = "bridge_get_result"
TYPES = {"a": "INT64", "price": "FLOAT64", "label": "STRING", "include_tax": "BOOL", "day": "DATE"}
VALUES = {"a": 5, "price": 2.75, "label": "Cafe", "include_tax": False, "day": "2024-02-29"}


class BigQueryREST:
    def __init__(self):
        self.jobs = {}
        self.submissions = []
        self.pages = []
        self.estimated_bytes = 100
        self.drop_response = False
        self.after_estimate = None
        self.after_page = None
        self.ready = True

    def __call__(self, method, url, *, headers, **options):
        def reply(value, code=200):
            return SimpleNamespace(status_code=code, json=lambda: value)

        assert "/projects/billing-project/" in url
        token = headers["Authorization"]
        if method == "POST":
            job = options["json"]
            cfg = job["configuration"]
            assert cfg["query"]["maximumBytesBilled"] == "1024"
            if cfg.get("dryRun"):
                assert token == "Bearer fixed"
                if self.after_estimate:
                    self.after_estimate()
                return reply({"statistics": {"query": {"statementType": "SELECT",
                                                      "totalBytesProcessed": str(self.estimated_bytes)}}})
            job_id = job["jobReference"]["jobId"]
            self.submissions.append((job_id, token))
            if job_id in self.jobs:
                return reply({}, 409)
            self.jobs[job_id] = job
            if self.drop_response:
                self.drop_response = False
                raise requests.ConnectionError("fixture lost response after acceptance")
            return reply(job)
        job = self.jobs[url.rsplit("/", 1)[1]]
        if "/jobs/" in url:
            return reply(job)
        self.pages.append((token, options["params"]))
        if self.after_page:
            self.after_page()
        if not self.ready:
            return reply({"jobComplete": False})
        second = options["params"].get("pageToken") == "next"
        return reply({"jobComplete": True, "schema": {"fields": [{"name": "n", "type": "INTEGER"}]},
                      "rows": [{"f": [{"v": "2" if second else "1"}]}], **({} if second else {"pageToken": "next"})})


def publish(store, revision=0, key="sales-total", *, published=True):
    data = {"description": "Monthly sales", "sql": "SELECT @a FROM `private-project.warehouse.sales`",
            "parameters": TYPES}
    row = store.atomic(lambda tx: SavedQueries.draft(tx, "sales", key, revision, data))
    if published:
        store.atomic(lambda tx: SavedQueries.publish(tx, "sales", key, revision + 1, row["draft_version"]))
    return row["draft_version"]


@pytest.fixture
def bq():
    from product_app import create_app
    from settings import GatewaySettings

    store, _, _, clock, tokens = setup()
    for cid in ("sales", "other"):
        store.atomic(lambda tx: tx.put("connections", cid, CFG))
    version = publish(store)
    publish(store, key="draft", published=False)
    rest = BigQueryREST()

    class Credentials:
        def __init__(self, account):
            self.account = account

        async def get(self, service):
            assert service == "bigquery" and self.account in {"fixed", "free"}
            return self.account

    adapter = BigQueryConnector(store, Credentials, BigQueryAPI(rest), now=clock)

    def build(profile):
        settings = GatewaySettings.from_dict({**CONFIG, "mcp_profile": profile}, environ=ENV)
        return create_app(settings, store=store, now=clock, credential_provider=CredentialFixture(),
                          connector=ConnectorFixture(), bigquery=adapter, google=SimpleNamespace(),
                          audit_sink=SinkFixture(), scheduler_verifier=SchedulerFixture())

    return SimpleNamespace(store=store, version=version, rest=rest, adapter=adapter, build=build, clock=clock,
                           tokens={"alice": tokens[0], "bob": tokens[1]})


async def call(session, tool, args):
    result = await session.call_tool(tool, args)
    assert not result.is_error, result.content
    return result.structured_content


async def denied(session, tool, args, code):
    result = await session.call_tool(tool, args)
    assert result.is_error and code in result.content[0].text, result.content


def saved_args(bq, key="saved"):
    return {**SCOPE, "operation_key": "query.sales-total", "version": bq.version,
            "arguments": VALUES, "request_key": key}


async def test_discover_submit_and_read_pages_across_profiles(bq):
    async with (running(bq.build("legacy")) as old_url, running(bq.build("fixed")) as new_url,
                client(old_url, bq) as old, client(new_url, bq) as new, client(new_url, bq, user="bob") as bob):
        operations = {op["operation_key"]: op for op in (await call(new, SEARCH, SCOPE))["operations"]}
        saved = operations["query.sales-total"]
        assert saved["version"] == bq.version and saved["example"].keys() == TYPES.keys()
        assert "query.draft" not in operations and "private-project" not in str(operations)
        assert saved["arguments_schema"]["properties"]["day"]["format"] == "date"
        assert set(saved["arguments_schema"]["required"]) == TYPES.keys()
        await denied(new, RUN, {**saved_args(bq), "arguments": {**VALUES, "a": True}}, "INVALID_ARGUMENT")
        await denied(new, RUN, {**saved_args(bq), "arguments": {**VALUES, "day": "2023-02-29"}}, "INVALID_ARGUMENT")
        assert not bq.rest.jobs
        ref = (await call(new, RUN, saved_args(bq)))["result_ref"]
        replay = await call(new, RUN, saved_args(bq))
        assert replay["result_ref"] == ref and len(bq.rest.submissions) == 1
        job_id, token = bq.rest.submissions[0]
        assert token == "Bearer fixed"
        bindings = bq.rest.jobs[job_id]["configuration"]["query"]["queryParameters"]
        assert {item["name"]: item["parameterType"]["type"] for item in bindings} == TYPES
        bq.rest.ready = False
        pending = await call(new, READ, {**SCOPE, "result_ref": ref})
        assert pending["status"] == "pending" and pending["data"]["rows"] == []
        bq.rest.ready = True
        page = await call(new, READ, {**SCOPE, "result_ref": ref, "limit": 1})
        second = await call(old, "bigquery_results", {**SCOPE, "operation_id": ref,
                                                      "page_token": page["next_cursor"], "page_size": 1})
        assert page["data"]["rows"][0]["f"][0]["v"] == "1"
        assert second["data"]["rows"][0]["f"][0]["v"] == "2"
        assert second["data"]["schema"] == page["data"]["schema"] and second["data"]["next_page_token"] is None
        assert bq.rest.pages[-1][0] == "Bearer fixed"
        # Legacy clients can use any canonical UUID, including an earlier RPC receipt.
        free_op = second['request_id']
        await call(old, "bigquery_submit", {**SCOPE, "operation_id": free_op, "sql": SQL})
        free_page = await call(new, READ, {**SCOPE, "result_ref": free_op, "limit": 1})
        assert free_page["next_cursor"] == "next"
        assert bq.rest.pages[-1][0] == "Bearer free" and bq.rest.pages[-1][1]["maxResults"] == 1
        for lookup_ref in (ref, free_op):
            await denied(bob, READ, {**SCOPE, "result_ref": lookup_ref}, "RESOURCE_NOT_ALLOWED")
            await denied(new, READ, {"connection_id": "other", "result_ref": lookup_ref}, "RESOURCE_NOT_ALLOWED")
        for sql, code in [("SELECT * FROM `private-project.warehouse.sales`", "RESOURCE_NOT_ALLOWED"),
                          ("DELETE FROM `source-project.published.sales`", "INVALID_ARGUMENT")]:
            await denied(new, RUN, {**SCOPE, "operation_key": "sql.submit", "version": "1",
                                    "request_key": str(uuid4()), "arguments": {"sql": sql}}, code)
        assert len(bq.rest.jobs) == 2
        publish(bq.store, 2)
        await denied(new, RUN, saved_args(bq), "VERSION_UNAVAILABLE")
        await denied(old, "bigquery_results", {**SCOPE, "operation_id": ref}, "RESOURCE_NOT_ALLOWED")
        bq.store.atomic(lambda tx: tx.put("connections", "sales", {**CFG, "acl_state": "pending"}))
        await denied(new, READ, {**SCOPE, "result_ref": free_op}, "RESOURCE_NOT_ALLOWED")
        await denied(new, SEARCH, SCOPE, "RESOURCE_NOT_ALLOWED")


async def test_lost_submit_response_reuses_upstream_job_and_old_reader_enforces_expiry(bq):
    async with (running(bq.build("fixed")) as new_url, running(bq.build("legacy")) as old_url,
                client(new_url, bq) as new, client(old_url, bq) as old):
        args = {**SCOPE, "operation_key": "sql.submit", "version": "1", "request_key": "lost", "arguments": {"sql": SQL}}
        bq.rest.drop_response = True
        await denied(new, RUN, args, "UPSTREAM_UNAVAILABLE")
        bq.clock.value += 151
        ref = (await call(new, RUN, args))["result_ref"]
        assert len(bq.rest.jobs) == 1 and bq.rest.submissions == [bq.rest.submissions[0]] * 2
        assert (await call(old, "bigquery_results", {**SCOPE, "operation_id": ref}))["data"]["complete"]
        from datetime import datetime, timezone
        root = bq.store.atomic(lambda tx: tx.get("operations", ref))
        bq.store.atomic(lambda tx: tx.put("operations", ref, {**root, "expires_at": datetime.fromtimestamp(bq.clock(), timezone.utc)}))
        await denied(old, "bigquery_results", {**SCOPE, "operation_id": ref}, "RESOURCE_NOT_ALLOWED")
        await denied(new, READ, {**SCOPE, "result_ref": ref}, "RESOURCE_NOT_ALLOWED")


async def test_budget_and_publication_race_before_submission(bq):
    async with running(bq.build("fixed")) as url, client(url, bq) as session:
        bq.rest.estimated_bytes = 1025
        await denied(session, RUN, saved_args(bq, "budget"), "UPSTREAM_INVALID_ARGUMENT")
        bq.rest.estimated_bytes = 1024
        bq.rest.after_estimate = lambda: publish(bq.store, 2)
        await denied(session, RUN, saved_args(bq, "replaced"), "RESOURCE_NOT_ALLOWED")
        assert not bq.rest.submissions
        with pytest.raises(ToolFailure, match="VERSION_UNAVAILABLE"):
            bq.adapter.jobs.reserve_saved("reader0", "sales", str(uuid4()), "sales-total", VALUES,
                                          expected_version=bq.version)


async def test_acl_change_during_result_read_and_replay(bq):
    async with running(bq.build("fixed")) as url, client(url, bq) as session:
        args = {**SCOPE, "operation_key": "sql.submit", "version": "1",
                "request_key": "before-acl-change", "arguments": {"sql": SQL}}
        ref = (await call(session, RUN, args))["result_ref"]
        def freeze():
            bq.store.atomic(lambda tx: tx.put("connections", "sales", {**CFG, "acl_state": "pending"}))
        bq.rest.after_page = freeze
        await denied(session, READ, {**SCOPE, "result_ref": ref}, "RESOURCE_NOT_ALLOWED")
        bq.store.atomic(lambda tx: tx.put("connections", "sales", {**CFG, "scope_revision": 2}))
        await denied(session, RUN, args, "RESOURCE_NOT_ALLOWED")
        await denied(session, READ, {**SCOPE, "result_ref": ref}, "RESOURCE_NOT_ALLOWED")
        assert len(bq.rest.jobs) == 1


async def test_quota_recovery_reuses_the_same_upstream_job(bq):
    request = bq.adapter.api.request
    rejected_ids = []
    def reject_once(method, url, **options):
        job = options.get("json", {})
        if method == "POST" and "jobId" in job.get("jobReference", {}) and not rejected_ids:
            rejected_ids.append(job["jobReference"]["jobId"])
            return SimpleNamespace(status_code=429)
        return request(method, url, **options)
    bq.adapter.api.request = reject_once
    async with running(bq.build("fixed")) as url, client(url, bq) as fixed:
        args = saved_args(bq)
        await denied(fixed, RUN, args, "UPSTREAM_QUOTA_EXCEEDED")
        ref = (await call(fixed, RUN, args))["result_ref"]
        assert list(bq.rest.jobs) == rejected_ids
        assert (await call(fixed, READ, {**SCOPE, "result_ref": ref}))["status"] == "complete"


def test_keyed_resolution_and_cursor_reads_stay_bounded():
    from itertools import islice

    from bigquery_queries import _key
    from fixed_bigquery import bigquery_operations
    from oauth_support import MemoryDocs

    docs = MemoryDocs()
    provider = bigquery_operations(None)
    saved = {}

    def seed(tx):
        tx.put("connections", "sales", CFG)
        for index in range(125):
            qid = f"report-{index}"
            draft = SavedQueries.draft(tx, "sales", qid, 0, {"description": qid, "sql": "SELECT 1", "parameters": {}})
            version = draft["draft_version"]
            SavedQueries.publish(tx, "sales", qid, 1, version)
            saved[qid] = version
    docs.atomic(seed)

    reads = []
    scans = []

    def lookup(count=None, *, inspect_catalog=None, **options):
        reads.clear()
        scans.clear()
        def inspect(tx):
            class Counted:
                def get(self, bucket, doc_id):
                    reads.append((bucket, doc_id))
                    return tx.get(bucket, doc_id)

                def scan(self, bucket, **kwargs):
                    rows = tx.scan(bucket, **kwargs)
                    scans.append((bucket, kwargs["after"], len(rows)))
                    return rows
            if inspect_catalog is not None:
                return inspect_catalog(Counted())
            return list(islice(provider(Counted(), "sales", **options), count))
        return docs.atomic(inspect)

    qid = "report-99"
    assert [(op.key, op.version) for op in lookup(key="query." + qid)] == [("query." + qid, saved[qid])]
    assert scans == [] and reads == [("connections", "sales"), ("bq_queries", _key("sales", qid)),
                                      ("bq_query_versions", saved[qid])]
    for key, expected in [("sql.submit", ["sql.submit"]), ("resources.search", []), ("query.!", []), ("query.", [])]:
        assert [op.key for op in lookup(key=key)] == expected
        assert scans == [] and reads == [("connections", "sales")]
    assert lookup(key="query.missing") == []
    assert scans == [] and reads == [("connections", "sales"), ("bq_queries", _key("sales", "missing"))]

    ordered = sorted(saved, key=lambda qid: _key("sales", qid))
    cursor = _key("sales", ordered[40])
    page = lookup(count=4, after=cursor, page_size=3)
    assert [op.key for op in page] == ["sql.submit", *["query." + qid for qid in ordered[41:44]]]
    assert scans == [("bq_queries", cursor, 3)]
    assert reads == [("connections", "sales"), *[("bq_query_versions", saved[qid]) for qid in ordered[41:44]]]

    from fixed_catalog import product_catalog
    catalog = product_catalog(docs, None, None, object())
    assert lookup(inspect_catalog=lambda tx: catalog.resolve(tx, "sales", "sql.submit", "1")).key == "sql.submit"
    assert not scans and {bucket for bucket, _ in reads} == {"connections"}
    actual = lookup(inspect_catalog=lambda tx: catalog.resolve(tx, "sales", "query." + qid, saved[qid]))
    assert actual.version == saved[qid] and not scans
    assert {key for bucket, key in reads if bucket == "bq_queries"} == {_key("sales", qid)}
    assert [key for bucket, key in reads if bucket == "bq_query_versions"] == [saved[qid]]


async def test_catalog_pages_resume_at_saved_query_index(bq):
    for key in ('east', 'west', 'north'):
        publish(bq.store, key=key)
    async with running(bq.build("fixed")) as url, client(url, bq) as fixed:
        async def pages(**args):
            cursor = {}
            keys = []
            while True:
                page = await call(fixed, SEARCH, {**SCOPE, **args, **cursor, "limit": 1})
                keys.extend(op["operation_key"] for op in page["operations"])
                if not page["next_cursor"]:
                    return keys
                assert cursor.get("cursor") != page["next_cursor"] and len(keys) <= 8
                cursor = {"cursor": page["next_cursor"]}
        saved = {"query." + key for key in ("east", "west", "north", "sales-total")}
        all_keys = await pages()
        assert len(all_keys) == 8
        assert set(all_keys) == saved | {"sql.submit", "list_resources", "resources.search", "semantic_context.get"}
        assert set(await pages(query="Monthly")) == saved


def semantic_run(target=None, *, cid="sales"):
    return {"connection_id": cid, "operation_key": "semantic_context.get", "version": "1",
            "arguments": {"target": target} if target else {}}


async def test_semantic_view_grain_period_and_ratio_via_fixed_mcp(bq):
    from collections import defaultdict
    from definition_store import DefinitionStore
    from test_definition_store import imported, published

    definitions = (DefinitionStore(now=bq.clock), bq.store)
    target = {"kind": "bigquery_view", "external_id": VIEW}
    period = {"start": "2026-10-01", "end": "2026-10-31"}
    doc = {"schema_version": "2.0", "scope": "resource", **SCOPE, "target": target,
           "grain": "注文の明細1行", "keys": ["order_id", "line_id"], "dimensions": ["product_id"],
           "date_field": "order_date", "metrics": [
               {"id": "product_sales", "meaning": "明細の税抜金額", "field": "line_amount", "aggregation": "sum",
                "unit": "JPY", "effective_period": period}]}
    draft = imported(definitions, doc)

    async with running(bq.build("fixed")) as url, client(url, bq) as session:
        connections = (await call(session, "bridge_list_connections", {}))["connections"]
        assert "sales" in {c["connection_id"] for c in connections}
        operations = (await call(session, SEARCH, {**SCOPE, "query": "集計方法"}))["operations"]
        assert [(op["operation_key"], op["version"], op["mode"]) for op in operations] == [
            ("semantic_context.get", "1", "inline")]
        resources = (await call(session, RUN, {**SCOPE, "operation_key": "list_resources",
                                              "version": "1", "arguments": {}}))["data"]["resources"]
        assert any(row["external_id"] == target["external_id"] for row in resources)
        empty = await call(session, RUN, semantic_run(target))
        assert empty["status"] == "complete" and empty["data"] == {
            "context_status": "not_configured", "company": None, "connection": None, "resource": None}
        assert set(empty["warnings"]) == {"COMPANY_NOT_CONFIGURED", "CONNECTION_NOT_CONFIGURED",
                                          "RESOURCE_NOT_CONFIGURED"}
        assert draft["version_id"] not in str(empty)
        assert "resource" not in (await call(session, RUN, semantic_run()))["data"]
        published(definitions, draft)
        context = await call(session, RUN, semantic_run(target))
        assert context["data"]["context_status"] == "ok" and context["data"]["resource"]["version_id"] == draft["version_id"]
        details = context["data"]["resource"]["document"]
        rows = [
            {"order_id": 1, "line_id": 1, "product_id": "A", "order_date": "2026-10-31", "line_amount": 600, "order_amount": 1000},
            {"order_id": 1, "line_id": 2, "product_id": "B", "order_date": "2026-10-31", "line_amount": 400, "order_amount": 1000},
            {"order_id": 2, "line_id": 1, "product_id": "A", "order_date": "2026-11-01", "line_amount": 500, "order_amount": 500},
        ]
        metric = details["metrics"][0]
        assert metric["aggregation"] == "sum"
        totals = defaultdict(int)
        for row in rows:
            if metric["effective_period"]["start"] <= row[details["date_field"]] <= metric["effective_period"]["end"]:
                totals[row[details["dimensions"][0]]] += row[metric["field"]]
        assert totals == {"A": 600, "B": 400} and sum(totals.values()) == 1000
        other = await call(session, RUN, semantic_run(target, cid="other"))
        assert other["data"]["resource"] is None

        daily_view = VIEW + "_daily"
        bq.store.atomic(lambda tx: tx.put("connections", "sales", {**CFG, "published_views": [VIEW, daily_view]}))
        daily = {**doc, "grain": "集計日1日", "keys": ["order_date"], "dimensions": [],
                 "target": {**target, "external_id": daily_view}, "metrics": [
                     {"id": "aov", "meaning": "期間平均注文単価", "aggregation": "ratio_of_sums",
                      "numerator": "sales", "denominator": "orders", "unit": "JPY", "effective_period": period}]}
        published(definitions, imported(definitions, daily))
        context = await call(session, RUN, semantic_run(daily["target"]))
        metric = context["data"]["resource"]["document"]["metrics"][0]
        assert metric["aggregation"] == "ratio_of_sums"
        days = [{"sales": 100, "orders": 1}, {"sales": 900, "orders": 3}]
        assert sum(d[metric["numerator"]] for d in days) / sum(d[metric["denominator"]] for d in days) == 250
        await denied(session, RUN, {**semantic_run(), "arguments": {"extra": 1}}, "INVALID_ARGUMENT")
        bq.store.atomic(lambda tx: tx.put("connections", "sales", {**CFG, "acl_state": "pending"}))
        await denied(session, RUN, semantic_run(target), "RESOURCE_NOT_ALLOWED")
        assert not bq.rest.jobs


async def test_semantic_saved_query_requires_current_catalog_version(bq):
    from definition_store import DefinitionStore
    from test_definition_store import imported, published

    definitions = (DefinitionStore(now=bq.clock), bq.store)
    async with running(bq.build("fixed")) as url, client(url, bq) as session:
        async def discover():
            return (await call(session, SEARCH, {**SCOPE, "query": "query.sales-total"}))["operations"][0]
        op = await discover()
        target = {"kind": "bigquery_query", "external_id": op["operation_key"].removeprefix("query."),
                  "version": op["version"]}
        doc = {"schema_version": "2.0", "scope": "resource", **SCOPE, "target": target, "grain": "集計1行",
               "keys": [], "parameters": TYPES, "metrics": []}
        published(definitions, imported(definitions, doc))
        first = await call(session, RUN, semantic_run(target))
        assert first["data"]["resource"]["document"] == doc
        publish(bq.store, revision=2)
        await denied(session, RUN, semantic_run(target), "VERSION_UNAVAILABLE")
        current = await discover()
        assert current["version"] != target["version"]
        changed = await call(session, RUN, semantic_run({**target, "version": current["version"]}))
        assert "QUERY_VERSION_MISMATCH" in changed["warnings"]
        assert changed["data"]["resource"] is None and changed["data"]["context_status"] == "not_configured"
        assert op["version"] not in str(changed)
        assert not bq.rest.jobs


async def test_semantic_composed_result_size_limit_is_atomic(bq, monkeypatch):
    from definition_store import DefinitionStore
    from test_definition_store import imported, published
    from test_gateway_mcp import company

    definitions = (DefinitionStore(now=bq.clock), bq.store)
    doc = company("Synthetic company")["document"]
    doc["company"]["business_context"] = "PRIVATE_MARKER " * 240
    published(definitions, imported(definitions, doc))
    # Exercise the same serialized MCP size gate with a smaller fixture payload.
    monkeypatch.setattr("gateway_mcp.MAX_RESULT_BYTES", 6000)
    async with running(bq.build("fixed")) as url, client(url, bq) as session:
        response = await session.call_tool(RUN, semantic_run())
        assert response.is_error and "RESULT_TOO_LARGE" in response.content[0].text
        assert response.structured_content is None and "PRIVATE_MARKER" not in response.content[0].text
        runs = [row for (bucket, _), row in bq.store.docs.items()
                if bucket == "operations" and row.get("operation_key") == "semantic_context.get"]
        assert runs and all(not row.get("result_ref") and not row.get("has_result") for row in runs)
        assert not bq.rest.jobs
