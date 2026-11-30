"""Admin HTTP contract exercised with real identity/mutation stores."""
import json
from uuid import uuid4
import httpx
import pytest
from starlette.applications import Starlette
from identity_core import IdentityCore
from mutation_executor import MutationExecutor
from definition_store import DefinitionStore
from oauth_support import MemoryDocs
from admin_http import admin_routes

PROBE_ID = "00000000-0000-4000-8000-000000000003"

ORIGIN='https://bridge.example'
BASE='/api/admin/v1'
ADMIN={'iss':'https://accounts.google.com','sub':'admin','email':'admin@gmail.com','email_verified':True}

@pytest.fixture
def env():
    store=MemoryDocs(); clock=[1000.0]
    identity=IdentityCore(store,ORIGIN,now=lambda:clock[0])
    identity.bootstrap(ADMIN,expected_email=ADMIN['email'],expected_sub=ADMIN['sub'])
    session=identity.login_verified(ADMIN)
    executor=MutationExecutor(identity,now=lambda:clock[0])
    calls=[]
    async def reader(pid): calls.append(pid); return 'Fixture property'
    app=Starlette(routes=admin_routes(executor,DefinitionStore(now=lambda:clock[0]),resource_reader=reader))
    return store,identity,session,executor,clock,calls,app

def browser(env,auth=True):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=env[-1]),base_url=ORIGIN,
        cookies={'__Host-bridge_session':env[2]['session']} if auth else {})
def headers(env,key=None): return {'Origin':ORIGIN,'X-CSRF-Token':env[2]['csrf'],'Idempotency-Key':key or str(uuid4())}

async def test_invite_replay_and_dto_never_exposes_subject(env):
    async with browser(env) as c:
        h=headers(env); body={'email':'New@example.com','role':'user'}
        a=await c.post(BASE+'/users',json=body,headers=h)
        assert a.status_code==201,a.text
        assert a.json()['data']['user']['status']=='invited'
        b=await c.post(BASE+'/users',json=body,headers=h)
        assert b.json()==a.json()
        assert (await c.post(BASE+'/users',json={**body,'role':'admin'},headers=h)).status_code==409
        rows=(await c.get(BASE+'/users')).json()['data']['users']
        assert len(rows)==2 and all(set(row)=={'id','email','role','status','revision'} for row in rows)
        uid=a.json()['data']['user']['id']
        assert (await c.patch(BASE+'/users/'+uid,json={'status':'active','expected_revision':1},headers=headers(env))).status_code==422

@pytest.mark.parametrize('path',['/users','/identity-bindings','/resources','/semantic-streams','/definition-streams/company/publications'])
async def test_reads_require_current_admin_not_bearer(env,path):
    async with browser(env,False) as c:
        assert (await c.get(BASE+path,headers={'Authorization':'Bearer anything'})).status_code==401
    uid=env[1].invite(env[2]['session'],env[2]['csrf'],ORIGIN,'user@gmail.com','user')
    user=env[1].login_verified({**ADMIN,'sub':'user','email':'user@gmail.com'})
    async with browser(env,False) as c:
        c.cookies.set('__Host-bridge_session',user['session'])
        assert (await c.get(BASE+path)).status_code==403

@pytest.mark.parametrize('body,status',[({'email':'x@gmail.com','role':'user','extra':1},400),({'email':'invalid-without-at-sign','role':'user'},422),({'email':'x@gmail.com','role':'owner'},422)])
async def test_schema_errors_are_safe(env,body,status):
    async with browser(env) as c:
        r=await c.post(BASE+'/users',json=body,headers=headers(env))
        assert r.status_code==status
        assert set(r.json())=={'request_id','error'}
        assert body['email'] not in r.text

@pytest.mark.parametrize('raw',['{"email":"a@gmail.com","email":"b@gmail.com","role":"user"}','{"email":NaN,"role":"user"}'])
async def test_duplicate_nonfinite_json_rejected(env,raw):
    async with browser(env) as c:
        r=await c.post(BASE+'/users',content=raw,headers={**headers(env),'Content-Type':'application/json'})
        assert r.status_code==422

