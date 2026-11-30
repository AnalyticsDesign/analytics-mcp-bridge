"""Admin HTTP adapters. Authorization, mutations and audits share one transaction."""
import asyncio
from datetime import datetime, timezone
from company_resources import CompanyResources, RELEASE_PROBE_ID
from bigquery_queries import SavedQueries, _key as query_key
from bigquery_publication import BigQueryPublication
from functools import wraps
import json
import re
from uuid import UUID, uuid4

from jsonschema import ValidationError
from starlette.responses import JSONResponse
from starlette.routing import Route
from definition_store import DefinitionError
from mutation_executor import AdminError
from oauth_core import OAuthError
from tool_contracts import ToolContracts, ToolFailure
from operation_store import resource_ref, utc_timestamp

BASE='/api/admin/v1'
COOKIE='__Host-bridge_session'
MAX_BODY=256*1024
DEFAULT_CONNECTIONS = {
    "ga4-main": {"kind": "ga4", "enabled": True, "revision": 0},
    RELEASE_PROBE_ID: {"kind": "release_probe", "enabled": False, "revision": 0},
}


def _header(request,name):
    values=request.headers.getlist(name)
    if len(values)>1: raise AdminError('INVALID_ARGUMENT',400)
    return values[0] if values else None


def _pairs(items):
    result={}
    for key,value in items:
        if key in result: raise ValueError('duplicate')
        result[key]=value
    return result


def _constant(value): raise ValueError('nonfinite')


async def _body(request):
    if (_header(request,'content-type') or '').split(';',1)[0].strip().lower()!='application/json':
        raise AdminError('INVALID_ARGUMENT',422)
    raw=b''
    async for piece in request.stream():
        if len(raw)+len(piece)>MAX_BODY: raise AdminError('DOCUMENT_TOO_LARGE',413)
        raw+=piece
    try:
        data=json.loads(raw.decode('utf-8'),object_pairs_hook=_pairs,parse_constant=_constant)
        if not isinstance(data,dict): raise ValueError()
        # Also reject JSON numbers overflowing to infinity.
        json.dumps(data,allow_nan=False)
    except (ValueError,UnicodeError,RecursionError): raise AdminError('INVALID_ARGUMENT',422) from None
    return data,raw


def _shape(data,allowed,required=()):
    if set(data)-set(allowed): raise AdminError('INVALID_ARGUMENT',400)
    if not set(required)<=set(data): raise AdminError('INVALID_ARGUMENT',422)


def _revision(data,key='expected_revision'):
    if key not in data: raise AdminError('PRECONDITION_REQUIRED',428)
    value=data[key]
    if type(value) is not int or value<0: raise AdminError('INVALID_ARGUMENT',422)
    return value


def _uuid(value):
    try:
        if not isinstance(value,str) or str(UUID(value))!=value: raise ValueError()
    except (ValueError,AttributeError): raise AdminError('INVALID_ARGUMENT',422) from None
    return value


def _user(uid,row):
    return {'id':uid,'email':row['invitation_email'],'role':row['role'],
        'status':row['status'] if row['binding_status']=='bound' or row['status']=='suspended' else 'invited',
        'revision':row['revision']}


def _safe(endpoint):
    @wraps(endpoint)
    async def wrapped(request):
        details=[]
        try: return await endpoint(request)
        except AdminError as exc: code,status,details=exc.code,exc.status,list(exc.details)
        except OAuthError as exc:
            code,status={'revision_conflict':('REVISION_CONFLICT',409),'invitation_exists':('INVITATION_EXISTS',409),
                'last_admin':('LAST_ADMIN',409),'access_denied':('FORBIDDEN',403),
                'invalid_identity':('INVALID_ARGUMENT',422),'invalid_request':('INVALID_ARGUMENT',422)}.get(exc.code,('FORBIDDEN',403))
        except (DefinitionError,ToolFailure) as exc:
            if isinstance(exc,DefinitionError): details=list(exc.details)
            code,status={'RESOURCE_NOT_ALLOWED':('RESOURCE_NOT_ALLOWED',404),'REVISION_CONFLICT':('REVISION_CONFLICT',409),
                'DOCUMENT_TOO_LARGE':('DOCUMENT_TOO_LARGE',413),'INVALID_DEFINITION':('INVALID_DEFINITION',422),
                'INVALID_ARGUMENT':('INVALID_ARGUMENT',422),'INVALID_PUBLICATION':('INVALID_PUBLICATION',422),'ROLLBACK_NOT_ALLOWED':('ROLLBACK_NOT_ALLOWED',422),
                'VERSION_UNAVAILABLE':('VERSION_UNAVAILABLE',409),
                'UPSTREAM_INVALID_ARGUMENT':('UPSTREAM_INVALID_ARGUMENT',422),
                'UPSTREAM_PERMISSION_DENIED':('UPSTREAM_PERMISSION_DENIED',403),
                'UPSTREAM_UNAVAILABLE':('UPSTREAM_UNAVAILABLE',503)}.get(exc.code,('STORE_UNAVAILABLE',503))
        except Exception: code,status='STORE_UNAVAILABLE',503
        return JSONResponse({'request_id':str(uuid4()),'error':{'code':code,'message':code,'details':details}},status_code=status,
            headers={'Cache-Control':'no-store'})
    return wrapped


