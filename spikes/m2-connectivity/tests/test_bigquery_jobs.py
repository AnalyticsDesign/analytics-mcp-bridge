from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from oauth_support import MemoryDocs
from tool_contracts import ToolFailure


def test_retries_share_one_job_and_policy_changes_deny_old_results():
    from bigquery_jobs import BigQueryJobs
    store = MemoryDocs()
    config = dict(kind="bigquery", enabled=True, acl_state="verified", scope_revision=1,
                  execution_project="execution-project", location="asia-northeast1",
                  maximum_bytes_billed=10485760, published_views=["example-project.published.sales"])
    store.atomic(lambda tx: tx.put("connections", "sales", config))
    registry = BigQueryJobs(store)
    with pytest.raises(ToolFailure):
        registry.reserve("alice", "sales", str(uuid4()), "SELECT * FROM `example-project.source.sales`")
    op = str(uuid4())
    def reserve(_):
        return registry.reserve("alice", "sales", op, "SELECT count(*) FROM `example-project.published.sales`")
    with ThreadPoolExecutor(max_workers=4) as workers:
        jobs = list(workers.map(reserve, range(4)))
    assert all(job == jobs[0] for job in jobs)
    assert jobs[0]["project"] == "execution-project"
    assert len([1 for bucket, _ in store.docs if bucket == "bq_jobs"]) == 1
    with pytest.raises(ToolFailure):
        registry.reserve("alice", "sales", op, "SELECT * FROM `example-project.published.sales` LIMIT 2")
    with pytest.raises(ToolFailure):
        registry.result_reference("bob", op)
    assert registry.result_reference("alice", op) == jobs[0]
    store.atomic(lambda tx: tx.put("connections", "sales", {**config, "acl_state": "pending"}))
    with pytest.raises(ToolFailure):
        registry.reserve("alice", "sales", str(uuid4()), "SELECT count(*) FROM `example-project.published.sales`")
    with pytest.raises(ToolFailure):
        registry.result_reference("alice", op)
    store.atomic(lambda tx: tx.put("connections", "sales", {**config, "scope_revision": 2}))
    with pytest.raises(ToolFailure):
        registry.result_reference("alice", op)
    assert all("SELECT" not in str(row) for row in store.docs.values())


@pytest.mark.parametrize("sql", [
    "SELECT count(*) FROM `example-project.published.sales`",
    "SELECT s.amount FROM `example-project.published.sales` AS s WHERE s.amount > 0 ORDER BY s.amount LIMIT 10",
    "SELECT * FROM `example-project.published.sales` s JOIN `example-project.published.inventory` i ON s.id=i.id",
])
def test_free_query_accepts_published_views(sql):
    from bigquery_sql import validate_read_query
    validate_read_query(sql, {"example-project.published.sales", "example-project.published.inventory"})


@pytest.mark.parametrize("sql", [
    "DELETE FROM `example-project.published.sales` WHERE FALSE",
    "SELECT * FROM `example-project.internal.inventory`",
    "SELECT * FROM `example-project.published.sales`; SELECT 1",
    "SELECT remote_fn(1) FROM `example-project.published.sales`",
    "SELECT * FROM EXTERNAL_QUERY('connection', 'SELECT 1')",
    "SELECT * FROM `example-project.published.sales`, `example-project.internal.inventory`",
    "SELECT * FROM region_us.INFORMATION_SCHEMA.JOBS",
    "SELECT * FROM `example-project.published.sales` UNION ALL SELECT * FROM secret",
])
def test_free_query_rejects_out_of_scope_syntax(sql):
    from bigquery_sql import validate_read_query
    with pytest.raises(ToolFailure):
        validate_read_query(sql, {"example-project.published.sales"})


def test_transport_reuses_fixed_job_id_and_reads_results_in_execution_project():
    from bigquery_api import BigQueryAPI
    from types import SimpleNamespace
    reference = {"project": "billing-project", "location": "asia-northeast1",
                 "job_id": "bridge_123", "maximum_bytes_billed": 10485760}
    sql = "SELECT * FROM `example-project.published.sales`"
    sent = []
    def request(method, url, **kwargs):
        sent.append((method, url, kwargs))
        if method == "POST":
            return SimpleNamespace(status_code=409)
        if "/queries/" in url:
            return SimpleNamespace(status_code=200, json=lambda: {"jobComplete": True, "rows": []})
        return SimpleNamespace(status_code=200, json=lambda: sent[0][2]["json"])
    api = BigQueryAPI(request)
    api.submit(reference, sql, "test-token")
    job = sent[0][2]["json"]
    assert job["configuration"]["query"]["maximumBytesBilled"] == "10485760"
    assert job["configuration"]["query"]["useQueryCache"] is False
    assert job["jobReference"]["location"] == "asia-northeast1"
    assert api.results(reference, "test-token")["jobComplete"] is True
    assert sent[-1][1].endswith("/billing-project/queries/bridge_123")
    assert sent[-1][2]["params"]["location"] == "asia-northeast1"


