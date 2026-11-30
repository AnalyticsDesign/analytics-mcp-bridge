"""Freeze the connection while reconciling Authorized View ACLs upstream."""
from tool_contracts import ToolFailure


class BigQueryPublication:
    def __init__(self, store):
        self.store = store

    def begin(self, connection_id, view, publish, operation_id, expected_revision):
        self.store.atomic(lambda tx: self.begin_tx(tx, connection_id, view, publish, operation_id, expected_revision))

    @staticmethod
    def begin_tx(tx, connection_id, view, publish, operation_id, expected_revision):
        change = {"view": view, "publish": publish, "operation_id": operation_id,
                  "expected_revision": expected_revision}

        row = tx.get("connections", connection_id)
        if not row or row.get("kind") != "bigquery":
            raise ToolFailure("RESOURCE_NOT_ALLOWED")
        if row.get("acl_state") == "pending" and row.get("pending_change") == change:
            return
        if row.get("acl_state") != "verified" or row.get("scope_revision") != expected_revision:
            raise ToolFailure("RESOURCE_NOT_ALLOWED")
        tx.put("connections", connection_id, {**row, "acl_state": "pending", "pending_change": change})



    def finish(self, connection_id, operation_id, *, observed):
        """Only the upstream reconciler supplies observed, after an ACL readback."""
        self.store.atomic(lambda tx: self.finish_tx(tx, connection_id, operation_id, observed))

    @staticmethod
    def finish_tx(tx, connection_id, operation_id, observed, *, actor_id=None):
        row = tx.get("connections", connection_id) or {}
        change = row.get("pending_change", {})
        if row.get("acl_state") != "pending" or change.get("operation_id") != operation_id:
            raise ToolFailure("RESOURCE_NOT_ALLOWED")
        if type(observed) is not bool or observed is not change["publish"]:
            raise ToolFailure("UPSTREAM_UNAVAILABLE")
        views = set(row["published_views"])
        if observed:
            views.add(change["view"])
        else:
            from definition_store import clear_semantic_resource_tx
            clear_semantic_resource_tx(tx, actor_id or operation_id, connection_id, "bigquery_view", change["view"])
            views.discard(change["view"])
        row["last_change"] = change
        del row["pending_change"]
        row.update(acl_state="verified", scope_revision=row["scope_revision"] + 1,
                   published_views=sorted(views))
        tx.put("connections", connection_id, row)
