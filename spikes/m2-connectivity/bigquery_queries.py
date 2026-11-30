"""Saved SQL revisions and publication pointers never change free-SQL grants."""
from datetime import date
from hashlib import sha256
import math
import re
from uuid import uuid4

from tool_contracts import ToolFailure


_IDENTIFIER = re.compile("[a-z][a-z0-9_-]{0,62}")


def _key(connection, query_id):
    if not all(isinstance(key, str) and _IDENTIFIER.fullmatch(key)
               for key in (connection, query_id)):
        raise ToolFailure("INVALID_ARGUMENT")
    return sha256((connection + ":" + query_id).encode()).hexdigest()


def parameters(types, values):
    if not isinstance(values, dict) or values.keys() != types.keys():
        raise ToolFailure("INVALID_ARGUMENT")
    result = []
    for name, kind in sorted(types.items()):
        value = values[name]
        if kind == "INT64" and type(value) is int and -(2**63) <= value < 2**63:
            text = str(value)
        elif kind == "FLOAT64" and type(value) in (int, float) and abs(value) <= 1.7976931348623157e308 and math.isfinite(value):
            text = str(value)
        elif kind == "BOOL" and type(value) is bool:
            text = str(value).lower()
        elif kind == "STRING" and isinstance(value, str) and len(value) <= 4096:
            text = value
        elif kind == "DATE" and isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            try:
                text = date.fromisoformat(value).isoformat()
            except ValueError:
                raise ToolFailure("INVALID_ARGUMENT") from None
        else:
            raise ToolFailure("INVALID_ARGUMENT")
        result.append({"name": name, "parameterType": {"type": kind}, "parameterValue": {"value": text}})
    return result


class SavedQueries:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def draft(tx, connection, query_id, expected, data):
        key = _key(connection, query_id)
        if (tx.get("connections", connection) or {}).get("kind") != "bigquery":
            raise ToolFailure("RESOURCE_NOT_ALLOWED")
        row = tx.get("bq_queries", key) or {"connection_id": connection, "query_id": query_id,
                                            "published_version": None, "revision": 0}
        if row["revision"] != expected:
            raise ToolFailure("REVISION_CONFLICT")
        if (not isinstance(data, dict) or set(data) != {"sql", "description", "parameters"}
                or not isinstance(data["sql"], str) or not 1 <= len(data["sql"]) <= 64000
                or not isinstance(data["description"], str) or not 1 <= len(data["description"]) <= 500):
            raise ToolFailure("INVALID_ARGUMENT")
        types = data["parameters"]
        if (not isinstance(types, dict) or len(types) > 32
                or any(not re.fullmatch("[A-Za-z_][A-Za-z0-9_]{0,63}", name)
                       or kind not in ("INT64", "FLOAT64", "BOOL", "STRING", "DATE") for name, kind in types.items())):
            raise ToolFailure("INVALID_ARGUMENT")
        version = str(uuid4())
        tx.put("bq_query_versions", version, {**data, "key": key})
        row.update(draft_version=version, revision=expected + 1)
        tx.put("bq_queries", key, row)
        return row

    @staticmethod
    def publish(tx, connection, query_id, expected, version):
        key = _key(connection, query_id)
        row = tx.get("bq_queries", key)
        if not row or row["revision"] != expected or row["draft_version"] != version:
            raise ToolFailure("REVISION_CONFLICT")
        row.update(published_version=version, revision=expected + 1)
        tx.put("bq_queries", key, row)
        return row

    @staticmethod
    def unpublish(tx, connection, query_id, expected, actor):
        key = _key(connection, query_id)
        row = tx.get("bq_queries", key)
        if not row or row["revision"] != expected or not row.get("published_version"):
            raise ToolFailure("REVISION_CONFLICT")
        from definition_store import clear_semantic_resource_tx
        clear_semantic_resource_tx(tx, actor, connection, "bigquery_query", query_id)
        row.update(published_version=None, revision=expected + 1)
        tx.put("bq_queries", key, row)
        return row

    def resolve(self, connection, query_id, values, *, draft=False):
        return self.store.atomic(lambda tx: self.resolve_tx(tx, connection, query_id, values, draft=draft))

    @staticmethod
    def resolve_tx(tx, connection, query_id, values, *, draft=False):
        config = tx.get("connections", connection) or {}
        if config.get("kind") != "bigquery" or config.get("enabled") is not True:
            raise ToolFailure("RESOURCE_NOT_ALLOWED")
        key = _key(connection, query_id)
        row = tx.get("bq_queries", key) or {}
        version = row.get("draft_version" if draft else "published_version")
        data = tx.get("bq_query_versions", version) if version else None
        if not data or data["key"] != key:
            raise ToolFailure("RESOURCE_NOT_ALLOWED")
        return {"version": version, "sql": data["sql"], "bindings": parameters(data["parameters"], values)}


    @staticmethod
    def _published_metadata(tx, key, row):
        version = row.get("published_version")
        if not version:
            return None
        data = tx.get("bq_query_versions", version)
        if not data or data["key"] != key:
            raise ToolFailure("STORE_UNAVAILABLE")
        return {"query_id": row["query_id"], "version": version,
                "description": data["description"], "parameters": data["parameters"]}

    @classmethod
    def published_tx(cls, tx, connection, *, query_id=None, after=None, page_size=100):
        """Yield the specified query, or lazily scan public metadata in document-key order."""
        if query_id is not None:
            if _IDENTIFIER.fullmatch(query_id):
                key = _key(connection, query_id)
                item = cls._published_metadata(tx, key, tx.get("bq_queries", key) or {})
                if item is not None:
                    yield key, item
            return
        while True:
            rows = tx.scan("bq_queries", limit=page_size, after=after, where=("connection_id", "==", connection))
            for key, row in rows:
                item = cls._published_metadata(tx, key, row)
                if item is not None:
                    yield key, item
            if len(rows) < page_size:
                return
            after = rows[-1][0]

    def search(self, connection, text="", limit=25, cursor=None):
        if (not isinstance(text, str) or len(text) > 200 or type(limit) is not int or not 1 <= limit <= 100
                or cursor is not None and not re.fullmatch("[0-9a-f]{64}", cursor)):
            raise ToolFailure("INVALID_ARGUMENT")
        needle = text.casefold()

        def read(tx):
            config = tx.get("connections", connection) or {}
            if config.get("kind") != "bigquery" or config.get("enabled") is not True:
                raise ToolFailure("RESOURCE_NOT_ALLOWED")
            items = []
            last = None
            for key, item in self.published_tx(tx, connection, after=cursor):
                if needle not in (item["query_id"] + " " + item["description"]).casefold():
                    continue
                if len(items) == limit:
                    return {"queries": items, "next_cursor": last}
                items.append(item)
                last = key
            return {"queries": items, "next_cursor": None}
        return self.store.atomic(read)
