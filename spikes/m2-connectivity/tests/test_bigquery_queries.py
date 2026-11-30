from uuid import uuid4

import pytest

from oauth_support import MemoryDocs
from tool_contracts import ToolFailure


def test_saved_query_versions_keep_draft_separate_and_bind_values():
    from bigquery_queries import SavedQueries
    docs = MemoryDocs()
    docs.atomic(lambda tx: tx.put("connections", "one", {"kind":"bigquery", "enabled": True}))
    saved = SavedQueries(docs)
    definition = {"description":"Sales by amount", "sql":"SELECT @amount AS amount",
                  "parameters":{"amount":"INT64"}}
    def draft(expected, data):
        return docs.atomic(lambda tx: saved.draft(tx, "one", "sales", expected, data))
    first = draft(0, definition)
    version = first["draft_version"]
    with pytest.raises(ToolFailure):
        saved.resolve("one", "sales", {"amount":42})
    def publish(revision, version):
        return docs.atomic(lambda tx: saved.publish(tx, "one", "sales", revision, version))
    publish(1, version)
    second = draft(2, {**definition, "sql":"SELECT @amount + 1 AS amount"})
    value = saved.resolve("one", "sales", {"amount":42})
    assert value["version"] == version and value["sql"] == definition["sql"]
    assert value["bindings"] == [{"name":"amount","parameterType":{"type":"INT64"},"parameterValue":{"value":"42"}}]
    with pytest.raises(ToolFailure):
        saved.resolve("one", "sales", {"amount":True})
    with pytest.raises(ToolFailure):
        saved.resolve("two", "sales", {"amount":42})
    publish(3, second["draft_version"])
    assert saved.resolve("one", "sales", {"amount":42})["version"] == second["draft_version"]
    assert docs.atomic(lambda tx:tx.get("connections","one")) == {"kind":"bigquery","enabled":True}


def test_catalog_search_and_paging_only_publish_current_descriptions():
    from bigquery_queries import SavedQueries
    store = MemoryDocs()
    store.atomic(lambda tx: tx.put("connections", "one", {"kind":"bigquery", "enabled":True}))
    queries = SavedQueries(store)
    for query_id, description in [("sales","Monthly total"),("orders","Monthly orders"),("draft","Monthly private")]:
        row = store.atomic(lambda tx: queries.draft(tx, "one", query_id, 0, {
            "sql":"SELECT 1","description":description,"parameters":{}}))
        if query_id != "draft":
            store.atomic(lambda tx: queries.publish(tx, "one", query_id, 1, row["draft_version"]))
    page = queries.search("one", "monthly", 1)
    next_page = queries.search("one", "monthly", 1, page["next_cursor"])
    assert {page["queries"][0]["query_id"],next_page["queries"][0]["query_id"]} == {"sales","orders"}
    assert next_page["next_cursor"] is None
    assert all("sql" not in item for item in page["queries"])


def test_saved_job_pins_published_version_and_hides_results_after_replacement():
    from bigquery_queries import SavedQueries
    from bigquery_jobs import BigQueryJobs
    store = MemoryDocs()
    store.atomic(lambda tx: tx.put("connections", "one", {"kind":"bigquery", "enabled":True,
                "acl_state":"verified", "scope_revision":0, "execution_project":"billing-project",
                "location":"asia-northeast1", "maximum_bytes_billed":10485760}))
    jobs = BigQueryJobs(store)
    saved = SavedQueries(store)
    def replace(revision):
        data = {"description":"Public query","sql":"SELECT @id","parameters":{"id":"INT64"}}
        row = store.atomic(lambda tx: saved.draft(tx, "one", "sales", revision, data))
        return store.atomic(lambda tx: saved.publish(tx, "one", "sales", revision+1, row["draft_version"]))
    first = replace(0)
    op = str(uuid4())
    ref, execution = jobs.reserve_saved("alice", "one", op, "sales", {"id":3})
    assert execution["version"] == first["published_version"]
    assert jobs.result_reference("alice", op, connection_id="one") == ref
    assert jobs.reserve_saved("alice", "one", op, "sales", {"id":3})[0] == ref
    with pytest.raises(ToolFailure):
        jobs.reserve_saved("alice", "one", op, "sales", {"id":4})
    replace(2)
    with pytest.raises(ToolFailure):
        jobs.result_reference("alice", op, connection_id="one")