async def test_pagination_binds_cursor_to_actor_query_and_expiry(env):
    async with browser(env) as c:
        await c.post(BASE+'/users',json={'email':'next@gmail.com','role':'user'},headers=headers(env))
        first=(await c.get(BASE+'/users?page_size=1')).json()['data']
        token=first['next_page_token']; assert token
        second=(await c.get(BASE+'/users',params={'page_size':1,'page_token':token})).json()['data']
        assert first['users'][0]['id']!=second['users'][0]['id']
        assert (await c.get(BASE+'/resources',params={'page_size':1,'page_token':token})).status_code==400
        env[4][0]+=601
        assert (await c.get(BASE+'/users',params={'page_size':1,'page_token':token})).status_code==400

async def test_resource_cas_and_upstream_auth_boundary(env):
    path=BASE+'/resources/ga4-main/ga4_property/123'
    async with browser(env,False) as c:
        assert (await c.put(path,json={'expected_revision':0,'published':True},headers=headers(env))).status_code==401
        assert not env[5]
    async with browser(env) as c:
        assert (await c.put(path,json={'published':True},headers=headers(env))).status_code==428
        r=await c.put(path,json={'expected_revision':0,'published':True},headers=headers(env))
        assert r.status_code==200,r.text
        assert r.json()['data']['display_name']=='Fixture property'
        assert r.json()['data']['revision']==1
        assert (await c.put(path,json={'expected_revision':0,'published':False},headers=headers(env))).status_code==409
        assert (await c.put(path.replace('123','0123'),json={'expected_revision':0,'published':True},headers=headers(env))).status_code==422

async def test_body_bound_and_mutation_headers(env):
    async with browser(env) as c:
        for absent in ['Origin','X-CSRF-Token','Idempotency-Key']:
            h=headers(env); del h[absent]
            assert (await c.post(BASE+'/users',json={'email':'new@gmail.com','role':'user'},headers=h)).status_code in (400,403)
        assert (await c.post(BASE+'/users',content='x'*(256*1024+1),headers={**headers(env),'Content-Type':'application/json'})).status_code==413

async def test_definition_import_publish_history_and_unknown_fields(env):
    from tool_contracts import ROOT
    document=json.loads((ROOT/'config/examples/company-definition.json').read_text())
    async with browser(env) as c:
        bad=await c.post(BASE+'/definition-versions',json={**document,'unexpected':True},headers=headers(env))
        assert bad.status_code==400
        imported=await c.post(BASE+'/definition-versions',json=document,headers=headers(env))
        assert imported.status_code==201,imported.text
        version=imported.json()['data']['version_id']
        found=await c.get(BASE+'/definition-versions/'+version)
        assert found.json()['data']['document']==document
        endpoint=BASE+'/definition-streams/company/publications'
        body={'version_id':version,'expected_revision':0,'action':'publish'}
        h=headers(env)
        published=await c.post(endpoint,json=body,headers=h)
        assert published.status_code==200,published.text
        assert (await c.post(endpoint,json=body,headers=h)).json()==published.json()
        assert (await c.post(endpoint,json=body,headers=headers(env))).status_code==409
        history=(await c.get(endpoint)).json()['data']
        assert history['publication_revision']==1 and history['current_version_id']==version
        assert len(history['publications'])==1
        assert (await c.post(endpoint,json={**body,'version_id':None,'expected_revision':1,'action':'unpublish'},headers=headers(env))).status_code==200
        assert (await c.get(BASE+'/definition-versions/'+str(uuid4()))).status_code==404

async def test_nonpublic_definition_target_rejected(env):
    from tool_contracts import ROOT
    document=json.loads((ROOT/'config/examples/ga4-definition.json').read_text())
    async with browser(env) as c:
        r=await c.post(BASE+'/definition-versions',json=document,headers=headers(env))
        assert r.status_code==404,r.text
        assert not any(bucket=='definition_versions' for bucket,key in env[0].docs)

