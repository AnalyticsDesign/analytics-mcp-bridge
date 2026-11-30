"""Publish connection-scoped BigQuery operations backed by the existing job ledger."""
import re
from dataclasses import replace

from bigquery_queries import SavedQueries, _key as saved_query_key
from fixed_catalog import Operation
from tool_contracts import ToolFailure


_PARAMETER_TYPES = {
    "INT64": ({"type": "integer", "minimum": -(2**63), "maximum": 2**63 - 1}, 1),
    "FLOAT64": ({"type": "number", "minimum": -1.7976931348623157e308, "maximum": 1.7976931348623157e308}, 1.5),
    "STRING": ({"type": "string", "maxLength": 4096}, "example"),
    "DATE": ({"type": "string", "format": "date"}, "2026-01-01"),
    "BOOL": ({"type": "boolean"}, True),
}


def _schema(properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def bigquery_operations(connector):
    def operations(tx, cid, *, key=None, after=None, page_size=100):
        config = tx.get("connections", cid) or {}
        if (config.get("kind") != "bigquery" or config.get("enabled") is not True
                or config.get("acl_state") != "verified" or type(config.get("scope_revision")) is not int):
            return
        scope = {key: config.get(key) for key in ("scope_revision", "free_account", "fixed_account")}
        snapshot = {"connection_id": cid, **scope}

        async def read(receipt, ref, cursor, limit):
            if cursor is not None and len(cursor) > 4096:
                raise ToolFailure("INVALID_ARGUMENT")
            page = await connector.execute("bigquery_results",
                {"operation_id": ref, "page_token": cursor, "page_size": limit},
                replace(receipt, data_snapshot=snapshot), fixed_scope=scope)
            return {"status": "complete" if page["complete"] else "pending", "warnings": [],
                    "data": {"rows": page["rows"], "schema": page["schema"]},
                    "result_ref": ref, "next_cursor": page["next_page_token"]}

        views = config.get("published_views", [])
        if key in (None, "sql.submit") and scope["free_account"] and views:
            async def submit(receipt, arguments, request_key):
                await connector.execute("bigquery_submit", {"sql": arguments["sql"], "operation_id": receipt.result_ref},
                                        replace(receipt, data_snapshot=snapshot), fixed_scope=scope)
                return {"status": "pending", "warnings": []}

            yield Operation("sql.submit", "1", "公開ビューに対する読み取り専用 SELECT を実行します。",
                            _schema({"sql": {"type": "string", "minLength": 1, "maxLength": 8192}}),
                            {"sql": f"SELECT COUNT(*) FROM `{views[0]}`"}, "集計行と BigQuery スキーマをページ単位で取得。",
                            "job", submit, read, aliases=("自由SQL", "BigQuery", "SELECT"),
                            scope_revision=scope["scope_revision"], recoverable_job=True)

        if not scope["fixed_account"] or (key is not None and not key.startswith("query.")):
            return
        query_id = key.removeprefix("query.") if key is not None else None
        for _, query in SavedQueries.published_tx(tx, cid, query_id=query_id, after=after, page_size=page_size):
            query_id, version = query["query_id"], query["version"]
            bindings = {name: _PARAMETER_TYPES[kind] for name, kind in query["parameters"].items()}
            schema = _schema({name: spec for name, (spec, _) in bindings.items()})
            example = {name: value for name, (_, value) in bindings.items()}

            async def run(receipt, arguments, request_key, *, query_id=query_id, version=version):
                await connector.execute("bigquery_run_query",
                    {"query_id": query_id, "values": arguments, "operation_id": receipt.result_ref},
                    replace(receipt, data_snapshot=snapshot), expected_version=version, fixed_scope=scope)
                return {"status": "pending", "warnings": []}

            yield Operation("query." + query_id, version, query["description"], schema, example,
                            "定型 SQL の結果行と BigQuery スキーマをページ単位で取得。",
                            "job", run, read, aliases=("定型SQL", query_id), query_id=query_id,
                            scope_revision=scope["scope_revision"], recoverable_job=True)
    return operations


class BigQueryCatalog:
    def __init__(self, connector, common):
        self.operations = bigquery_operations(connector)
        self.common = common

    @staticmethod
    def legacy_result(tx, cid, actor, ref):
        row = tx.get('bq_jobs', ref)
        if (not row or row.get('fixed_origin') or row.get('actor') != actor or row.get('connection_id') != cid):
            raise ToolFailure('RESOURCE_NOT_ALLOWED')
        if row.get('query_id'):
            return 'query.' + row['query_id'], row['version']
        return 'sql.submit', '1'

    def lookup(self, tx, cid, *, key):
        if key == 'sql.submit' or key.startswith('query.'):
            return self.operations(tx, cid, key=key)
        return self.common(tx, cid)

    def __call__(self, tx, cid):
        yield from self.common(tx, cid)
        yield from self.operations(tx, cid)

    def search(self, tx, cid, args):
        # Read common operations first, then resume from the saved-query index.
        # Digests are stable across renames and map to Firestore document keys.
        cursor = args.get('cursor', '')
        after = None
        common = list(self.common(tx, cid))
        common_cursors = {'common:' + op.key for op in common}
        if cursor.startswith('query:') and re.fullmatch(r'[0-9a-f]{64}', cursor[6:]):
            after = cursor[6:]
        elif cursor and cursor != 'common:sql.submit' and cursor not in common_cursors:
            raise ToolFailure('INVALID_ARGUMENT')
        limit = args.get('limit', 25)
        needle = args.get('query', '').casefold()
        def candidates():
            if after is None:
                for op in sorted(common, key=lambda op: op.key):
                    marker = 'common:' + op.key
                    if marker > cursor:
                        yield marker, op
            for op in self.operations(tx, cid, after=after, page_size=min(limit + 1, 100)):
                if op.query_id:
                    yield 'query:' + saved_query_key(cid, op.query_id), op
                elif after is None and 'common:' + op.key > cursor:
                    yield 'common:' + op.key, op
        page = []
        last = None
        for marker, op in candidates():
            if not any(needle in value.casefold() for value in (op.key, op.description, *op.aliases)):
                continue
            if len(page) == limit:
                return {'operations': page, 'next_cursor': last}
            page.append(op.public(cid))
            last = marker
        return {'operations': page, 'next_cursor': None}