def _definition_issues(errors, root_schema):
    for error in errors:
        if error.validator == 'oneOf' and isinstance(error.instance,dict):
            # 定義書の種類と項目の種類を識別し、不一致の別schemaを診断から外す。
            matching=set()
            for index,schema in enumerate(error.validator_value):
                ref = schema.get('$ref', '')
                if ref.startswith('#/$defs/'):
                    schema = root_schema['$defs'][ref.removeprefix('#/$defs/')]
                for field in ('document_kind','scope','kind'):
                    constant=schema.get('properties',{}).get(field,{}).get('const')
                    if constant is not None and constant==error.instance.get(field):
                        matching.add(index)
                        break
            if matching:
                yield from _definition_issues(
                    (child for child in error.context if child.relative_schema_path[0] in matching), root_schema)
                continue
        yield error


def _definition_details(errors):
    details=[]
    for error in errors[:20]:
        pointer=''.join('/'+str(item).replace('~','~0').replace('/','~1') for item in error.absolute_path)
        message='許可されていない項目が含まれています。' if error.validator=='additionalProperties' else '指定された定義書の形式に一致しません。'
        details.append({'code':'UNKNOWN_FIELD' if error.validator=='additionalProperties' else 'SCHEMA_MISMATCH',
                        'json_pointer':pointer,'message':message})
    return details


