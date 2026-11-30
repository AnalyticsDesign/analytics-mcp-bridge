"""Transactionally bind each client operation to one upstream BigQuery job."""
import json
import time
from hashlib import sha256
from uuid import UUID, uuid4

from bigquery_queries import SavedQueries, _key
from bigquery_sql import validate_read_query
from tool_contracts import ToolFailure


def _operation_id(value):
    try:
        parsed = UUID(value)
    except (TypeError, ValueError, AttributeError):
        raise ToolFailure("INVALID_ARGUMENT") from None
    if str(parsed) != value:
        raise ToolFailure("INVALID_ARGUMENT")
    return value


def _scope(tx, connection_id, fixed_scope=None):
    row = tx.get("connections", connection_id)
    if not row or row.get("kind") != "bigquery" or row.get("enabled") is not True:
        raise ToolFailure("RESOURCE_NOT_ALLOWED")
    if row.get("acl_state") != "verified" or type(row.get("scope_revision")) is not int:
        raise ToolFailure("RESOURCE_NOT_ALLOWED")
    if fixed_scope and any(row.get(key) != value for key, value in fixed_scope.items()):
        raise ToolFailure("RESOURCE_NOT_ALLOWED")
    return row


class BigQueryJobs:
    def __init__(self, store, *, now=time.time):
        self.store = store
        self.now = now

    def reserve(self, actor, connection_id, operation_id, sql, *, request_id=None, fixed_scope=None):
        return self._reserve(actor, connection_id, operation_id, sql=sql, request_id=request_id,
                             fixed_scope=fixed_scope)[0]

    def reserve_saved(self, actor, connection_id, operation_id, query_id, values, *,
                      request_id=None, expected_version=None, fixed_scope=None):
        return self._reserve(actor, connection_id, operation_id, query_id=query_id, values=values,
                             request_id=request_id, expected_version=expected_version, fixed_scope=fixed_scope)

    def _reserve(self, actor, connection_id, operation_id, *, sql=None, query_id=None, values=None,
                 request_id=None, expected_version=None, fixed_scope=None):
        operation_id = _operation_id(operation_id)
        upstream_id = "bridge_" + uuid4().hex

        def admit(tx):
            scope = _scope(tx, connection_id, fixed_scope)
            if query_id is None:
                validate_read_query(sql, scope.get("published_views", []))
                execution = {"sql": sql}
            else:
                if expected_version is not None:
                    pointer = tx.get("bq_queries", _key(connection_id, query_id)) or {}
                    if pointer.get("published_version") != expected_version:
                        raise ToolFailure("VERSION_UNAVAILABLE")
                execution = SavedQueries.resolve_tx(tx, connection_id, query_id, values)
            digest = sha256(json.dumps(execution, sort_keys=True).encode()).hexdigest()
            previous = tx.get("bq_jobs", operation_id)
            if previous is not None:
                if previous["actor"] != actor or previous["connection_id"] != connection_id:
                    raise ToolFailure("RESOURCE_NOT_ALLOWED")
                if bool(previous.get("fixed_origin")) != bool(fixed_scope):
                    raise ToolFailure("RESOURCE_NOT_ALLOWED")
                if previous["scope_revision"] != scope["scope_revision"]:
                    raise ToolFailure("RESOURCE_NOT_ALLOWED")
                if previous["query_hash"] != digest:
                    raise ToolFailure("INVALID_ARGUMENT")
                self._attempt(tx, request_id, operation_id, previous)
                return previous["reference"], execution

            reference = {"job_id": upstream_id, "project": scope["execution_project"],
                         "location": scope["location"], "maximum_bytes_billed": scope["maximum_bytes_billed"]}
            record = {"actor": actor, "connection_id": connection_id,
                   "scope_revision": scope["scope_revision"], "query_hash": digest,
                   "reference": reference, "state": "reserved"}
            if fixed_scope:
                record["fixed_origin"] = True
            if query_id is not None:
                record.update(query_id=query_id, version=execution["version"])
            tx.put("bq_jobs", operation_id, record)
            self._attempt(tx, request_id, operation_id, record)
            return reference, execution

        return self.store.atomic(admit)

    @staticmethod
    def _attempt(tx, request_id, operation_id, row):
        if request_id:
            ref = row["reference"]
            tx.put("bq_job_attempts", request_id, {"operation_id": operation_id, "job_id": ref["job_id"],
                   "project": ref["project"], "location": ref["location"], "connection_id": row["connection_id"],
                   "version": row.get("version")})

    @staticmethod
    def _check_publication(tx, row, fixed_scope):
        scope = _scope(tx, row["connection_id"], fixed_scope)
        # A free query can join multiple views. Invalidate results for the
        # entire previous scope when any upstream publication changes.
        if scope["scope_revision"] != row["scope_revision"]:
            raise ToolFailure("RESOURCE_NOT_ALLOWED")
        if row.get("query_id"):
            pointer = tx.get("bq_queries", _key(row["connection_id"], row["query_id"])) or {}
            if pointer.get("published_version") != row["version"]:
                raise ToolFailure("RESOURCE_NOT_ALLOWED")

    def authorize_submission(self, actor, connection, operation_id, fixed_scope):
        """Recheck after credential minting and a saved query's upstream dry run."""
        def read(tx):
            row = tx.get("bq_jobs", operation_id)
            if not row or row["actor"] != actor or row["connection_id"] != connection:
                raise ToolFailure("RESOURCE_NOT_ALLOWED")
            self._check_publication(tx, row, fixed_scope)
        self.store.atomic(read)

    def result_reference(self, actor, operation_id, *, connection_id=None):
        return self.result_access(actor, operation_id, connection_id=connection_id)[0]

    def result_access(self, actor, operation_id, *, connection_id, request_id=None, fixed_scope=None):
        operation_id = _operation_id(operation_id)

        def authorize(tx):
            row = tx.get("bq_jobs", operation_id)
            if not row or row["actor"] != actor:
                raise ToolFailure("RESOURCE_NOT_ALLOWED")
            if connection_id is not None and connection_id != row["connection_id"]:
                raise ToolFailure("RESOURCE_NOT_ALLOWED")
            self._check_publication(tx, row, fixed_scope)
            if row.get("fixed_origin"):
                from fixed_catalog import completed_result
                root = tx.get("operations", operation_id) or {}
                if (root.get("actor_id") != actor or root.get("connection_id") != row["connection_id"]
                        or not completed_result(tx, root, self.now())):
                    raise ToolFailure("RESOURCE_NOT_ALLOWED")
            self._attempt(tx, request_id, operation_id, row)
            return row["reference"], "fixed_account" if row.get("query_id") else "free_account"

        return self.store.atomic(authorize)
