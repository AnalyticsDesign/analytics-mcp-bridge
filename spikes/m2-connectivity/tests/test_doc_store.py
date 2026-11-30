from oauth_support import MemoryDocs
import pytest

def test_transaction_scan_filters_orders_pages_and_deletes():
    store=MemoryDocs()
    store.atomic(lambda tx: [tx.put('items',key,{'due':due,'sent':sent}) for key,due,sent in [('c',3,False),('a',1,False),('b',2,True)]])
    assert store.atomic(lambda tx: tx.scan('items',limit=1))[0][0]=='a'
    assert [key for key,row in store.atomic(lambda tx: tx.scan('items',after='a',where=('sent','==',False)))]==['c']
    assert [key for key,row in store.atomic(lambda tx: tx.scan('items',where=('due','<=',2),order_by='due'))]==['a','b']
    store.atomic(lambda tx: tx.delete('items','a'))
    assert store.atomic(lambda tx: tx.get('items','a')) is None

def test_scanning_a_staged_bucket_is_rejected_instead_of_returning_incomplete_query():
    store=MemoryDocs()
    def mutate(tx):
        tx.put('items','a',{'due':1})
        tx.scan('items')
    with pytest.raises(ValueError): store.atomic(mutate)
    assert store.docs=={}
