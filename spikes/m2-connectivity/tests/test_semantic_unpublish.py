"""Resource withdrawal must retire its published meaning in the same transaction."""
import json

import pytest

from bigquery_publication import BigQueryPublication
from bigquery_queries import SavedQueries
from definition_store import DefinitionStore
from oauth_support import MemoryDocs


@pytest.mark.parametrize("kind", ["bigquery_view", "bigquery_query"])
def test_republished_resource_requires_explicit_definition_republication(kind):
    db, definitions = MemoryDocs(), DefinitionStore()
    cid, view, actor = "sales", "demo-project.sales.orders", "admin"
    db.atomic(lambda tx: tx.put("connections", cid, {
        "kind": "bigquery", "enabled": True, "acl_state": "verified", "scope_revision": 0,
        "published_views": [view], "free_account": "free", "fixed_account": "fixed",
    }))
    target = {"kind": kind, "external_id": view}
    extras = {}
    if kind == "bigquery_query":
        draft = db.atomic(lambda tx: SavedQueries.draft(tx, cid, "orders", 0, {
            "description": "Order revenue", "sql": "SELECT 1 AS revenue", "parameters": {},
        }))
        version = draft["draft_version"]
        db.atomic(lambda tx: SavedQueries.publish(tx, cid, "orders", 1, version))
        target.update(external_id="orders", version=version)
        extras = {"parameters": {}}
    doc = {"schema_version": "2.0", "scope": "resource", "connection_id": cid,
           "target": target, "grain": "注文", "keys": ["order_id"], **extras,
           "metrics": [{"id": "revenue", "meaning": "売上", "field": "revenue",
                        "aggregation": "sum", "unit": "JPY",
                        "effective_period": {"start": "2026-01-01", "end": None}}]}
    parsed = definitions.parse(json.dumps(doc).encode())
    item = db.atomic(lambda tx: definitions.import_tx(tx, actor, parsed))
    def publish(revision):
        db.atomic(lambda tx: definitions.publish_tx(tx, actor, parsed.stream_key, item["version_id"],
                                                   revision, "publish"))
    def get():
        return db.atomic(lambda tx: definitions.read_semantic(tx, cid, target))["data"]["resource"]
    publish(0)
    assert get()["version_id"] == item["version_id"]

    if kind == "bigquery_view":
        registry = BigQueryPublication(db)
        for revision, state in enumerate((False, True)):
            op = f"operation-{revision}"
            registry.begin(cid, view, state, op, revision)
            db.atomic(lambda tx: registry.finish_tx(tx, cid, op, state, actor_id=actor))
    else:
        db.atomic(lambda tx: SavedQueries.unpublish(tx, cid, "orders", 2, actor))
        db.atomic(lambda tx: SavedQueries.publish(tx, cid, "orders", 3, version))

    assert get() is None
    publish(2)
    assert get()["publication_revision"] == 3
