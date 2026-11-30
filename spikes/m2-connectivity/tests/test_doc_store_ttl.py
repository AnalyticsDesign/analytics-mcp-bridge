"""Firestore TTL consumes timestamp values, independent of logical float expiry."""
from datetime import datetime,timezone
import pytest
from test_doc_store_retry import boundary

@pytest.mark.parametrize('expiry',[1_800_000_000.0,datetime.fromtimestamp(1_800_000_000,timezone.utc)])
def test_logical_expiry_also_persists_typed_ttl_timestamp(boundary,expiry):
    docs,rpc=boundary
    docs.atomic(lambda tx:tx.put('oauth_tokens','fixture',{'expires_at':expiry,'fixture':True}))
    fields=rpc.committed[0]['writes'][0].update.fields
    assert fields['purge_at'].timestamp_value==datetime.fromtimestamp(1_800_000_000,timezone.utc)
    assert 'expires_at' in fields

def test_unsent_audit_and_immutable_definition_never_get_ttl(boundary):
    docs,rpc=boundary
    docs.atomic(lambda tx:tx.put('audit_outbox','fixture',{'sent':False,'purge_at':datetime.now(timezone.utc)}))
    assert 'purge_at' not in rpc.committed[0]['writes'][0].update.fields

@pytest.mark.parametrize('expiry',[True,float('nan'),float('inf'),datetime(2026,1,1)])
def test_invalid_ttl_expiry_is_rejected_before_commit(boundary,expiry):
    docs,rpc=boundary
    with pytest.raises(ValueError):docs.atomic(lambda tx:tx.put('oauth_tokens','fixture',{'expires_at':expiry}))
    assert rpc.commit_calls==0
