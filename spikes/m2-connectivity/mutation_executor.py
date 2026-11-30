"""Admin mutation acceptance: fresh role/session + idempotency + audit."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
import time
from uuid import uuid4

from audit_outbox import enqueue, make_event
from definition_store import DefinitionError
from oauth_core import OAuthError
from operation_store import utc_timestamp
from tool_contracts import ToolFailure

class AdminError(Exception):
    def __init__(self,code,status=400,*,details=()):
        self.code,self.status,self.details=code,status,tuple(details)
        super().__init__(code)

class MutationExecutor:
    def __init__(self,identity,*,now=time.time):
        self.identity,self.store,self.now=identity,identity.store,now

    def _authorize(self,tx,raw,csrf,origin,*,mutation):
        try: actor,user=self.identity._session(tx,raw)
        except OAuthError: raise AdminError('UNAUTHENTICATED',401) from None
        if user.get('role')!='admin': raise AdminError('FORBIDDEN',403)
        if mutation:
            try: self.identity._session(tx,raw,csrf=csrf,origin=origin,mutation=True,admin=True)
            except OAuthError: raise AdminError('FORBIDDEN',403) from None
        return actor

    def read(self,raw,callback):
        try:
            return self.store.atomic(lambda tx:callback(tx,self._authorize(tx,raw,None,None,mutation=False)))
        except (AdminError,DefinitionError,ToolFailure): raise
        except Exception: raise AdminError('STORE_UNAVAILABLE',503) from None

    def run(self,raw,csrf,origin,*,action,target,body,key,apply,changed_fields=(),event_target=None,audit_metadata=None):
        try:
            if not isinstance(key,str) or not re.fullmatch(r'[\x21-\x7e]{1,200}',key):
                raise AdminError('IDEMPOTENCY_KEY_REQUIRED',400)
            if not isinstance(target,str) or not 1<=len(target)<=300: raise AdminError('INVALID_ARGUMENT')
            encoded=json.dumps(body,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()
            if len(encoded)>256*1024: raise AdminError('DOCUMENT_TOO_LARGE',413)
            body_hash=sha256(encoded).hexdigest();request_id=str(uuid4())
            def mutate(tx):
                actor=self._authorize(tx,raw,csrf,origin,mutation=True)
                cache_key=sha256((actor+'\0'+action+'\0'+target+'\0'+key).encode()).hexdigest()
                cached=tx.get('admin_idempotency',cache_key)
                now=self.now()
                if cached and cached['expires_at'].timestamp()>now:
                    if cached['body_hash']!=body_hash: raise AdminError('IDEMPOTENCY_CONFLICT',409)
                    return cached['response']
                data=apply(tx,actor)
                if not isinstance(data,dict): raise AdminError('STORE_UNAVAILABLE',503)
                response={'request_id':request_id,'data':data}
                # Only server-created DTO identifiers enter audit records.
                # Email/sub and the mutable request body never do.
                user=data.get('user',{})
                audit_target=event_target
                if audit_target is None:
                    if action in {'user_invite','user_update','binding_approve'}:
                        audit_target=user.get('id',data.get('id'))
                    elif action=='binding_reject': audit_target=data.get('candidate_id')
                    elif action=='definition_import': audit_target=data.get('version_id')
                revision=user.get('revision',data.get('publication_revision',data.get('revision')))
                if audit_metadata is not None:
                    metadata=audit_metadata(tx,data)
                    if not isinstance(metadata,dict) or set(metadata)-{'target_id','revision'}:
                        raise AdminError('STORE_UNAVAILABLE',503)
                    audit_target=metadata.get('target_id',audit_target)
                    revision=metadata.get('revision',revision)
                event=make_event(operation_id=request_id,actor_id=actor,action=action,outcome='completed',
                    event_id=request_id+'-admin',timestamp=utc_timestamp(now),target_id=audit_target,
                    changed_fields=list(changed_fields) or None,
                    revision=revision)
                enqueue(tx,event)
                tx.put('admin_idempotency',cache_key,{'body_hash':body_hash,'response':response,
                    'expires_at':datetime.fromtimestamp(now+86400,timezone.utc)})
                return response
            return self.store.atomic(mutate)
        except (AdminError,DefinitionError,ToolFailure,OAuthError): raise
        except Exception: raise AdminError('STORE_UNAVAILABLE',503) from None