def admin_routes(executor,definitions,*,resource_reader=None,candidate_reader=None,preview_reader=None,connection_profiles=None,view_reconciler=None,query_previewer=None):
    identity=executor.identity
    contracts=ToolContracts()
    async def read(request,callback):
        return await asyncio.to_thread(executor.read,request.cookies.get(COOKIE),callback)
    async def mutate(request,body,apply,action,fields=(),status=200,event_target=None,audit_metadata=None):
        result=await asyncio.to_thread(executor.run,request.cookies.get(COOKIE),_header(request,'x-csrf-token'),
            _header(request,'origin'),action=action,target=request.url.path,body=body,
            key=_header(request,'idempotency-key'),apply=apply,changed_fields=fields,event_target=event_target,audit_metadata=audit_metadata)
        return JSONResponse(result,status_code=status,headers={'Cache-Control':'no-store'})
    def success(data):
        return JSONResponse({'request_id':str(uuid4()),'data':data},headers={'Cache-Control':'no-store'})
    def credentials(request): return request.cookies.get(COOKIE),_header(request,'x-csrf-token'),_header(request,'origin')

    def page_position(request,tx,actor,*,filters=None):
        try: query=_pairs(request.query_params.multi_items())
        except ValueError: raise AdminError('INVALID_ARGUMENT',400) from None
        filters=filters or {}
        _shape(query,{'page_size','page_token'}|set(filters))
        raw_size=query.get('page_size','50')
        if not re.fullmatch('[1-9][0-9]{0,2}',raw_size) or not 1<=int(raw_size)<=100: raise AdminError('INVALID_ARGUMENT',422)
        size=int(raw_size); after=None
        binding={'path':request.url.path,'page_size':size,**filters}
        if 'page_token' in query:
            try: token=_uuid(query['page_token'])
            except AdminError: raise AdminError('INVALID_CURSOR',400) from None
            cursor=tx.get('admin_cursors',token)
            if (not cursor or cursor['actor']!=actor or cursor['query']!=binding or cursor['expires_at']<=executor.now()):
                raise AdminError('INVALID_CURSOR',400)
            after=cursor['after']
        return size, after, binding

    def save_cursor(tx,actor,binding,position):
        token=str(uuid4())
        tx.put('admin_cursors',token,{'actor':actor,'query':binding,'after':position,'expires_at':executor.now()+600})
        return token

    def page(request,tx,actor,bucket,field,convert,*,where=None,extra=None,filters=None):
        size,after,binding=page_position(request,tx,actor,filters=filters)
        rows=tx.scan(bucket,limit=size+1,after=after,where=where)
        items=[convert(key,row) for key,row in rows[:size]]
        data={field:[item for item in items if item is not None],'next_page_token':None}
        if len(rows)>size:
            data['next_page_token']=save_cursor(tx,actor,binding,rows[size-1][0])
        if extra: data.update(extra)
        return data

    profiles = connection_profiles or {}

    @_safe
    async def connections(request):
        def listing(tx, actor):
            rows = tx.scan("connections", limit=100)
            entries = {key: {"id": key, "kind": row["kind"], "revision": row["revision"],
                             "enabled": row["enabled"]} for key, row in rows}
            probe = tx.get("release_probes", RELEASE_PROBE_ID)
            if probe:
                entries[RELEASE_PROBE_ID] = {"id": RELEASE_PROBE_ID, **probe}
            for key, defaults in DEFAULT_CONNECTIONS.items():
                entries.setdefault(key, {"id": key, **defaults})
            return {"connections": list(entries.values()), "profiles": sorted(profiles)}

        if request.method == "GET":
            return success(await read(request, listing))
        await read(request, lambda tx, actor: None)
        body, _ = await _body(request)
        _shape(body, {"id", "profile"}, {"id", "profile"})
        key, profile = body["id"], body["profile"]
        if (not isinstance(key, str) or not re.fullmatch("[a-z][a-z0-9_-]{0,62}", key)
                or not isinstance(profile, str) or profile not in profiles):
            raise AdminError("INVALID_ARGUMENT", 422)

        def register(tx, actor):
            if key in DEFAULT_CONNECTIONS or tx.get("connections", key) or tx.get("connection_profiles", profile):
                raise AdminError("REVISION_CONFLICT", 409)
            config = profiles[profile]
            row = {**config, "kind": "bigquery", "profile": profile, "enabled": False, "revision": 1,
                   "acl_state": "verified", "scope_revision": 0, "published_views": []}
            tx.put("connections", key, row)
            tx.put("connection_profiles", profile, {"connection_id": key})
            return {"id": key, "kind": "bigquery", "enabled": False, "revision": 1}

        return await mutate(request, body, register, "connection_update", status=201, event_target=key)

    @_safe
    async def companies(request):
        def listing(tx, actor):
            return {**page(request, tx, actor, "companies", "companies", lambda key, row: {"id": key, **row}),
                    "published": CompanyResources.published(tx)}
        if request.method == "GET":
            return success(await read(request, listing))
        await read(request, lambda tx, actor: None)
        company = request.path_params["company"]
        if not re.fullmatch("[a-z][a-z0-9_-]{0,62}", company):
            raise AdminError("INVALID_ARGUMENT", 422)
        body, _ = await _body(request)
        revision = _revision(body)
        if "membership" in request.path_params:
            if request.path_params["membership"] != "resources":
                raise AdminError("NOT_FOUND", 404)
            _shape(body, {"resource", "linked", "expected_revision"}, {"resource", "linked"})
            apply = lambda tx, actor: CompanyResources.link(tx, company, body["resource"], body["linked"], revision)
        else:
            _shape(body, {"name", "expected_revision"}, {"name"})
            apply = lambda tx, actor: CompanyResources.save(tx, company, body["name"], revision)
        return await mutate(request, body, apply, "company_update", event_target=company)

    @_safe
    async def saved_query(request):
        connection = request.path_params["connection_id"]
        query_id = request.path_params["query_id"]
        key = query_key(connection, query_id)
        def fetch(tx, actor):
            row = tx.get("bq_queries", key)
            if not row:
                raise AdminError("NOT_FOUND", 404)
            draft = tx.get("bq_query_versions", row["draft_version"])
            return {**row, "draft": {field: draft[field] for field in ("description", "sql", "parameters")}}
        if request.method == "GET":
            return success(await read(request, fetch))
        await read(request, lambda tx, actor: None)
        body, _ = await _body(request)
        action = request.path_params.get("action")
        if action is None:
            _shape(body, {"expected_revision", "description", "sql", "parameters"},
                   {"description", "sql", "parameters"})
            revision = _revision(body)
            definition = {k: v for k, v in body.items() if k != "expected_revision"}
            apply = lambda tx, actor: SavedQueries.draft(tx, connection, query_id, revision, definition)
            return await mutate(request, body, apply, "query_draft", event_target=connection)
        if action == "publish":
            _shape(body, {"version", "expected_revision"}, {"version"})
            version, revision = _uuid(body["version"]), _revision(body)
            apply = lambda tx, actor: SavedQueries.publish(tx, connection, query_id, revision, version)
            return await mutate(request, body, apply, "query_publish", event_target=connection)
        if action == "unpublish":
            _shape(body, {"expected_revision"})
            revision = _revision(body)
            def unpublish(tx, actor):
                return SavedQueries.unpublish(tx, connection, query_id, revision, actor)
            return await mutate(request, body, unpublish, "query_unpublish", event_target=connection)
        if action != "preview" or query_previewer is None:
            raise AdminError("NOT_FOUND", 404)
        _shape(body, {"version", "values"}, {"version", "values"})
        version = _uuid(body["version"])
        def current(tx, actor):
            query = SavedQueries.resolve_tx(tx, connection, query_id, body["values"], draft=True)
            if query["version"] != version:
                raise AdminError("REVISION_CONFLICT", 409)
            return tx.get("connections", connection), query
        def admit(tx, actor):
            current(tx, actor)
            return {"job_id": "preview_" + uuid4().hex}
        receipt = await asyncio.to_thread(executor.run, *credentials(request), action="query_preview",
            target=request.url.path, body=body, key=_header(request,"idempotency-key"), apply=admit,
            event_target=connection)
        config, query = await read(request, current)
        result = await query_previewer(config, receipt["data"]["job_id"], query)
        await read(request, current)
        return success({"version": version, **result})

    @_safe
    async def connection_views(request):
        key = request.path_params["connection_id"]
        if not re.fullmatch("[a-z][a-z0-9_-]{0,62}", key):
            raise AdminError("INVALID_ARGUMENT", 422)

        def config(tx):
            row = tx.get("connections", key)
            if not row or row.get("kind") != "bigquery":
                raise AdminError("NOT_FOUND", 404)
            return row

        def dto(row):
            return {field: row[field] for field in ("views", "published_views", "scope_revision", "acl_state")}

        if request.method == "GET":
            return success(await read(request, lambda tx, actor: dto(config(tx))))
        await read(request, lambda tx, actor: None)
        body, _ = await _body(request)
        _shape(body, {"view", "published", "expected_revision"}, {"view", "published"})
        revision = _revision(body)
        if type(body["published"]) is not bool or type(body["view"]) is not str:
            raise AdminError("INVALID_ARGUMENT", 422)
        operation_id = _uuid(_header(request, "idempotency-key"))
        change = {"view": body["view"], "publish": body["published"], "operation_id": operation_id,
                  "expected_revision": revision}
        def freeze(tx):
            actor = executor._authorize(tx, *credentials(request), mutation=True)
            # Reserve the request key before any upstream side effect. Keep the binding
            # across process restarts and failed ACL readbacks.
            from hashlib import sha256
            binding = sha256((actor + ":" + key + ":" + operation_id).encode()).hexdigest()
            old = tx.get("view_change_keys", binding)
            if old is not None and old["change"] != change:
                raise AdminError("IDEMPOTENCY_CONFLICT", 409)
            tx.put("view_change_keys", binding, {"change": change})
            row = config(tx)
            def matches_intent(previous):
                return previous and all(previous.get(k) == v for k, v in change.items() if k != "operation_id")
            if matches_intent(row.get("last_change")):
                return row, True, row["last_change"]
            if row.get("acl_state") == "pending" and matches_intent(row.get("pending_change")):
                return row, False, row["pending_change"]
            if change["view"] not in row["views"]:
                raise AdminError("INVALID_ARGUMENT", 422)
            if view_reconciler is None:
                raise AdminError("UPSTREAM_UNAVAILABLE", 503)
            BigQueryPublication.begin_tx(tx, key, change["view"], change["publish"], operation_id, revision)
            return row, False, change

        row, completed, applied = await asyncio.to_thread(executor.store.atomic, freeze)
        if completed:
            return success(dto(row))

        def authorize():
            def still_pending(tx):
                executor._authorize(tx, *credentials(request), mutation=True)
                return config(tx).get("pending_change") == applied
            return executor.store.atomic(still_pending)

        observed = await view_reconciler(row, change["view"], change["publish"], authorize)

        def complete(tx, actor):
            BigQueryPublication.finish_tx(tx, key, applied["operation_id"], observed, actor_id=actor)
            return dto(config(tx))

        return await mutate(request, body, complete, "connection_update", event_target=key)

    @_safe
    async def connection(request):
        connection_id = request.path_params["connection_id"]
        bucket = "release_probes" if connection_id == RELEASE_PROBE_ID else "connections"
        def current(tx, actor):
            row = tx.get(bucket, connection_id)
            if row is None:
                row = DEFAULT_CONNECTIONS.get(connection_id)
            if row is None:
                raise AdminError("NOT_FOUND", 404)
            return {"id": connection_id, **{key: row[key] for key in ("kind", "enabled", "revision")}}

        if connection_id != RELEASE_PROBE_ID and not re.fullmatch("[a-z][a-z0-9_-]{0,62}", connection_id):
            raise AdminError("INVALID_ARGUMENT", 422)
        previous = await read(request, current)
        if request.method == "GET":
            return success(previous)
        body, _ = await _body(request)
        _shape(body, {"enabled", "expected_revision"}, {"enabled"})
        revision = _revision(body)
        if type(body["enabled"]) is not bool:
            raise AdminError("INVALID_ARGUMENT", 422)

        def apply(tx, actor):
            view = current(tx, actor)
            if view["revision"] != revision:
                raise AdminError("REVISION_CONFLICT", 409)
            row = tx.get(bucket, connection_id) or {"kind": view["kind"]}
            row.update(enabled=body["enabled"], revision=revision + 1)
            tx.put(bucket, connection_id, row)
            return current(tx, actor)

        return await mutate(request, body, apply, "connection_update", ("enabled",),
                            event_target=connection_id)

    @_safe
    async def users(request):
        if request.method=='GET': return success(await read(request,lambda tx,actor:page(request,tx,actor,'users','users',_user)))
        await read(request,lambda tx,actor:None)
        body,_=await _body(request); _shape(body,{'email','role'},{'email','role'})
        if body['role'] not in ('admin','user') or not isinstance(body['email'],str): raise AdminError('INVALID_ARGUMENT',422)
        def apply(tx,actor):
            uid=identity._invite_tx(tx,*credentials(request),body['email'],body['role'])
            return {'user':_user(uid,tx.get('users',uid))}
        return await mutate(request,body,apply,'user_invite',('role',),201)

    @_safe
    async def update_user(request):
        await read(request,lambda tx,actor:None)
        uid=_uuid(request.path_params['id']); body,_=await _body(request)
        _shape(body,{'expected_revision','role','status'}); rev=_revision(body)
        if not ({'role','status'}&set(body)) or ('role' in body and body['role'] not in ('admin','user')) or ('status' in body and body['status'] not in ('active','suspended')):
            raise AdminError('INVALID_ARGUMENT',422)
        def apply(tx,actor):
            row=tx.get('users',uid)
            if row is None: raise AdminError('NOT_FOUND',404)
            if body.get('status')=='active' and row['binding_status']!='bound': raise AdminError('BINDING_REQUIRED',422)
            identity._update_user_tx(tx,*credentials(request),uid,rev,role=body.get('role'),status=body.get('status'))
            return {'user':_user(uid,tx.get('users',uid))}
        return await mutate(request,body,apply,'user_update',tuple(sorted(set(body)-{'expected_revision'})))

    @_safe
    async def bindings(request):
        def listing(tx,actor):
            def dto(cid,row):
                user=tx.get('users',row['user_id'])
                if not user or user['binding_status']!='invited': return None
                return {'candidate_id':cid,'user_id':row['user_id'],'email':user['invitation_email'],
                    'issuer':row['google_issuer'],'sub':row['google_sub'],'user_revision':user['revision'],
                    'created_at':datetime.fromtimestamp(row['observed_at'],timezone.utc).isoformat().replace('+00:00','Z')}
            return page(request,tx,actor,'binding_candidates','identity_bindings',dto,where=('status','==','pending'))
        return success(await read(request,listing))

    @_safe
    async def binding_change(request):
        await read(request,lambda tx,actor:None)
        cid=_uuid(request.path_params['id']); decision=request.path_params['decision']
        if decision not in ('approve','reject'): raise AdminError('NOT_FOUND',404)
        body,_=await _body(request); _shape(body,{'expected_user_revision'}); rev=_revision(body,'expected_user_revision')
        def apply(tx,actor):
            row=tx.get('binding_candidates',cid)
            if row is None: raise AdminError('NOT_FOUND',404)
            method=identity._approve_binding_tx if decision=='approve' else identity._reject_binding_tx
            method(tx,*credentials(request),cid,rev)
            return {'user':_user(row['user_id'],tx.get('users',row['user_id']))} if decision=='approve' else {'candidate_id':cid,'status':'rejected'}
        def audit(tx,data):
            candidate=tx.get('binding_candidates',cid)
            user=tx.get('users',candidate['user_id'])
            return {'target_id':cid,'revision':user['revision']}
        return await mutate(request,body,apply,'binding_'+decision,('status',),audit_metadata=audit)

    @_safe
    async def resources(request):
        return success(await read(request,lambda tx,actor:page(request,tx,actor,'resources','resources',lambda key,row:{k:row[k] for k in ('resource_ref','display_name','published','revision')})))

    @_safe
    async def resource_candidates(request):
        size,position,binding=await read(request,lambda tx,actor:page_position(request,tx,actor))
        if candidate_reader is None: raise AdminError('UPSTREAM_UNAVAILABLE',503)
        try:
            rows,next_position=await candidate_reader(size,position)
        except Exception: raise AdminError('UPSTREAM_UNAVAILABLE',503) from None
        def listing(tx,actor):
            # GA通信中に停止や降格が確定していれば、候補もcursorも返さない。
            page_position(request,tx,actor)
            candidates=[]
            for row in rows:
                pid=row['resource_ref']['external_id'].removeprefix('properties/')
                publication=tx.get('resources',pid)
                candidates.append({**row,'published':publication['published'] if publication else False,
                    'revision':publication['revision'] if publication else 0})
            token=save_cursor(tx,actor,binding,next_position) if next_position is not None else None
            return {'resource_candidates':candidates,'next_page_token':token}
        return success(await read(request,listing))

    @_safe
    async def resource_change(request):
        await read(request,lambda tx,actor:None)
        pid=request.path_params['property_id']
        if not re.fullmatch('[1-9][0-9]{0,29}',pid): raise AdminError('INVALID_ARGUMENT',422)
        body,_=await _body(request); _shape(body,{'expected_revision','published'}); rev=_revision(body)
        if type(body.get('published')) is not bool: raise AdminError('INVALID_ARGUMENT',422)
        previous=await read(request,lambda tx,actor:tx.get('resources',pid))
        try:
            # A previously registered name already came from GA. Retaining it
            # permits unpublish and idempotent retries after SA access is lost.
            if previous is not None: display=previous['display_name']
            elif resource_reader is not None: display=await resource_reader(pid)
            else: raise ValueError()
            if not isinstance(display,str) or not display or len(display)>200: raise ValueError()
        except Exception: raise AdminError('UPSTREAM_UNAVAILABLE',503) from None
        def apply(tx,actor):
            old=tx.get('resources',pid)
            if (old['revision'] if old else 0)!=rev: raise AdminError('REVISION_CONFLICT',409)
            data={'resource_ref':{'connector_id':'ga4-main','kind':'ga4_property','external_id':'properties/'+pid},
                'display_name':display,'published':body['published'],'revision':rev+1}
            tx.put('resources',pid,data); return data
        return await mutate(request,body,apply,'resource_update',('published',),event_target=pid)

    @_safe
    async def semantic_streams(request):
        def listing(tx, actor):
            def dto(key, row):
                stream = "semantic:" + key
                try:
                    definitions._require_stream(tx, stream)
                except ToolFailure as exc:
                    if exc.code == "RESOURCE_NOT_ALLOWED":
                        return None
                    raise
                return {"stream_key": stream, **{field: row[field] for field in ("scope", "connection_id", "target")}}
            return page(request, tx, actor, "semantic_streams", "semantic_streams", dto)
        return success(await read(request, listing))

    @_safe
    async def import_definition(request):
        if request.method=='GET':
            def listing(tx,actor):
                stream=request.query_params.get('stream_key')
                definitions._require_stream(tx,stream)
                pointer=definitions._pointer(tx,stream)
                def dto(key,row):
                    return {'version_id':key,'created_at':row['created_at'],
                            'content_sha256':row['content_sha256'],
                            'published_before':definitions.was_published(tx,stream,key)}
                return page(request,tx,actor,'definition_versions','definition_versions',dto,
                            where=('stream_key','==',stream),filters={'stream_key':stream},extra=pointer)
            return success(await read(request,listing))
        await read(request,lambda tx,actor:None)
        body,raw=await _body(request)
        validator = definitions.validator_for(body)
        errors=list(_definition_issues(validator.iter_errors(body), validator.schema))
        if errors:
            unknown=any(error.validator=='additionalProperties' for error in errors)
            raise AdminError('INVALID_ARGUMENT' if unknown else 'INVALID_DEFINITION',400 if unknown else 422,
                             details=_definition_details(errors))
        parsed=definitions.parse(raw)
        return await mutate(request,body,lambda tx,actor:definitions.import_tx(tx,actor,parsed),'definition_import',('definition',),status=201)

    @_safe
    async def definition(request):
        def fetch(tx,actor):
            _shape(dict(request.query_params),set()); vid=_uuid(request.path_params['id'])
            row=tx.get('definition_versions',vid)
            if row is None: raise AdminError('NOT_FOUND',404)
            definitions._require_stream(tx,row['stream_key'])
            document=definitions._version(tx,vid,row['stream_key']).document
            return {'version_id':vid,'stream_key':row['stream_key'],'document':document,'created_by':row['created_by'],
                'created_at':row['created_at'],'content_sha256':row['content_sha256'],'warnings':definitions._warnings(document)}
        return success(await read(request,fetch))

    @_safe
    async def definition_preview(request):
        def fetch(tx,actor):
            try: query=_pairs(request.query_params.multi_items())
            except ValueError: raise AdminError('INVALID_ARGUMENT',400) from None
            _shape(query,{'expected_revision'})
            if 'expected_revision' not in query: raise AdminError('PRECONDITION_REQUIRED',428)
            if not re.fullmatch(r'(?:0|[1-9][0-9]{0,15})',query['expected_revision']):
                raise AdminError('INVALID_ARGUMENT',422)
            version_id=_uuid(request.path_params['id'])
            row=tx.get('definition_versions',version_id)
            if row is None: raise AdminError('NOT_FOUND',404)
            return definitions.preview_tx(tx,version_id,row['stream_key'],int(query['expected_revision']))
        preview,document=await read(request,fetch)
        metadata=None
        if preview_reader is not None and document.get('document_kind') == 'resource' and any(
                item['kind']!='event' for item in document.get('definitions',[])):
            pid=preview['target']['external_id'].removeprefix('properties/')
            try: metadata=await preview_reader(pid)
            except Exception: pass
            # 通信中の降格、対象解除、公開revisionの変更を反映する。
            preview,document=await read(request,fetch)
        preview['warnings'].extend(definitions.preview_warnings(document,metadata))
        return success(preview)

    @_safe
    async def publications(request):
        stream=request.path_params['stream_key']
        if request.method=='GET':
            def listing(tx,actor):
                definitions._require_stream(tx,stream)
                return page(request,tx,actor,'publications','publications',lambda key,row:{'publication_id':key,**row},
                    where=('stream_key','==',stream),extra=definitions._pointer(tx,stream))
            return success(await read(request,listing))
        await read(request,lambda tx,actor:None)
        body,_=await _body(request); _shape(body,{'version_id','expected_revision','action'}); rev=_revision(body)
        _shape(body,{'version_id','expected_revision','action'},{'version_id','action'})
        if body['action'] not in ('publish','rollback','unpublish'): raise AdminError('INVALID_PUBLICATION',422)
        return await mutate(request,body,lambda tx,actor:definitions.publish_tx(tx,actor,stream,body['version_id'],rev,body['action']),
            'definition_'+body['action'],('definition',),event_target=stream)

    @_safe
    async def inventory_snapshots(request):
        if request.method=='GET':
            def listing(tx,actor):
                pid=request.query_params.get('property_id')
                definitions._require_resource(tx,pid)
                def dto(key,row):
                    return {'snapshot_id':key,**{k:row[k] for k in (
                        'resource_ref','tool_name','source','created_at','created_by')}}
                return page(request,tx,actor,'inventory_snapshots','inventory_snapshots',dto,
                            where=('property_id','==',pid),filters={'property_id':pid})
            return success(await read(request,listing))
        await read(request,lambda tx,actor:None)
        body,_=await _body(request)
        fields={'resource_ref','tool_name','payload'}
        _shape(body,fields,fields)
        payload,tool=body['payload'],body['tool_name']
        if not isinstance(payload,dict) or tool not in ('ga4_get_custom_definitions','ga4_list_observed_events'):
            raise AdminError('INVALID_ARGUMENT',422)
        pid=payload.get('property_id')
        if (not isinstance(pid,str) or not re.fullmatch('[1-9][0-9]{0,29}',pid)
                or body['resource_ref']!=resource_ref(pid)):
            raise AdminError('INVALID_ARGUMENT',422)
        try:
            contracts.success(tool,payload)
        except ValidationError: raise AdminError('INVALID_ARGUMENT',422) from None
        def save(tx,actor):
            definitions._require_resource(tx,pid)
            snapshot_id=str(uuid4())
            created_at=utc_timestamp(executor.now())
            tx.put('inventory_snapshots',snapshot_id,{'resource_ref':resource_ref(pid),'property_id':pid,
                'tool_name':tool,'created_at':created_at,'created_by':actor,'source':'uploaded',
                'payload_json':json.dumps(payload,ensure_ascii=False,separators=(',',':'),allow_nan=False)})
            return {'snapshot_id':snapshot_id,'created_at':created_at}
        return await mutate(request,body,save,'inventory_save',status=201,
            audit_metadata=lambda tx,data:{'target_id':data['snapshot_id']})

    @_safe
    async def inventory_snapshot(request):
        def fetch(tx,actor):
            _shape(dict(request.query_params),set())
            snapshot_id=_uuid(request.path_params['id'])
            row=tx.get('inventory_snapshots',snapshot_id)
            if row is None: raise AdminError('NOT_FOUND',404)
            definitions._require_resource(tx,row['property_id'])
            return {'snapshot_id':snapshot_id,**{k:row[k] for k in (
                'resource_ref','tool_name','source','created_at','created_by')},'payload':json.loads(row['payload_json'])}
        return success(await read(request,fetch))

    return [Route(BASE+"/companies", companies),
        Route(BASE+"/companies/{company}", companies, methods=["PUT"]),
        Route(BASE+"/companies/{company}/{membership}", companies, methods=["PUT"]),
        Route(BASE+"/connections", connections, methods=["GET", "POST"]),
        Route(BASE+"/connections/{connection_id}/queries/{query_id}", saved_query, methods=["GET", "PUT"]),
        Route(BASE+"/connections/{connection_id}/queries/{query_id}/{action}", saved_query, methods=["POST"]),
        Route(BASE+"/connections/{connection_id}/views", connection_views, methods=["GET", "PUT"]),
        Route(BASE+"/connections/{connection_id}", connection, methods=["GET", "PUT"]),
        Route(BASE+'/users',users,methods=['GET','POST']),Route(BASE+'/users/{id}',update_user,methods=['PATCH']),
        Route(BASE+'/identity-bindings',bindings),Route(BASE+'/identity-bindings/{id}/{decision}',binding_change,methods=['POST']),
        Route(BASE+'/resource-candidates',resource_candidates), Route(BASE+'/resources',resources),Route(BASE+'/resources/ga4-main/ga4_property/{property_id}',resource_change,methods=['PUT']),
        Route(BASE+'/semantic-streams',semantic_streams),
        Route(BASE+'/definition-versions',import_definition,methods=['GET','POST']),Route(BASE+'/definition-versions/{id}',definition),
        Route(BASE+'/definition-versions/{id}/preview',definition_preview),
        Route(BASE+'/definition-streams/{stream_key}/publications',publications,methods=['GET','POST']),
        Route(BASE+'/inventory-snapshots',inventory_snapshots,methods=['GET','POST']),
        Route(BASE+'/inventory-snapshots/{id}',inventory_snapshot)]
