"""Firestore SDKのtransaction/documentは実物、GAPIC RPC境界だけをfixture化。"""
from datetime import datetime, timezone
from uuid import uuid4

from google.api_core import exceptions
from google.cloud import firestore
from google.cloud.firestore_v1 import types
from google.oauth2.credentials import Credentials
import pytest

from definition_store import DefinitionStore
from oauth_store import FirestoreDocs


class FirestoreRPC:
    def __init__(self):
        self.begin_calls = self.read_calls = self.commit_calls = self.rollback_calls = 0
        self.read_abort_count = 0
        self.read_error = self.commit_error = None
        self.committed = []

    def begin_transaction(self, request, **kwargs):
        self.begin_calls += 1
        return types.BeginTransactionResponse(transaction=f"fixture-tx-{self.begin_calls}".encode())

    def batch_get_documents(self, request, **kwargs):
        self.read_calls += 1
        if self.read_calls <= self.read_abort_count:
            raise exceptions.Aborted("fixture-read-aborted")
        if self.read_error is not None:
            raise self.read_error
        path = request["documents"][0]
        if path.endswith("/resources/123"):
            response = types.BatchGetDocumentsResponse(found=types.Document(name=path,
                fields={"published": types.Value(boolean_value=True)}), read_time=datetime.now(timezone.utc))
        else:
            response = types.BatchGetDocumentsResponse(missing=path, read_time=datetime.now(timezone.utc))
        return iter([response])

    def commit(self, request, **kwargs):
        self.commit_calls += 1
        if self.commit_error is not None:
            raise self.commit_error
        self.committed.append(request)
        return types.CommitResponse(commit_time=datetime.now(timezone.utc), write_results=[])

    def rollback(self, request, **kwargs):
        self.rollback_calls += 1


@pytest.fixture
def boundary():
    client = firestore.Client(project="example-project", database="fixture-analytics-db",
                              credentials=Credentials(token="fixture-no-network"))
    rpc = FirestoreRPC()
    client._firestore_api_internal = rpc
    try:
        yield FirestoreDocs(client, str(uuid4())), rpc
    finally:
        client.close()


def test_read_aborted_restarts_entire_callback_with_fresh_staging(boundary):
    docs, rpc = boundary
    rpc.read_abort_count = 1
    attempts = []
    def callback(tx):
        attempts.append(True)
        tx.put("results", "attempt" + str(len(attempts)), {"fixture": True})
        return tx.get("resources", "123")
    assert docs.atomic(callback) == {"published": True}
    assert rpc.read_calls == rpc.begin_calls == 2
    assert rpc.commit_calls == 1 and rpc.rollback_calls == 1
    writes = rpc.committed[0]["writes"]
    assert len(writes) == 1
    assert writes[0].update.name.endswith("/results/attempt2")


def test_read_aborted_stops_after_five_attempts(boundary):
    docs, rpc = boundary
    rpc.read_abort_count = 100
    with pytest.raises(exceptions.Aborted):
        docs.atomic(lambda tx: tx.get("resources", "123"))
    assert rpc.read_calls == rpc.begin_calls == rpc.rollback_calls == 5
    assert rpc.commit_calls == 0


@pytest.mark.parametrize("failure", [exceptions.PermissionDenied("fixture-denied"),
                                     exceptions.DeadlineExceeded("fixture-read-deadline")])
def test_non_aborted_read_failure_is_never_retried(boundary, failure):
    docs, rpc = boundary
    rpc.read_error = failure
    with pytest.raises(type(failure)):
        docs.atomic(lambda tx: tx.get("resources", "123"))
    assert rpc.begin_calls == rpc.read_calls == rpc.rollback_calls == 1
    assert rpc.commit_calls == 0


def test_ambiguous_commit_deadline_is_never_retried(boundary):
    docs, rpc = boundary
    rpc.commit_error = exceptions.DeadlineExceeded("fixture-commit-deadline")
    with pytest.raises(exceptions.DeadlineExceeded):
        docs.atomic(lambda tx: tx.put("results", "fixture", {"fixture": True}))
    assert rpc.begin_calls == rpc.commit_calls == rpc.rollback_calls == 1


def test_sdk_commit_aborted_exhaustion_is_not_retried_by_outer_loop(boundary):
    docs, rpc = boundary
    rpc.commit_error = exceptions.Aborted("fixture-commit-aborted")
    with pytest.raises(ValueError) as failure:
        docs.atomic(lambda tx: tx.put("results", "fixture", {"fixture": True}))
    assert isinstance(failure.value.__cause__, exceptions.Aborted)
    assert rpc.begin_calls == rpc.commit_calls == 5
    assert rpc.rollback_calls == 1


def test_definition_guard_passes_read_aborted_back_to_transaction_retry(boundary):
    docs, rpc = boundary
    rpc.read_abort_count = 1
    definitions = DefinitionStore()
    assert docs.atomic(lambda tx: definitions.read_context(tx, "123")) == {"company": None, "property": None}
    assert rpc.begin_calls == 2 and rpc.commit_calls == 1 and rpc.rollback_calls == 1
