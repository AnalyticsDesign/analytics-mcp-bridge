"""公開定義の版、関連ビューの再認可、旧GA4との共存を同じsnapshotで検証する。"""
from copy import deepcopy
import json

import pytest

from bigquery_queries import SavedQueries
from definition_store import DefinitionError, DefinitionStore, clear_semantic_resource_tx
from oauth_support import MemoryDocs
from tool_contracts import ROOT, ToolFailure

VIEW = {"kind": "bigquery_view", "external_id": "demo-project.sales.items"}
PARENT = {"kind": "bigquery_view", "external_id": "demo-project.sales.orders"}
COMPANY = json.loads((ROOT / "config/examples/company-definition.json").read_text())
PROPERTY = json.loads((ROOT / "config/examples/ga4-definition.json").read_text())
DEFAULTS = {"scope": "connection", "connection_id": "sales", "schema_version": "2.0",
            "defaults": {"time_zone": "Asia/Tokyo", "currency": "JPY"}}


def view():
    return {"scope": "resource", "schema_version": "2.0", "connection_id": "sales", "target": dict(VIEW),
            "grain": "注文明細", "keys": ["order_id", "line"], "dimensions": ["product_id"],
            "relationships": [{"target": dict(PARENT), "keys": [["order_id", "order_id"]],
                               "cardinality": "many_to_one"}],
            "metrics": [{"id": "sales", "meaning": "税抜売上", "aggregation": "sum", "field": "line_amount",
                         "unit": "JPY", "effective_period": {"start": "2026-01-01", "end": None}}]}


@pytest.fixture
def state():
    store, db = DefinitionStore(), MemoryDocs()
    config = {"kind": "bigquery", "acl_state": "verified", "enabled": True,
              "free_account": "reader", "fixed_account": "fixed", "scope_revision": 1,
              "published_views": [VIEW["external_id"], PARENT["external_id"]]}
    for cid in ("sales", "other"):
        db.docs["connections", cid] = deepcopy(config)
    return store, db


def draft(state, document):
    store, db = state
    parsed = store.parse(json.dumps(document, ensure_ascii=False).encode())
    return db.atomic(lambda tx: store.import_tx(tx, "admin", parsed))


def publish(state, d, revision=0, action="publish"):
    store, db = state
    return db.atomic(lambda tx: store.publish_tx(tx, "admin", d["stream_key"], d["version_id"], revision, action))


def read(state, cid="sales", target=None):
    store, db = state
    return db.atomic(lambda tx: store.read_semantic(tx, cid, target))


def query(state, expected):
    _, db = state
    data = {"parameters": {"since": "DATE"}, "description": "fixture", "sql": "SELECT 1"}
    row = db.atomic(lambda tx: SavedQueries.draft(tx, "sales", "sales_query", expected, data))
    version = row["draft_version"]
    db.atomic(lambda tx: SavedQueries.publish(tx, "sales", "sales_query", row["revision"], version))
    return {"kind": "bigquery_query", "external_id": "sales_query", "version": version}


def test_connection_and_target_slots_and_cross_connection_isolation(state):
    assert read(state) == {"status": "complete", "warnings": ["COMPANY_NOT_CONFIGURED", "CONNECTION_NOT_CONFIGURED"],
                           "data": {"company": None, "connection": None, "context_status": "not_configured"}}
    doc = view()
    d = draft(state, doc)
    assert read(state, target=VIEW)["warnings"][-1] == "RESOURCE_NOT_CONFIGURED"
    publish(state, d)
    publish(state, draft(state, DEFAULTS))
    publish(state, draft(state, COMPANY))
    result = read(state, target=VIEW)
    assert result["warnings"] == []
    assert result["data"]["resource"]["document"] == doc
    assert result["data"]["connection"]["document"] == DEFAULTS
    assert read(state, "other", VIEW)["data"]["resource"] is None
    assert read(state, "other", VIEW)["data"]["company"]["document"] == COMPANY