@pytest.mark.parametrize('decision',['approve','reject'])
async def test_pending_identity_binding_revision_and_decision(env,decision):
    identity=env[1];session=env[2]
    uid=identity.invite(session['session'],session['csrf'],ORIGIN,'external@example.net','user')
    pending=identity.login_verified({**ADMIN,'sub':'external','email':'external@example.net'})
    cid=pending['candidate_id']
    async with browser(env) as c:
        listed=(await c.get(BASE+'/identity-bindings')).json()['data']['identity_bindings']
        assert listed[0]['candidate_id']==cid and listed[0]['sub']=='external'
        path=BASE+'/identity-bindings/'+cid+'/'+decision
        assert (await c.post(path,json={},headers=headers(env))).status_code==428
        assert (await c.post(path,json={'expected_user_revision':2},headers=headers(env))).status_code==409
        response=await c.post(path,json={'expected_user_revision':1},headers=headers(env))
        assert response.status_code==200,response.text
        assert (await c.get(BASE+'/identity-bindings')).json()['data']['identity_bindings']==[]
        assert env[0].docs[('binding_candidates',cid)]['status']==('approved' if decision=='approve' else 'rejected')
        event=next(row['event'] for (bucket,key),row in env[0].docs.items() if bucket=='audit_outbox' and row['event']['action']=='binding_'+decision)
        assert event['revision']==2
        if decision=='approve':
            assert response.json()['data']['user']['status']=='active'
            assert 'sub' not in response.text

async def test_cursor_other_admin_and_current_role_checks(env):
    identity,session=env[1],env[2]
    uid=identity.invite(session['session'],session['csrf'],ORIGIN,'second@gmail.com','admin')
    second=identity.login_verified({**ADMIN,'sub':'second','email':'second@gmail.com'})
    async with browser(env) as c:
        token=(await c.get(BASE+'/users?page_size=1')).json()['data']['next_page_token']
        c.cookies.set('__Host-bridge_session',second['session'])
        assert (await c.get(BASE+'/users',params={'page_size':1,'page_token':token})).status_code==400
        identity.update_user(session['session'],session['csrf'],ORIGIN,uid,2,role='user')
        assert (await c.get(BASE+'/users')).status_code in (401,403)

async def test_resource_without_reader_and_safe_failure(env):
    env=list(env);env[-1]=Starlette(routes=admin_routes(env[3],DefinitionStore()))
    async with browser(env) as c:
        r=await c.put(BASE+'/resources/ga4-main/ga4_property/123',json={'expected_revision':0,'published':True},headers=headers(env))
        assert r.status_code==503 and r.json()['error']['code']=='UPSTREAM_UNAVAILABLE'
        def broken(callback): raise RuntimeError('private-secret-error')
        env[0].atomic=broken
        r=await c.get(BASE+'/users')
        assert r.status_code==503 and 'private-secret-error' not in r.text

@pytest.mark.parametrize('action',[None,[],{},1,True])
async def test_publication_action_schema_rejected_before_dispatch(env,action):
    async with browser(env) as c:
        r=await c.post(BASE+'/definition-streams/company/publications',json={'version_id':None,'expected_revision':0,'action':action},headers=headers(env))
        assert r.status_code==422,r.text

async def test_existing_resource_can_be_unpublished_and_replayed_without_upstream(env):
    path=BASE+'/resources/ga4-main/ga4_property/123'
    async with browser(env) as c:
        first=await c.put(path,json={'expected_revision':0,'published':True},headers=headers(env))
        assert first.status_code==200 and env[5]==['123']
        body={'expected_revision':1,'published':False};h=headers(env)
        stopped=await c.put(path,json=body,headers=h)
        assert stopped.status_code==200 and stopped.json()['data']['published'] is False
        assert (await c.put(path,json=body,headers=h)).json()==stopped.json()
        assert env[5]==['123']

