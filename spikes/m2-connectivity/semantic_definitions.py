"""Resolve semantic targets against publication ledgers in the caller's snapshot."""
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path

import rfc8785

from bigquery_queries import SavedQueries
from tool_contracts import ROOT, ToolFailure


@lru_cache
def semantic_schema(root=ROOT):
    return json.loads((Path(root) / "schemas/semantic-definition.schema.json").read_text())


def semantic_target_schema():
    # The target definitions contain no external or relative references.
    types = semantic_schema()["$defs"]
    return {"oneOf": [types[name] for name in ("view", "query", "property")]}


def descriptor(document):
    target = document.get("target")
    return {"scope": document["scope"], "connection_id": document["connection_id"],
            "target": {k: target[k] for k in ("kind", "external_id")} if target else None}


def semantic_stream(scope, connection_id, target=None):
    target = target or {}
    key = [scope, connection_id, target.get("kind"), target.get("external_id")]
    return "semantic:" + sha256(rfc8785.dumps(key)).hexdigest()


def require_connection(tx, cid):
    config = tx.get("connections", cid)
    if config is None and cid == "ga4-main":
        config = {"kind": "ga4", "enabled": True}
    if not config or config.get("enabled") is not True:
        raise ToolFailure("RESOURCE_NOT_ALLOWED")
    if config.get("kind") == "ga4" and cid == "ga4-main":
        return config
    if config.get("kind") == "bigquery" and config.get("acl_state") == "verified":
        return config
    raise ToolFailure("RESOURCE_NOT_ALLOWED")


def _property(tx, cid, config, external_id):
    resource = tx.get("resources", external_id.removeprefix("properties/"))
    if not resource or resource.get("published") is not True:
        raise ToolFailure("RESOURCE_NOT_ALLOWED")


def _view(tx, cid, config, external_id):
    if not config.get("free_account") or external_id not in config.get("published_views", []):
        raise ToolFailure("RESOURCE_NOT_ALLOWED")


def _query(tx, cid, config, external_id):
    if config.get("fixed_account"):
        for _, item in SavedQueries.published_tx(tx, cid, query_id=external_id):
            if item["query_id"] == external_id:
                return item
    raise ToolFailure("RESOURCE_NOT_ALLOWED")


_TARGETS = {"ga4_property": ("ga4", _property), "bigquery_view": ("bigquery", _view),
            "bigquery_query": ("bigquery", _query)}


def require_target(tx, cid, config, target):
    kind, check = _TARGETS[target["kind"]]
    if config["kind"] != kind:
        raise ToolFailure("RESOURCE_NOT_ALLOWED")
    metadata = check(tx, cid, config, target["external_id"])
    if "version" in target and target["version"] != metadata["version"]:
        raise ToolFailure("VERSION_UNAVAILABLE")
    return metadata


def require_document(tx, document):
    cid = document["connection_id"]
    config = require_connection(tx, cid)
    if document["scope"] == "resource":
        metadata = require_target(tx, cid, config, document["target"])
        if metadata and metadata["parameters"] != document["parameters"]:
            raise ToolFailure("INVALID_ARGUMENT")
        for relationship in document.get("relationships", []):
            require_target(tx, cid, config, relationship["target"])