def test_failed_acl_readback_keeps_entire_connection_closed_and_can_resume():
    from bigquery_jobs import BigQueryJobs
    from bigquery_publication import BigQueryPublication
    store = MemoryDocs()
    inventory = "example-project.published.inventory"
    sales = "example-project.published.sales"
    config = dict(kind="bigquery", enabled=True, acl_state="verified", scope_revision=3,
                  execution_project="execution-project", location="asia-northeast1",
                  maximum_bytes_billed=10485760, published_views=[sales, inventory])
    store.atomic(lambda tx: tx.put("connections", "sales", config))
    registry = BigQueryJobs(store)
    sql = "SELECT * FROM `example-project.published.sales`"
    op = str(uuid4())
    registry.reserve("alice", "sales", op, sql)
    publication = BigQueryPublication(store)
    change = str(uuid4())
    publication.begin("sales", inventory, False, change, 3)
    with pytest.raises(ToolFailure):
        publication.finish("sales", change, observed=True)
    with pytest.raises(ToolFailure):
        registry.reserve("alice", "sales", str(uuid4()), sql)
    with pytest.raises(ToolFailure):
        publication.begin("sales", sales, True, str(uuid4()), 3)
    publication.begin("sales", inventory, False, change, 3)
    publication.finish("sales", change, observed=False)
    assert registry.reserve("alice", "sales", str(uuid4()), sql)
    with pytest.raises(ToolFailure):
        registry.result_reference("alice", op)
    with pytest.raises(ToolFailure):
        registry.reserve("alice", "sales", str(uuid4()), "SELECT * FROM `example-project.published.inventory`")


def test_view_acl_preserves_other_grants_and_uses_dataset_etag():
    from bigquery_api import BigQueryAPI
    from types import SimpleNamespace
    retained = {"role": "OWNER", "specialGroup": "projectOwners"}
    current = [retained]
    calls = []
    def request(method, url, **kwargs):
        calls.append(method)
        assert url.endswith("/source-project/datasets/source")
        if method == "PATCH":
            assert kwargs["headers"]["If-Match"] == "fixture-etag"
            current[:] = kwargs["json"]["access"]
        return SimpleNamespace(status_code=200, json=lambda: {"access": list(current), "etag": "fixture-etag"})
    api = BigQueryAPI(request)
    assert api.reconcile_view("source-project", "source", "view-project.public.sales", True, "fixture")
    assert current == [retained, {"view": {"projectId": "view-project", "datasetId": "public", "tableId": "sales"}}]
    assert calls == ["GET", "PATCH", "GET"]
    assert not api.reconcile_view("source-project", "source", "view-project.public.sales", False, "fixture")
    assert current == [retained]


def test_bigquery_contracts_require_operation_and_connection_no_client_billing_override():
    from tool_contracts import ToolContracts, ToolInputError
    contracts = ToolContracts(bigquery=True)
    args = {"connection_id": "sales", "operation_id": str(uuid4()), "sql": "SELECT 1"}
    contracts.validate_input("bigquery_submit", args)
    with pytest.raises(ToolInputError):
        contracts.validate_input("bigquery_submit", {**args, "project": "other"})
    assert contracts.success("bigquery_submit", {"operation_id": args["operation_id"]})["status"] == "ok"


async def test_result_cannot_be_read_through_a_different_enabled_connection():
    from bigquery_connector import BigQueryConnector
    from bigquery_jobs import BigQueryJobs
    from types import SimpleNamespace
    store = MemoryDocs()
    config = dict(kind="bigquery", enabled=True, acl_state="verified", scope_revision=1,
                  execution_project="execution-project", location="asia-northeast1",
                  maximum_bytes_billed=10485760, published_views=["example-project.published.sales"])
    store.atomic(lambda tx: [tx.put("connections", key, config) for key in ("one", "two")])
    op = str(uuid4())
    BigQueryJobs(store).reserve("alice", "one", op, "SELECT * FROM `example-project.published.sales`")
    adapter = BigQueryConnector(store, lambda account: pytest.fail("must reject before credentials"))
    receipt = SimpleNamespace(operation_id=str(uuid4()),actor_id="alice", data_snapshot={"connection_id": "two", "free_account": "fixture"})
    with pytest.raises(ToolFailure):
        await adapter.execute("bigquery_results", {"connection_id": "two", "operation_id": op}, receipt)


def test_job_attempts_link_distinct_audit_receipts_to_one_upstream_job():
    from bigquery_jobs import BigQueryJobs
    store = MemoryDocs()
    cfg = {"kind":"bigquery","enabled":True,"acl_state":"verified","scope_revision":1,
           "execution_project":"billing-project","location":"asia-northeast1","maximum_bytes_billed":10485760,
           "published_views":["example-project.public.sales"]}
    store.atomic(lambda tx:tx.put("connections","one",cfg))
    jobs = BigQueryJobs(store)
    op, first, second = (str(uuid4()) for _ in range(3))
    for receipt in (first,second):
        job = jobs.reserve("alice","one",op,"SELECT * FROM `example-project.public.sales`", request_id=receipt)
        attempt = store.atomic(lambda tx:tx.get("bq_job_attempts",receipt))
        assert attempt["operation_id"] == op and attempt["job_id"] == job["job_id"]


def test_result_page_size_can_be_lowered():
    from bigquery_api import BigQueryAPI
    from types import SimpleNamespace
    requests = []
    def request(method, url, **kwargs):
        requests.append(kwargs["params"])
        return SimpleNamespace(status_code=200,json=lambda: {"jobComplete":True})
    BigQueryAPI(request).results({"project":"billing-project","job_id":"j","location":"asia-northeast1"},
                                 "fixture",page_size=2)
    assert requests[0]["maxResults"] == 2