async def test_admin_audit_identifies_changed_target_and_revision_without_pii(env):
    async with browser(env) as c:
        r=await c.post(BASE+'/users',json={'email':'audit-target@gmail.com','role':'user'},headers=headers(env))
        uid=r.json()['data']['user']['id']
        r=await c.patch(BASE+'/users/'+uid,json={'expected_revision':1,'status':'suspended'},headers=headers(env))
        assert r.status_code==200
    events=[row['event'] for (bucket,key),row in env[0].docs.items() if bucket=='audit_outbox']
    assert len(events)==2
    for event in events:
        assert event['target_id']==uid
        assert event['revision']==(1 if event['action']=='user_invite' else 2)
        assert 'audit-target@gmail.com' not in json.dumps(event)


async def test_resource_candidates_use_admin_bound_cursor_without_publication(env):

    store, identity, session, executor, clock, _, _ = env
    calls = []

    async def reader(size, position):
        calls.append((size, position))
        id = "123" if position is None else "456"
        return [{"resource_ref": {"connector_id": "ga4-main", "kind": "ga4_property",
                                   "external_id": "properties/" + id},
                 "display_name": "Fixture " + id, "account_name": "Fixture Account"}], (
                    {"token": "fixture-upstream", "offset": 0} if position is None else None
                 )

    app = Starlette(routes=admin_routes(executor, DefinitionStore(now=lambda:clock[0]), candidate_reader=reader))
    env = (*env[:-1], app)
    external_path = BASE + "/resource-candidates"
    async with browser(env, auth=False) as anonymous:
        assert (await anonymous.get(external_path)).status_code == 401
        assert not calls
    async with browser(env) as admin:
        first = await admin.get(external_path, params={"page_size": 1})
        assert first.status_code == 200, first.text
        data = first.json()["data"]
        assert data["resource_candidates"][0]["published"] is False
        assert data["resource_candidates"][0]["revision"] == 0
        cursor = data["next_page_token"]
        assert cursor != "fixture-upstream" and cursor
        second = await admin.get(external_path, params={"page_size": 1, "page_token": cursor})
        assert second.json()["data"]["resource_candidates"][0]["resource_ref"]["external_id"] == "properties/456"
        assert second.json()["data"]["next_page_token"] is None
        assert (await admin.get(BASE + "/resources")).json()["data"]["resources"] == []
        assert (await admin.get(external_path, params={"page_size": 2, "page_token": cursor})).status_code == 400
    assert calls == [(1, None), (1, {"token": "fixture-upstream", "offset": 0})]


async def test_preview_binds_diff_to_current_publication_revision(env):
    async with browser(env) as admin:
        source = {"schema_version": "1.0", "document_kind": "company",
                  "company": {"name": "First", "business_context": "Original"}}
        first = (await admin.post(BASE + "/definition-versions", json=source, headers=headers(env))).json()["data"]
        publication = BASE + "/definition-streams/company/publications"
        response = await admin.post(publication, json={"version_id": first["version_id"],
                                    "expected_revision": 0, "action": "publish"}, headers=headers(env))
        assert response.status_code == 200
        source["company"]["business_context"] = "Revised"
        second = (await admin.post(BASE + "/definition-versions", json=source, headers=headers(env))).json()["data"]
        preview = BASE + "/definition-versions/" + second["version_id"] + "/preview"
        assert (await admin.get(preview, params={"expected_revision": 0})).status_code == 409
        response = await admin.get(preview, params={"expected_revision": 1})
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["base_revision"] == 1
        assert data["changed"] == [{"pointer": "/company/business_context", "before": "Original", "after": "Revised"}]
        assert (await admin.get(publication)).json()["data"]["current_version_id"] == first["version_id"]


