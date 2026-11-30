"""Firestore transactionの外部境界だけを置換するテスト用Store。"""
from copy import deepcopy
from threading import RLock

class MemoryDocs:
    def __init__(self): self.docs, self.lock = {}, RLock()
    def atomic(self, callback):
        with self.lock:
            pending = deepcopy(self.docs)
            staged = set()
            class Tx:
                def get(self, bucket, key): return deepcopy(pending.get((bucket, key)))
                def put(self, bucket, key, data):
                    pending[(bucket, key)] = deepcopy(data); staged.add(bucket)
                def delete(self, bucket, key):
                    pending.pop((bucket,key), None); staged.add(bucket)
                def scan(self, bucket, *, limit=100, after=None, where=None, order_by="__name__"):
                    if bucket in staged: raise ValueError("Scan requires an unstaged bucket")
                    rows=[(key,deepcopy(row)) for (collection,key),row in pending.items() if collection==bucket]
                    if where:
                        field,op,value=where
                        def matches(row):
                            if field not in row: return False
                            current=row[field]
                            return {"==":lambda:current==value,"<=":lambda:current<=value,"<":lambda:current<value,
                                ">=":lambda:current>=value,">":lambda:current>value}[op]()
                        rows=[(key,row) for key,row in rows if matches(row)]
                    if after is not None: rows=[(key,row) for key,row in rows if key>after]
                    return sorted(rows,key=lambda pair:pair[0] if order_by=="__name__" else (pair[1][order_by],pair[0]))[:limit]
            result = callback(Tx())
            self.docs = pending
            return result
