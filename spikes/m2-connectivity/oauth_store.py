"""環境別namespace内のdocument transaction。Firestore以外の正本を持たない。"""
from copy import deepcopy
from datetime import datetime, timezone
import math
import re
from uuid import UUID

from google.cloud import firestore
from google.api_core.exceptions import Aborted
from firestore_probe import FirestoreProbeStore
from google.cloud.firestore_v1.base_query import FieldFilter

def _ttl_document(data):
    document=deepcopy(data)
    expiry=document.get('expires_at')
    # Logical expiry remains in the core's original type. Firestore TTL only
    # consumes this separately owned Timestamp field; caller-supplied purge_at
    # cannot schedule deletion of documents without a logical expiry.
    document.pop('purge_at',None)
    if expiry is None: return document
    if isinstance(expiry,datetime):
        if expiry.tzinfo is None or expiry.utcoffset() is None: raise ValueError('Invalid expiry')
        document['purge_at']=expiry.astimezone(timezone.utc)
    elif type(expiry) in (float,int) and math.isfinite(expiry):
        document['purge_at']=datetime.fromtimestamp(expiry,timezone.utc)
    else: raise ValueError('Invalid expiry')
    return document

class FirestoreDocs:
    def __init__(self, client, namespace, *, product=False):
        self.client = client
        if product:
            if str(UUID(namespace)) != namespace:
                raise ValueError("A canonical UUID namespace is required")
            self.base = client.collection("bridge_environments").document(namespace)
        else:
            self.base = FirestoreProbeStore(client, namespace).base

    def atomic(self, callback):
        base = self.base
        @firestore.transactional
        def run(transaction):
            staged = {}
            class Tx:
                def ref(self, bucket, key):
                    if not all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,150}", v) for v in (bucket, key)):
                        raise ValueError("Invalid document reference")
                    return base.collection(bucket).document(key)
                def get(self, bucket, key):
                    pair = (bucket, key)
                    if pair in staged: return deepcopy(staged[pair])
                    snapshot = self.ref(bucket, key).get(transaction=transaction)
                    return snapshot.to_dict() if snapshot.exists else None
                def put(self, bucket, key, data):
                    self.ref(bucket, key)
                    if not isinstance(data, dict): raise ValueError("A document must be an object")
                    staged[(bucket, key)] = deepcopy(data)
                def delete(self, bucket, key):
                    self.ref(bucket, key)
                    staged[(bucket, key)] = None
                def scan(self, bucket, *, limit=100, after=None, where=None, order_by="__name__"):
                    self.ref(bucket, "validation")
                    if any(pair[0] == bucket for pair in staged): raise ValueError("Scan requires an unstaged bucket")
                    if type(limit) is not int or not 1 <= limit <= 1000: raise ValueError("Invalid scan limit")
                    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,99}", order_by): raise ValueError("Invalid order field")
                    query = base.collection(bucket).order_by(order_by).limit(limit)
                    if where is not None:
                        field, operator, value = where
                        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,99}", field) or operator not in {"==", "<=", "<", ">=", ">"}:
                            raise ValueError("Invalid query filter")
                        query = query.where(filter=FieldFilter(field, operator, value))
                    if after is not None:
                        if order_by != "__name__": raise ValueError("Only document ID cursors are supported")
                        query = query.start_after({"__name__": self.ref(bucket, after)})
                    return [(doc.id, doc.to_dict()) for doc in query.get(transaction=transaction)]
            tx = Tx()
            result = callback(tx)
            # 全readを終えてからwrite。コアはread-your-writes可能だがSDKへread-after-writeを出さない。
            for (bucket, key), data in staged.items():
                if data is None: transaction.delete(tx.ref(bucket, key))
                else: transaction.set(tx.ref(bucket, key), _ttl_document(data))
            return result
        # SDKはcommit時のAbortedのみ内部retryする。callback内read競合も
        # fresh transaction/stagingで最大5回まで再実行する。
        for attempt in range(5):
            try:
                return run(self.client.transaction())
            except Aborted:
                if attempt == 4:
                    raise
        # DeadlineExceeded等のcommit不明例外や、SDKが5回のcommit retryを
        # 使い切ったValueErrorは捕まえず、変更を重複実行しない。