async def test_inventory_snapshot_validates_target_and_retains_uploaded_fact(env):
    from tool_contracts import ROOT

    tool = "ga4_list_observed_events"
    example = json.loads((ROOT / "config/examples/mcp-exchanges.json").read_text())[tool]["output"]["data"]
    pid = example["property_id"]
    body = {"resource_ref": {"connector_id": "ga4-main", "kind": "ga4_property",
                             "external_id": "properties/" + pid}, "tool_name": tool, "payload": example}
    path = BASE + "/inventory-snapshots"
    async with browser(env) as admin:
        assert (await admin.post(path, json=body, headers=headers(env))).status_code == 404
        publication = BASE + "/resources/ga4-main/ga4_property/" + pid
        assert (await admin.put(publication, json={"published": True, "expected_revision": 0},
                                headers=headers(env))).status_code == 200
        wrong = {**body, "payload": {**example, "property_id": "999"}}
        assert (await admin.post(path, json=wrong, headers=headers(env))).status_code == 422
        key = headers(env)
        saved = await admin.post(path, json=body, headers=key)
        assert saved.status_code == 201, saved.text
        assert (await admin.post(path, json=body, headers=key)).json() == saved.json()
        snapshot_id = saved.json()["data"]["snapshot_id"]
        listing = (await admin.get(path, params={"property_id": pid})).json()["data"]["inventory_snapshots"]
        assert [row["snapshot_id"] for row in listing] == [snapshot_id]
        assert "payload" not in listing[0]
        snapshot = (await admin.get(path + "/" + snapshot_id)).json()["data"]
        assert snapshot["payload"] == example
        assert snapshot["source"] == "uploaded"
        assert not any(bucket == "definition_versions" for bucket, _ in env[0].docs)


async def test_unpublished_draft_remains_listable_without_changing_the_pointer(env):
    async with browser(env) as admin:
        doc = {"schema_version": "1.0", "document_kind": "company",
               "company": {"name": "Draft", "business_context": "Example"}}
        path = BASE + "/definition-versions"
        response = await admin.post(path, json=doc, headers=headers(env))
        version = response.json()["data"]["version_id"]
        invalid = await admin.post(path, json={**doc, "schema_version": "3.0"}, headers=headers(env))
        assert invalid.status_code == 422
        assert invalid.json()["error"]["details"] == [{
            "code": "SCHEMA_MISMATCH", "json_pointer": "/schema_version",
            "message": "指定された定義書の形式に一致しません。",
        }]
    async with browser(env) as admin:
        data = (await admin.get(path, params={"stream_key": "company"})).json()["data"]
        assert data["current_version_id"] is None
        assert [(row["version_id"], row["published_before"]) for row in data["definition_versions"]] == [(version, False)]
        view = await admin.get(path + "/" + version + "/preview", params={"expected_revision": 0})
        assert view.json()["data"]["entry_count"] == 0


async def test_approval_hides_other_candidates_for_same_invitation(env):
    _, identity, session, _, _, _, _ = env
    email = "second@example.com"
    identity.invite(session["session"], session["csrf"], ORIGIN, email, "user")
    claims = {"iss": "https://accounts.google.com", "email": email, "email_verified": True}
    first = identity.login_verified({**claims, "sub": "first-fixture"})
    identity.login_verified({**claims, "sub": "second-fixture"})
    path = BASE + "/identity-bindings"
    async with browser(env) as admin:
        before = (await admin.get(path)).json()["data"]["identity_bindings"]
        assert len(before) == 2
        revision = before[0]["user_revision"]
        result = await admin.post(path + "/" + first["candidate_id"] + "/approve",
                                  json={"expected_user_revision": revision}, headers=headers(env))
        assert result.status_code == 200, result.text
        after = (await admin.get(path)).json()["data"]["identity_bindings"]
        assert after == []


async def test_connection_change_is_revision_checked_and_audited(env):
    path = BASE + "/connections/ga4-main"
    async with browser(env) as client:
        current = await client.get(path)
        assert current.status_code == 200
        assert current.json()["data"]["enabled"] is True
        body = {"enabled": False, "expected_revision": 0}
        changed = await client.put(path, json=body, headers=headers(env))
        assert changed.status_code == 200, changed.text
        assert changed.json()["data"]["revision"] == 1
        assert (await client.get(path)).json()["data"]["enabled"] is False
        assert (await client.put(path, json=body, headers=headers(env))).status_code == 409
    assert any(row["event"]["action"] == "connection_update"
               for (bucket, _), row in env[0].docs.items() if bucket == "audit_outbox")


