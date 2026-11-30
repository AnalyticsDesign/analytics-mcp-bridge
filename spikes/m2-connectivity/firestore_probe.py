"""M2専用DB内の一意namespaceで、認可と公開CASを実際のtransactionで試す。"""
from datetime import datetime, timezone
from hashlib import sha256
import re
from uuid import UUID, uuid4

from google.cloud import firestore
from bridge_probe import AccessDenied

class RevisionConflict(Exception): pass

class FirestoreProbeStore:
    def __init__(self, client, namespace):
        if client.project != "example-project" or getattr(client, "_database", None) != "fixture-analytics-db":
            raise ValueError("This probe is restricted to its dedicated GCP database")
        if str(UUID(namespace)) != namespace: raise ValueError("A canonical UUID namespace is required")
        self.client = client
        self.base = client.collection("m2_probe_runs").document(namespace)

    def _actor(self, transaction, token):
        if not isinstance(token, str) or not token: raise AccessDenied("USER_NOT_ALLOWED")
        record = self.base.collection("tokens").document(sha256(token.encode()).hexdigest()).get(transaction=transaction)
        if not record.exists: raise AccessDenied("USER_NOT_ALLOWED")
        token_data = record.to_dict()
        user_id = token_data["user_id"]
        user = self.base.collection("users").document(user_id).get(transaction=transaction)
        data = user.to_dict() if user.exists else {}
        if (data.get("status") != "active" or token_data.get("token_version") != data.get("token_version")
                or token_data.get("expires_at", datetime.min.replace(tzinfo=timezone.utc)) <= datetime.now(timezone.utc)):
            raise AccessDenied("USER_NOT_ALLOWED")
        return user_id, data

    def _resource(self, transaction, property_id):
        if not isinstance(property_id, str) or not re.fullmatch(r"[1-9][0-9]{0,29}", property_id):
            raise AccessDenied("RESOURCE_NOT_ALLOWED")
        resource = self.base.collection("resources").document(property_id).get(transaction=transaction)
        if not resource.exists or resource.to_dict().get("published") is not True:
            raise AccessDenied("RESOURCE_NOT_ALLOWED")

    def authorize(self, token, property_id=None):
        operation = self.base.collection("operations").document(str(uuid4()))
        @firestore.transactional
        def accept(transaction):
            actor, _ = self._actor(transaction, token)
            if property_id is not None: self._resource(transaction, property_id)
            # 受理のcommitで停止・公開解除と直列化。生tokenを保存しない。
            transaction.set(operation, {"actor": actor, "property_id": property_id,
                "accepted_at": firestore.SERVER_TIMESTAMP})
            return actor
        return accept(self.client.transaction())

    def resources(self):
        from google.cloud.firestore_v1.base_query import FieldFilter
        return [doc.id for doc in self.base.collection("resources").where(filter=FieldFilter("published", "==", True)).stream()]

    def context(self, token, property_id):
        @firestore.transactional
        def read(transaction):
            self._actor(transaction, token)
            self._resource(transaction, property_id)
            stream = self.base.collection("streams").document(property_id).get(transaction=transaction)
            if not stream.exists: return None
            pointer = stream.to_dict()
            version = self.base.collection("versions").document(pointer["version_id"]).get(transaction=transaction)
            if not version.exists: raise RuntimeError("STORE_UNAVAILABLE")
            return {"version_id": pointer["version_id"], "revision": pointer["revision"], "body": version.to_dict()["body"]}
        return read(self.client.transaction())

    def publish(self, token, property_id, version_id, expected_revision, *, rollback=False):
        if type(expected_revision) is not int or expected_revision < 0: raise ValueError("Invalid revision")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", version_id): raise ValueError("Invalid version")
        history = self.base.collection("publications").document(str(uuid4()))
        @firestore.transactional
        def publish_version(transaction):
            actor, user = self._actor(transaction, token)
            if user.get("role") != "admin": raise AccessDenied("ADMIN_REQUIRED")
            self._resource(transaction, property_id)
            pointer_ref = self.base.collection("streams").document(property_id)
            pointer = pointer_ref.get(transaction=transaction)
            revision = pointer.to_dict()["revision"] if pointer.exists else 0
            if revision != expected_revision: raise RevisionConflict()
            version = self.base.collection("versions").document(version_id).get(transaction=transaction)
            if not version.exists or version.to_dict()["property_id"] != property_id:
                raise AccessDenied("VERSION_NOT_ALLOWED")
            marker = self.base.collection("published_versions").document(property_id + "_" + version_id)
            if rollback and not marker.get(transaction=transaction).exists:
                raise AccessDenied("VERSION_NOT_ALLOWED")
            transaction.set(pointer_ref, {"version_id": version_id, "revision": revision + 1})
            transaction.set(marker, {"ever_published": True})
            transaction.set(history, {"property_id": property_id, "version_id": version_id, "revision": revision + 1,
                "action": "rollback" if rollback else "publish", "actor": actor, "published_at": firestore.SERVER_TIMESTAMP})
            return revision + 1
        return publish_version(self.client.transaction())
