#!/usr/bin/env python3
"""Invalidate snapshot credentials in a freshly restored, offline Firestore database."""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import time
from types import SimpleNamespace
from uuid import UUID

# Reuse the product's transaction, identity, and audit rules.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "spikes" / "m2-connectivity"))
from audit_outbox import enqueue, make_event
from identity_core import GOOGLE_ISSUER, active_admin, identity_claims
from oauth_core import OAuthError
from oauth_store import FirestoreDocs
from operation_store import OperationStore, utc_timestamp


AUTH_COLLECTIONS = (
    "oauth_states", "oauth_consents", "oauth_codes", "oauth_tokens", "oauth_grants",
    "admin_sessions", "admin_idempotency", "admin_cursors", "binding_candidate_index",
)


def begin(tx, claims, recovery_id, database):
    _, subject = identity_claims(claims)
    actor = (tx.get("subject_index", subject) or {}).get("user_id")
    user = tx.get("users", actor) if actor else None
    if (not user or not active_admin(user) or user.get("google_issuer") != GOOGLE_ISSUER
            or user.get("google_sub") != claims["sub"]):
        raise OAuthError("access_denied")
    previous = tx.get("organization", "recovery")
    if previous is not None:
        if previous["database"] == database:
            if previous["operation_id"] != recovery_id or previous["actor_id"] != actor:
                raise ValueError("Restored database has a different recovery marker")
            return actor, previous["state"] == "completed"
        if previous["state"] != "completed" or previous["operation_id"] == recovery_id:
            raise ValueError("Source recovery marker must be complete and have a different ID")
    tx.put("organization", "recovery", {
        "operation_id": recovery_id, "actor_id": actor, "database": database, "state": "in_progress",
    })
    return actor, False


def clear(store, collection, *, where=None):
    def batch(tx):
        rows = tx.scan(collection, limit=100, where=where)
        for key, _ in rows:
            tx.delete(collection, key)
        return len(rows)
    count = 0
    while deleted := store.atomic(batch):
        count += deleted
    return count


class PendingRecoveryStore:
    def __init__(self, store, key):
        self.store, self.key = store, key

    def matches(self, marker, state):
        return marker and marker.get("state") == state and all(marker.get(key) == value for key, value in self.key.items())

    def atomic(self, callback):
        def guarded(tx):
            if not self.matches(tx.get("organization", "recovery"), "in_progress"):
                raise ValueError("Recovery is no longer in progress")
            return callback(tx)
        return self.store.atomic(guarded)


def update_users(tx, actor):
    marker = tx.get("organization", "recovery")
    if not marker.get("users_ready"):
        rows = tx.scan("users", limit=100, after=marker.get("user_cursor"))
        for key, user in rows:
            tx.put("users", key, {
                **user, "status": "active" if key == actor else "suspended",
                "token_version": user["token_version"] + 1, "revision": user["revision"] + 1,
            })
        marker = {
            **marker, "user_count": marker.get("user_count", 0) + len(rows),
            "user_cursor": rows[-1][0] if rows else marker.get("user_cursor"),
            "users_ready": len(rows) < 100,
        }
        tx.put("organization", "recovery", marker)
    return marker


def reset_pending(store, key):
    actor, recovery_id = key["actor_id"], key["operation_id"]
    # Every restored-state mutation shares the same Firestore recovery marker.
    operations = OperationStore(SimpleNamespace(store=store), None)
    while operations.reconcile_expired():
        pass
    if store.atomic(lambda tx: tx.scan("operation_leases", limit=1)):
        raise ValueError("Wait for restored leases to expire before retrying")

    count = sum(clear(store, collection) for collection in AUTH_COLLECTIONS)
    count += clear(store, "binding_candidates", where=("status", "==", "pending"))
    clear(store, "admission_slots")

    while not (marker := store.atomic(lambda tx: update_users(tx, actor)))["users_ready"]:
        pass

    def finish(tx):
        control = tx.get("organization", "control")
        tx.put("organization", "control", {
            **control, "active_admin_count": 1, "revision": control["revision"] + 1,
        })
        enqueue(tx, make_event(operation_id=recovery_id, actor_id=actor, action="recovery_reset",
                               outcome="completed", timestamp=utc_timestamp(time.time())))
        tx.put("organization", "recovery", {**key, "state": "completed"})
    store.atomic(finish)
    return {"users": marker["user_count"], "invalidated_records": count, "already_completed": False}


def reset(store, claims, *, recovery_id, database):
    if str(UUID(recovery_id)) != recovery_id:
        raise ValueError("Recovery ID must be a canonical UUID")
    actor, completed = store.atomic(lambda tx: begin(tx, claims, recovery_id, database))
    if completed:
        return {"already_completed": True}
    key = {"operation_id": recovery_id, "actor_id": actor, "database": database}
    pending = PendingRecoveryStore(store, key)
    try:
        return reset_pending(pending, key)
    except Exception:
        if store.atomic(lambda tx: pending.matches(tx.get("organization", "recovery"), "completed")):
            return {"already_completed": True}
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("project", "environment", "source-database", "restored-database", "namespace", "recovery-id"):
        parser.add_argument(f"--{argument}", required=True)
    parser.add_argument("--apply", action="store_true", help="Confirm the restored database is offline.")
    args = parser.parse_args()
    try:
        restored_name = re.escape(args.environment) + r"-restore-[a-z0-9]{1,20}"
        if (not args.apply or os.getenv("FIRESTORE_EMULATOR_HOST")
                or args.restored_database == args.source_database
                or not re.fullmatch(restored_name, args.restored_database)
                or not (args.source_database == args.environment or re.fullmatch(restored_name, args.source_database))):
            raise ValueError("An isolated restored database and --apply are required")
        from google.cloud import firestore

        claims = json.load(sys.stdin)
        client = firestore.Client(project=args.project, database=args.restored_database)
        result = reset(FirestoreDocs(client, args.namespace, product=True), claims,
                       recovery_id=args.recovery_id, database=args.restored_database)
    except (Exception, KeyboardInterrupt):
        # RPC errors may include payloads. Do not print them from this operator command.
        parser.exit(1, "Recovery reset could not finish. Keep the database offline and check the runbook.\n")
    print(json.dumps({**result, "recovery_id": args.recovery_id}))


if __name__ == "__main__":
    main()