async def test_register_bigquery_connection_uses_deployment_profile(env):
    store, _, _, executor, clock, _, _ = env
    profile = {"execution_project": "billing-project", "location": "asia-northeast1",
               "free_account": "free@test-project.iam.gserviceaccount.com",
               "fixed_account": "fixed@test-project.iam.gserviceaccount.com",
               "maximum_bytes_billed": 10485760, "source_project": "source-project",
               "source_dataset": "synthetic", "views": ["source-project.public.sales"]}
    app = Starlette(routes=admin_routes(executor, DefinitionStore(), connection_profiles={"sandbox": profile}))
    async with browser((*env[:-1], app)) as c:
        path = BASE + "/connections"
        assert (await c.get(path)).json()["data"]["profiles"] == ["sandbox"]
        body = {"id": "bq-a", "profile": "sandbox"}
        assert (await c.post(path, json={**body, "id": PROBE_ID}, headers=headers(env))).status_code == 422
        assert (await c.post(path, json={**body, "free_account": "injected"}, headers=headers(env))).status_code == 400
        response = await c.post(path, json=body, headers=headers(env))
        assert response.status_code == 201
        assert response.json()["data"]["enabled"] is False
        assert (await c.post(path, json=body, headers=headers(env))).status_code == 409
        assert (await c.post(path, json={**body,"id":"bq-b"}, headers=headers(env))).status_code == 409
        assert {item["id"] for item in (await c.get(path)).json()["data"]["connections"]} == {"ga4-main", PROBE_ID, "bq-a"}
        stored = store.atomic(lambda tx: tx.get("connections", "bq-a"))
        assert stored["execution_project"] == "billing-project" and stored["published_views"] == []


async def test_view_reconciliation_is_admin_only_and_retriable(env):
    store, _, _, executor, _, _, _ = env
    view = "source-project.public.sales"
    config = {"kind":"bigquery", "enabled":True, "revision":1, "scope_revision":0, "acl_state":"verified",
              "source_project":"source-project", "source_dataset":"synthetic", "views":[view], "published_views":[]}
    store.atomic(lambda tx: tx.put("connections", "sales", config))
    calls = []
    async def reconcile(connection, target, publish, authorize):
        assert authorize()
        calls.append(target)
        return publish if len(calls) > 1 else not publish
    app = Starlette(routes=admin_routes(executor, DefinitionStore(), view_reconciler=reconcile))
    path = BASE + "/connections/sales/views"
    async with browser((*env[:-1], app)) as c:
        h = headers(env)
        body = {"view":view,"published":True,"expected_revision":0}
        assert (await c.put(path, json=body, headers={"Idempotency-Key": h["Idempotency-Key"]})).status_code == 403
        assert calls == []
        assert (await c.put(path, headers=h, json=body)).status_code == 503
        assert store.atomic(lambda tx:tx.get("connections","sales"))["acl_state"] == "pending"
        # A reloaded admin page has a new idempotency key. Resume the same pending intent.
        h = headers(env)
        result = await c.put(path, headers=h, json=body)
        assert result.status_code == 200, result.text
        assert result.json()["data"]["published_views"] == [view]
        assert (await c.put(path, headers=h, json=body)).status_code == 200
        assert len(calls) == 2