def test_saved_query_dry_run_requires_select_and_caps_bytes():
    from bigquery_api import BigQueryAPI
    from types import SimpleNamespace
    ref = {"job_id":"demo","project":"billing-project","location":"asia-northeast1","maximum_bytes_billed":10485760}
    stats = {"statementType":"SELECT","totalBytesProcessed":"1024"}
    def request(method, url, **kwargs):
        assert kwargs["json"]["configuration"]["dryRun"] is True
        return SimpleNamespace(status_code=200, json=lambda: {"statistics":{"query": stats}})
    api = BigQueryAPI(request)
    assert api.estimate(ref, "SELECT 1", "fixture", []) == 1024
    stats["statementType"] = "SCRIPT"
    with pytest.raises(ToolFailure):
        api.estimate(ref, "SELECT 1; SELECT 2", "fixture", [])


async def test_catalog_tools_use_fixed_identity_and_return_version_without_exposing_sql():
    from types import SimpleNamespace
    from bigquery_connector import BigQueryConnector
    store = MemoryDocs()
    config = {"kind":"bigquery","enabled":True,"acl_state":"verified","scope_revision":0,
              "execution_project":"billing-project","location":"asia-northeast1","maximum_bytes_billed":10485760}
    store.atomic(lambda tx: tx.put("connections","one",config))
    from bigquery_queries import SavedQueries
    row = store.atomic(lambda tx: SavedQueries.draft(tx,"one","sales",0,{"sql":"SELECT 1","description":"Sales","parameters":{}}))
    store.atomic(lambda tx:SavedQueries.publish(tx,"one","sales",1,row["draft_version"]))
    accounts = []
    class Credentials:
        async def get(self, key):
            return "fixture"
    def provider(account):
        accounts.append(account)
        return Credentials()
    api = SimpleNamespace(estimate=lambda *a:1, submit=lambda *a,**k:None, results=lambda *a,**k:{"jobComplete":True})
    adapter = BigQueryConnector(store,provider,api)
    receipt = SimpleNamespace(operation_id=str(uuid4()),actor_id="alice",data_snapshot={"connection_id":"one","fixed_account":"fixed","free_account":"free"})
    assert len((await adapter.execute("bigquery_search_queries", {"connection_id":"one"}, receipt))["queries"]) == 1
    op = str(uuid4())
    result = await adapter.execute("bigquery_run_query", {"connection_id":"one","operation_id":op,"query_id":"sales","values":{}}, receipt)
    assert result == {"operation_id":op, "version":row["draft_version"]}
    await adapter.execute("bigquery_results", {"connection_id":"one","operation_id":op}, receipt)
    assert accounts == ["fixed","fixed"]


def test_unpublish_hides_saved_query_but_keeps_draft_for_republication():
    from bigquery_queries import SavedQueries
    store = MemoryDocs()
    store.atomic(lambda tx: tx.put("connections", "sales", {"kind":"bigquery","enabled":True}))
    data = {"description":"Sales", "sql":"SELECT 1", "parameters":{}}
    row = store.atomic(lambda tx: SavedQueries.draft(tx,"sales","monthly",0,data))
    version = row["draft_version"]
    store.atomic(lambda tx: SavedQueries.publish(tx,"sales","monthly",1,version))
    with pytest.raises(ToolFailure, match="REVISION_CONFLICT"):
        store.atomic(lambda tx: SavedQueries.unpublish(tx,"sales","monthly",1,"admin"))
    cleared = store.atomic(lambda tx: SavedQueries.unpublish(tx,"sales","monthly",2,"admin"))
    assert cleared["published_version"] is None and cleared["draft_version"] == version
    assert SavedQueries(store).search("sales")["queries"] == []
    assert store.atomic(lambda tx: SavedQueries.publish(tx,"sales","monthly",3,version))["published_version"] == version
