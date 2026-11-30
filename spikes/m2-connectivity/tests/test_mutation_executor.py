"""Management changes commit once, with fresh authorization and audit."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import pytest

from mutation_executor import MutationExecutor, AdminError
from test_identity_core import setup_identity, ORIGIN, verified


def run(executor,admin,*,key='fixture-idempotency',body=None,action='user_invite',target='users',apply=None):
    return executor.run(admin['session'],admin['csrf'],ORIGIN,action=action,target=target,body=body or {'email':'reader@gmail.com','role':'user'},
        key=key,apply=apply or (lambda tx,actor: {'fixture':True}))


def test_invitation_and_audit_are_created_once_and_replay_is_identical(setup_identity):
    identity,docs,clock,admin=setup_identity;executor=MutationExecutor(identity,now=lambda:clock[0]);calls=[]
    def invite(tx,actor):
        calls.append(actor)
        user=identity._invite_tx(tx,admin['session'],admin['csrf'],ORIGIN,'reader@gmail.com','user')
        return {'id':user,'email':'reader@gmail.com','role':'user','status':'invited','revision':1}
    first=run(executor,admin,apply=invite)
    assert run(executor,admin,apply=invite)==first and len(calls)==1
    assert len([r for (b,k),r in docs.docs.items() if b=='audit_outbox'])==1
    outbox=next(r for (b,k),r in docs.docs.items() if b=='audit_outbox')
    assert outbox['event']['action']=='user_invite' and 'reader@gmail.com' not in str(outbox)
    assert len([r for (b,k),r in docs.docs.items() if b=='users'])==2
    row=next(r for (b,k),r in docs.docs.items() if b=='admin_idempotency')
    assert row['expires_at'].timestamp()==clock[0]+86400
    assert admin['session'] not in str(row) and admin['csrf'] not in str(row)


def test_conflicting_body_is_rejected_but_path_and_action_have_separate_keys(setup_identity):
    identity,docs,clock,admin=setup_identity;executor=MutationExecutor(identity)
    run(executor,admin)
    with pytest.raises(AdminError) as caught: run(executor,admin,body={'email':'other@gmail.com'})
    assert caught.value.code=='IDEMPOTENCY_CONFLICT' and caught.value.status==409
    assert run(executor,admin,target='other-path')['request_id']
    assert run(executor,admin,action='binding_reject')['request_id']


def test_replay_requires_current_admin_session_before_reading_cache(setup_identity):
    identity,docs,clock,admin=setup_identity;executor=MutationExecutor(identity)
    run(executor,admin)
    uid=identity.session(admin['session'])['user_id']
    def suspend(tx):
        user=tx.get('users',uid);tx.put('users',uid,{**user,'status':'suspended','token_version':user['token_version']+1})
    docs.atomic(suspend)
    with pytest.raises(AdminError) as caught: run(executor,admin)
    assert caught.value.status==401


def test_general_user_and_csrf_failures_cannot_mutate_or_enqueue(setup_identity):
    identity,docs,clock,admin=setup_identity;executor=MutationExecutor(identity)
    identity.invite(admin['session'],admin['csrf'],ORIGIN,'reader@gmail.com','user')
    reader=identity.login_verified(verified('reader@gmail.com'))
    with pytest.raises(AdminError) as caught: run(executor,reader)
    assert caught.value.status==403
    for csrf,origin in [(None,ORIGIN),(admin['csrf'],'https://other.example')]:
        with pytest.raises(AdminError) as caught:
            executor.run(admin['session'],csrf,origin,action='user_invite',target='users',body={},key='key',apply=lambda tx,a:{})
        assert caught.value.status==403
    assert not any(b in {'admin_idempotency','audit_outbox'} for b,k in docs.docs)


def test_failure_after_mutation_rolls_back_change_idempotency_and_audit(setup_identity):
    identity,docs,clock,admin=setup_identity;executor=MutationExecutor(identity);before=deepcopy(docs.docs)
    def fail(tx,actor):
        identity._invite_tx(tx,admin['session'],admin['csrf'],ORIGIN,'reader@gmail.com','user')
        raise RuntimeError('fixture-private-body')
    with pytest.raises(AdminError) as caught: run(executor,admin,apply=fail)
    assert caught.value.code=='STORE_UNAVAILABLE' and 'private' not in str(caught.value)
    assert docs.docs==before


@pytest.mark.parametrize('key',[None,'','has space','x'*201,'改変','a\n'])
def test_invalid_idempotency_key_is_not_stored(setup_identity,key):
    identity,docs,clock,admin=setup_identity
    with pytest.raises(AdminError): run(MutationExecutor(identity),admin,key=key)
    assert not any(b=='admin_idempotency' for b,k in docs.docs)


def test_same_key_concurrent_retries_execute_change_once(setup_identity):
    identity,docs,clock,admin=setup_identity;calls=[]
    def apply(tx,actor): calls.append(True);return {'fixture':True}
    def attempt(_): return run(MutationExecutor(identity),admin,apply=apply)
    with ThreadPoolExecutor(max_workers=2) as pool: results=list(pool.map(attempt,range(2)))
    assert results[0]==results[1] and len(calls)==1


def test_expired_idempotency_key_can_execute_new_change_after_24_hours(setup_identity):
    identity,docs,clock,admin=setup_identity;executor=MutationExecutor(identity,now=lambda:clock[0])
    first=run(executor,admin);clock[0]+=86400
    # Real Google reauthentication issues a fresh session, old one is expired.
    from test_identity_core import ADMIN
    admin=identity.login_verified(ADMIN)
    assert run(executor,admin)['request_id']!=first['request_id']