async def test_saved_query_management_pins_preview_and_publication(env):
    store, _, _, executor, _, _, _ = env
    cfg = {"kind":"bigquery","enabled":True,"execution_project":"billing-project","location":"asia-northeast1",
           "maximum_bytes_billed":10485760,"fixed_account":"fixed"}
    store.atomic(lambda tx:tx.put("connections","sales",cfg))
    previews = []
    async def preview(config, job_id, query):
        previews.append(job_id)
        return {"rows":[],"estimated_bytes":10}
    app = Starlette(routes=admin_routes(executor, DefinitionStore(), query_previewer=preview))
    async with browser((*env[:-1],app)) as c:
        path = BASE + "/connections/sales/queries/total"
        data = {"expected_revision":0,"description":"Total","sql":"SELECT @n","parameters":{"n":"INT64"}}
        draft = await c.put(path, json=data, headers=headers(env))
        assert draft.status_code == 200, draft.text
        v = draft.json()["data"]["draft_version"]
        h = headers(env)
        body = {"version":v,"values":{"n":1}}
        assert (await c.post(path+"/preview", json=body, headers=h)).json()["data"]["estimated_bytes"] == 10
        assert (await c.post(path+"/preview", json=body, headers=h)).status_code == 200
        assert len(set(previews)) == 1
        pub = await c.post(path+"/publish", json={"version":v,"expected_revision":1}, headers=headers(env))
        assert pub.json()["data"]["published_version"] == v
        rev = pub.json()["data"]["revision"]
        stale = await c.post(path+"/unpublish", json={"expected_revision":rev-1}, headers=headers(env))
        assert stale.status_code == 409
        h = headers(env)
        withdrawn = await c.post(path+"/unpublish", json={"expected_revision":rev}, headers=h)
        assert withdrawn.status_code == 200, withdrawn.text
        assert withdrawn.json()["data"]["published_version"] is None
        assert withdrawn.json()["data"]["draft_version"] == v
        assert (await c.post(path+"/unpublish", json={"expected_revision":rev}, headers=h)).json() == withdrawn.json()


async def test_company_membership_admin_route_and_revision(env):
    async with browser(env) as c:
        path = BASE + "/companies/x"
        assert (await c.put(path, json={"name":"X","expected_revision":0}, headers=headers(env))).status_code == 200
        resource = {"connection_id":"ga4-main","kind":"ga4_property","external_id":"properties/123"}
        body = {"resource":resource,"linked":True,"expected_revision":1}
        assert (await c.put(path+"/resources",json=body,headers=headers(env))).status_code == 404
        env[0].atomic(lambda tx:tx.put("resources","123",{"published":True,"display_name":"Demo"}))
        assert (await c.put(path+"/resources",json=body,headers=headers(env))).status_code == 200
        listing = (await c.get(BASE+"/companies")).json()["data"]
        assert listing["companies"][0]["resources"] == [resource]
        assert listing["published"] == [resource]


async def test_completed_view_key_cannot_freeze_a_different_change(env):
    store, _, _, executor, _, _, _ = env
    target = "source-project.pub.sales"
    cfg = {"kind":"bigquery","enabled":True,"revision":1,"acl_state":"verified","scope_revision":0,
           "published_views":[],"views":[target]}
    store.atomic(lambda tx:tx.put("connections","sales",cfg))
    calls = []
    async def reconcile(row, view, publish, authorize):
        calls.append(publish)
        return publish
    app = Starlette(routes=admin_routes(executor, DefinitionStore(), view_reconciler=reconcile))
    async with browser((*env[:-1],app)) as c:
        headers_ = headers(env)
        url = BASE+"/connections/sales/views"
        assert (await c.put(url,headers=headers_,json={"view":target,"published":True,"expected_revision":0})).status_code == 200
        assert (await c.put(url,headers=headers_,json={"view":target,"published":False,"expected_revision":1})).status_code == 409
    assert calls == [True]
    assert store.atomic(lambda tx:tx.get("connections","sales"))["acl_state"] == "verified"


async def test_release_probe_defaults_to_disabled_and_reserves_its_id(env):
    path = BASE + "/connections"
    probe = {"id": PROBE_ID, "kind": "release_probe", "enabled": False, "revision": 0}
    async with browser(env) as client:
        assert probe in (await client.get(path)).json()["data"]["connections"]
        detail = path + "/" + PROBE_ID
        assert (await client.get(detail)).json()["data"] == probe
        changed = await client.put(detail, json={"enabled": True, "expected_revision": 0},
                                   headers=headers(env))
        assert changed.status_code == 200
        assert (await client.get(detail)).json()["data"] == {**probe, "enabled": True, "revision": 1}