@pytest.mark.parametrize("change", [
    lambda d: d["target"].update(external_id="secret"),
    lambda d: d["target"].update(version="1"), lambda d: d["target"].update(kind="unknown"),
    lambda d: d.update(unknown="x"), lambda d: d["metrics"].append(deepcopy(d["metrics"][0])),
    lambda d: d["metrics"][0].update(aggregation="ratio_of_sums"),
    lambda d: d["metrics"][0].update(numerator="n"), lambda d: d["metrics"][0].pop("unit"),
    lambda d: d["metrics"][0]["effective_period"].update(end="2025-01-01"),
    lambda d: d["metrics"][0]["effective_period"].update(end="2026-02-30"),
    lambda d: d["relationships"][0].update(cardinality="many_to_many"), lambda d: d.update(parameters={}),
])
def test_reject_malformed_document(state, change):
    doc = view()
    change(doc)
    with pytest.raises(DefinitionError, match="^INVALID_DEFINITION$"):
        draft(state, doc)


def test_overlap_reports_candidates_without_merging(state):
    doc = view()
    ratio = dict(doc["metrics"][0], id="daily_aov", aggregation="ratio_of_sums",
                 numerator="sales", denominator="orders")
    del ratio["field"]
    doc["metrics"].extend([ratio, dict(ratio, id="new_aov")])
    v = draft(state, doc)
    assert [w["code"] for w in v["warnings"]] == ["OVERLAPPING_PERIODS"]
    publish(state, v)
    result = read(state, target=VIEW)
    assert result["data"]["resource"]["document"] == doc
    assert "OVERLAPPING_PERIODS" in result["warnings"]


@pytest.mark.parametrize("config", [
    {"enabled": False}, {"acl_state": "pending"}, {"free_account": None},
    {"published_views": []}, {"published_views": [VIEW["external_id"]]},
])
def test_publication_rollback_and_read_recheck_target_and_references(state, config):
    d = draft(state, view())
    publish(state, d)
    state[1].docs["connections", "sales"].update(config)
    for call in (lambda: read(state, target=VIEW), lambda: publish(state, d, 1, "rollback"),
                 lambda: publish(state, d, 1), lambda: draft(state, view())):
        with pytest.raises(ToolFailure, match="^RESOURCE_NOT_ALLOWED$"):
            call()


def test_clear_is_idempotent_and_requires_explicit_republication(state):
    d = draft(state, view())
    publish(state, d)
    for _ in range(2):
        state[1].atomic(lambda tx: clear_semantic_resource_tx(tx, "operator", "sales",
                                                              VIEW["kind"], VIEW["external_id"]))
    assert read(state, target=VIEW)["data"]["resource"] is None
    assert publish(state, d, 2, "rollback")["publication_revision"] == 3
    assert read(state, target=VIEW)["data"]["resource"]["version_id"] == d["version_id"]


def test_query_version_contract_and_purpose(state):
    v1 = query(state, 0)
    doc = dict(view(), target=v1, parameters={"since": "STRING"})
    doc.pop("relationships")
    with pytest.raises(ToolFailure, match="INVALID_ARGUMENT"):
        draft(state, doc)
    doc["parameters"]["since"] = "DATE"
    d = draft(state, doc)
    publish(state, d)
    assert read(state, target=v1)["data"]["resource"]["document"] == doc
    v2 = query(state, 2)
    with pytest.raises(ToolFailure, match="VERSION_UNAVAILABLE"):
        read(state, target=v1)
    with pytest.raises(ToolFailure, match="VERSION_UNAVAILABLE"):
        publish(state, d, 1, "rollback")
    result = read(state, target=v2)
    assert result["data"]["context_status"] == "not_configured"
    assert result["data"]["resource"] is None and "QUERY_VERSION_MISMATCH" in result["warnings"]
    state[1].docs["connections", "sales"]["fixed_account"] = None
    with pytest.raises(ToolFailure, match="RESOURCE_NOT_ALLOWED"):
        read(state, target=v2)


def test_property_and_company_share_old_streams_and_fail_closed_on_corruption(state):
    store, db = state
    pid = PROPERTY["target"]["external_id"].split("/")[1]
    db.docs["resources", pid] = {"published": True}
    for doc in (COMPANY, PROPERTY):
        publish(state, draft(state, doc))
    legacy = db.atomic(lambda tx: store.read_context(tx, pid))
    target = {"kind": "ga4_property", "external_id": "properties/" + pid}
    data = read(state, "ga4-main", target)["data"]
    assert data["company"] == legacy["company"] and data["resource"] == legacy["property"]
    db.docs["definition_versions", data["resource"]["version_id"]]["content_sha256"] = "corrupt"
    with pytest.raises(ToolFailure, match="STORE_UNAVAILABLE"):
        read(state, "ga4-main", target)