async def test_old_release_probe_named_bigquery_remains_manageable(env):
    path = BASE + "/connections/release-probe"
    env[0].atomic(lambda tx: tx.put("connections", "release-probe",
                                   {"kind": "bigquery", "enabled": True, "revision": 1}))
    async with browser(env) as client:
        row = (await client.get(path)).json()["data"]
        assert row["kind"] == "bigquery" and row["enabled"]
        changed = await client.put(path, json={"expected_revision": 1, "enabled": False}, headers=headers(env))
        assert changed.status_code == 200
        assert not env[0].atomic(lambda tx: tx.get("connections", "release-probe"))["enabled"]


async def test_semantic_definition_admin_workflow(env):
    store = env[0]
    view = "demo-project.sales.orders"
    config = {"kind": "bigquery", "enabled": True, "acl_state": "verified", "scope_revision": 1,
              "free_account": "free", "views": [view], "published_views": [view]}
    store.atomic(lambda tx: tx.put("connections", "sales", config))
    doc = {"schema_version": "2.0", "scope": "resource", "connection_id": "sales",
           "target": {"kind": "bigquery_view", "external_id": view}, "grain": "注文1件", "keys": ["id"],
           "metrics": [{"id": "sales", "meaning": "税抜売上", "field": "amount", "aggregation": "sum",
                        "unit": "JPY", "effective_period": {"start": "2026-01-01", "end": None}}]}
    async with browser(env) as c:
        versions = BASE + "/definition-versions"
        invalid = await c.post(versions, json={**doc, "unexpected": True}, headers=headers(env))
        assert invalid.status_code == 400, invalid.text
        nested = await c.post(versions, json={**doc, "target": {**doc["target"], "unexpected": True}},
                              headers=headers(env))
        assert nested.status_code == 400, nested.text
        assert nested.json()["error"]["details"][0]["json_pointer"] == "/target"
        first = await c.post(versions, json=doc, headers=headers(env))
        assert first.status_code == 201, first.text
        stream = first.json()["data"]["stream_key"]
        version = first.json()["data"]["version_id"]
        assert (await c.get(BASE + "/semantic-streams")).json()["data"]["semantic_streams"] == [{
            "stream_key": stream, "scope": "resource", "connection_id": "sales", "target": doc["target"]}]
        assert (await c.get(versions + "/" + version)).json()["data"]["document"] == doc
        preview = await c.get(versions + "/" + version + "/preview", params={"expected_revision": 0})
        assert preview.json()["data"]["target"] == doc["target"]
        assert preview.json()["data"]["entry_count"] == 1
        assert preview.json()["data"]["warnings"] == []
        path = BASE + "/definition-streams/" + stream + "/publications"
        publish = {"version_id": version, "expected_revision": 0, "action": "publish"}
        assert (await c.post(path, json=publish, headers=headers(env))).status_code == 200
        assert (await c.post(path, json=publish, headers=headers(env))).status_code == 409
        listing = (await c.get(versions, params={"stream_key": stream})).json()["data"]
        assert listing["current_version_id"] == version
        assert listing["definition_versions"][0]["published_before"] is True
        history = (await c.get(path)).json()["data"]
        assert history["publications"][0]["version_id"] == version
        assert history["publication_revision"] == 1
        conn_doc = {"schema_version": "2.0", "scope": "connection", "connection_id": "sales",
                    "defaults": {"currency": "JPY"}}
        other = await c.post(versions, json=conn_doc, headers=headers(env))
        assert other.status_code == 201, other.text
        first_page = (await c.get(BASE + "/semantic-streams", params={"page_size": 1})).json()["data"]
        second_page = (await c.get(BASE + "/semantic-streams", params={
            "page_size": 1, "page_token": first_page["next_page_token"]})).json()["data"]
        assert second_page["next_page_token"] is None
        assert {p["semantic_streams"][0]["stream_key"] for p in (first_page, second_page)} == {
            stream, other.json()["data"]["stream_key"]}
        store.atomic(lambda tx: tx.put("connections", "sales", {**config, "enabled": False}))
        assert (await c.get(BASE + "/semantic-streams")).json()["data"]["semantic_streams"] == []
        assert (await c.get(path)).status_code == 404
