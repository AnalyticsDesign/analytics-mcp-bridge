"""Shared admission, fixed slot leases, and the audit acceptance boundary."""
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
import re
import time
from uuid import UUID, NAMESPACE_URL, uuid5

from fixed_catalog import Operation, ReplayedJob, latest_attempt
from company_resources import CompanyResources
from audit_outbox import enqueue, make_event
from oauth_core import OAuthError
from tool_contracts import MAX_RESULT_BYTES, RETRYABLE, ToolContracts, ToolFailure

LEASE_SECONDS = 150
OPERATION_RETENTION_SECONDS = 90 * 86400
TOOL_NAMES = frozenset(tool['name'] for tool in ToolContracts().tools())


BQ_TOOLS = {"bigquery_search_queries", "bigquery_run_query", "bigquery_submit", "bigquery_results"}


def utc_timestamp(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')

def resource_ref(property_id):
    return {'connector_id':'ga4-main','kind':'ga4_property','external_id':'properties/'+property_id}

def property_key(value):
    if not isinstance(value,str) or not re.fullmatch(r'[1-9][0-9]{0,29}',value):
        raise ToolFailure('RESOURCE_NOT_ALLOWED')
    return value

def published_property(key, row):
    property_key(key)
    display_name = row.get('display_name')
    if not isinstance(display_name, str) or not 1 <= len(display_name) <= 200:
        raise ToolFailure('STORE_UNAVAILABLE')
    return {**resource_ref(key), 'property_id': key, 'display_name': display_name}


@dataclass(frozen=True)
class Receipt:
    operation_id: str
    actor_id: str
    property_id: str | None
    slot_ids: tuple[str,...]
    expires_at: float
    data_snapshot: dict | Operation | None = None
    result_ref: str | None = None
    deadline: float | None = None

class OperationStore:
    def __init__(self,core,definitions,*,now=time.time,fixed_catalog=None):
        self.fixed_catalog = fixed_catalog
        self.core,self.store,self.definitions,self.now=core,core.store,definitions,now

    @staticmethod
    def ga4_enabled(tx):
        # Existing single-connector installations predate connection records.
        connection = tx.get("connections", "ga4-main")
        return connection is None or connection.get("enabled") is True

    @classmethod
    def published_resources(cls,tx):
        if not cls.ga4_enabled(tx):
            return []
        result=[];after=None;size=0
        while True:
            rows=tx.scan('resources',limit=1000,after=after,where=('published','==',True))
            for key,row in rows:
                item=published_property(key,row)
                size+=len(json.dumps(item,ensure_ascii=False).encode())
                if size>MAX_RESULT_BYTES: raise ToolFailure('RESULT_TOO_LARGE')
                result.append(item)
            if len(rows)<1000: return result
            after=rows[-1][0]

    def _legacy_snapshot(self, tx, tool, resource_filter, connection_id, pid):
        if tool == "bridge_list_connections":
            snapshot = {"connections": CompanyResources.connections(tx)}
        elif tool == "bridge_search_resources":
            filters = resource_filter or {}
            snapshot = {"resources": CompanyResources.search(tx, filters.get("company_id"),
                                                              unclassified=filters.get("unclassified", False))}
        elif tool in BQ_TOOLS:
            connection = tx.get("connections", connection_id) or {}
            if (connection.get("kind") != "bigquery" or connection.get("enabled") is not True
                    or connection.get("acl_state") != "verified"):
                raise ToolFailure("RESOURCE_NOT_ALLOWED")
            snapshot = {"connection_id": connection_id, "free_account": connection["free_account"],
                        "fixed_account": connection.get("fixed_account")}
        elif tool=='bridge_get_context': snapshot=self.definitions.read_context(tx,pid)
        elif tool=='bridge_list_resources': snapshot={'resources':self.published_resources(tx)}
        else: snapshot=None
        return snapshot

    def admit(self,raw_token,property_id,tool,operation_id,*,connection_id=None,resource_filter=None,fixed_arguments=None):
        try:
            fixed = self.fixed_catalog is not None and fixed_arguments is not None
            if fixed and tool not in {'bridge_list_connections', 'bridge_search_operations', 'bridge_run_operation', 'bridge_get_result'}:
                raise ToolFailure('INVALID_ARGUMENT')
            if str(UUID(operation_id)) != operation_id:
                raise ToolFailure('INVALID_ARGUMENT')
            if not fixed and tool not in TOOL_NAMES | BQ_TOOLS | {"bridge_search_resources", "bridge_list_connections"}:
                raise ToolFailure('INVALID_ARGUMENT')
            if tool in BQ_TOOLS and (not isinstance(connection_id, str) or not re.fullmatch('[a-z][a-z0-9_-]{0,62}', connection_id)):
                raise ToolFailure('INVALID_ARGUMENT')
            if fixed or tool in {"bridge_list_resources", "bridge_search_resources", "bridge_list_connections"} or tool in BQ_TOOLS:
                if property_id is not None: raise ToolFailure('INVALID_ARGUMENT')
            else: property_key(property_id)
            now=self.now()
            def accept(tx):
                receipt_id = operation_id
                # Reading the same user/resource documents as suspend/unpublish
                # serializes acceptance with those management changes.
                token,_=self.core._token(tx,raw_token,'access')
                actor=token['user_id']
                pid = property_id
                if fixed:
                    snapshot = self.fixed_catalog.prepare(tx, tool, fixed_arguments, actor, now)
                    pid = getattr(snapshot, 'property_id', None)
                if pid is not None:
                    if not self.ga4_enabled(tx):
                        raise ToolFailure('RESOURCE_NOT_ALLOWED')
                    resource=tx.get('resources',pid)
                    if not resource or resource.get('published') is not True:
                        raise ToolFailure('RESOURCE_NOT_ALLOWED')
                result_ref = None
                argument_digest = None
                if fixed and tool == 'bridge_run_operation' and snapshot.mode == 'job':
                    # Use the existing operation document as the transactional retry claim.
                    identity = [actor, connection_id, snapshot.key, snapshot.version, fixed_arguments['request_key']]
                    receipt_id = str(uuid5(NAMESPACE_URL, json.dumps(identity, ensure_ascii=True)))
                    result_ref = receipt_id
                    canonical = json.dumps(fixed_arguments['arguments'], sort_keys=True, separators=(',', ':'))
                    argument_digest = sha256(canonical.encode()).hexdigest()
                    prior = tx.get('operations', receipt_id)
                    if prior:
                        if prior.get('argument_digest') != argument_digest:
                            raise ToolFailure('INVALID_ARGUMENT')
                        if prior.get('result_scope') != snapshot.scope or prior['expires_at'].timestamp() <= now:
                            raise ToolFailure('RESOURCE_NOT_ALLOWED')
                        attempt = latest_attempt(tx, prior)
                        if attempt.get('status') == 'completed':
                            return ReplayedJob(result_ref, attempt['reported_status'])
                        if attempt.get('status') == 'accepted' and attempt['lease_expires_at'] > now:
                            raise ToolFailure('RATE_LIMITED')
                        if attempt.get('status') == 'failed':
                            code = attempt.get('error_code', 'UPSTREAM_UNAVAILABLE')
                            if not snapshot.recoverable_job or code not in RETRYABLE:
                                raise ToolFailure(code)
                        elif not snapshot.recoverable_job or attempt.get('status') not in {'unknown', 'accepted'}:
                            raise ToolFailure('UPSTREAM_UNAVAILABLE')
                        # A fresh admission is audited independently. The backend job
                        # keeps its original key even if the last response was lost.
                        receipt_id = operation_id
                        tx.put('operations', result_ref, {**prior, 'latest_attempt': receipt_id})
                if tx.get('operations',receipt_id) is not None:
                    raise ToolFailure('INVALID_ARGUMENT')
                if not fixed:
                    snapshot = self._legacy_snapshot(tx, tool, resource_filter, connection_id, pid)
                scopes=[('user',actor,2),('global','organization',12)]
                if pid is not None: scopes.append(('property',pid,4))
                slots=[]
                for kind,key,limit in scopes:
                    prefix=kind+'_'+sha256(key.encode()).hexdigest()+'_'
                    occupied=[];free=None
                    for index in range(limit):
                        slot_id=prefix+str(index);slot=tx.get('admission_slots',slot_id)
                        if slot is not None:
                            expiry=slot.get('lease_expires_at')
                            if type(expiry) not in (float,int) or not math.isfinite(expiry):
                                raise ToolFailure('STORE_UNAVAILABLE')
                            occupied.append(expiry)
                        if free is None and (slot is None or slot['lease_expires_at']<=now): free=slot_id
                    if free is None:
                        raise ToolFailure('RATE_LIMITED',retry_after=max(1,math.ceil(min(occupied)-now)))
                    slots.append(free)
                expires=now+LEASE_SECONDS
                operation={'actor_id':actor,'action':tool,'property_id':pid,'status':'accepted',
                    'accepted_at':now,'slot_ids':slots,'lease_expires_at':expires,
                    'expires_at':datetime.fromtimestamp(now+OPERATION_RETENTION_SECONDS,timezone.utc)}
                if connection_id is not None:
                    operation['connection_id'] = connection_id
                if fixed and isinstance(snapshot, Operation):
                    operation.update(operation_key=snapshot.key, operation_version=snapshot.version,
                                     has_result=snapshot.read is not None, result_scope=snapshot.scope)
                if argument_digest is not None:
                    operation['argument_digest'] = argument_digest
                    operation['result_ref'] = result_ref
                for slot_id in slots: tx.put('admission_slots',slot_id,{'operation_id':receipt_id,'lease_expires_at':expires})
                tx.put('operations',receipt_id,operation)
                tx.put('operation_leases',receipt_id,{'lease_expires_at':expires})
                event=make_event(operation_id=receipt_id,actor_id=actor,action=tool,outcome='accepted',
                    timestamp=utc_timestamp(now),event_id=receipt_id+'-start',
                    resource_ref=resource_ref(pid) if pid else None)
                enqueue(tx,event)
                return Receipt(receipt_id,actor,pid,tuple(slots),expires,snapshot,result_ref)
            return self.store.atomic(accept)
        except (ToolFailure,OAuthError): raise
        except Exception: raise ToolFailure('STORE_UNAVAILABLE') from None

    def _terminal(self,tx,operation_id,*,outcome,error_code=None,release=True,force_unknown=False,reported_status=None):
        operation=tx.get('operations',operation_id)
        if operation is None: raise ToolFailure('AUDIT_UNAVAILABLE')
        now=self.now()
        # Once an execution becomes uncertain/expired, a late worker must not
        # rewrite history to success or free a newer owner's slot.
        expired=operation['lease_expires_at']<=now
        final_unknown=force_unknown or expired or operation['status']=='unknown'
        if operation['status'] not in {'accepted','unknown'}: return False
        state='unknown' if final_unknown else outcome
        finish_id=operation_id+'-finish'
        existing=tx.get('audit_outbox',finish_id)
        if existing is None:
            event=make_event(operation_id=operation_id,actor_id=operation['actor_id'],action=operation['action'],
                outcome=state,timestamp=utc_timestamp(now),event_id=finish_id,
                resource_ref=resource_ref(operation['property_id']) if operation['property_id'] else None,
                error_code=error_code if state!='unknown' else None,
                duration_ms=max(0,int((now-operation['accepted_at'])*1000)))
            enqueue(tx,event)
        if error_code and state == 'failed' and operation.get('result_ref'):
            operation['error_code'] = error_code
        if reported_status is not None and state == 'completed':
            operation['reported_status'] = reported_status
        tx.put('operations',operation_id,{**operation,'status':state,'finished_at':now})
        if release:
            for key in operation['slot_ids']:
                slot=tx.get('admission_slots',key)
                if slot and slot.get('operation_id')==operation_id: tx.delete('admission_slots',key)
            tx.delete('operation_leases',operation_id)
        return True

    def finish(self,receipt,payload,*,uncertain=False):
        try:
            outcome='failed' if payload['status']=='error' else 'completed'
            code=payload.get('error',{}).get('code') if outcome=='failed' else None
            uncertain_codes={'DEADLINE_EXCEEDED','UPSTREAM_UNAVAILABLE','RESULT_TOO_LARGE'}
            uncertain=uncertain or code in uncertain_codes or any(source.get('error_code') in uncertain_codes
                for source in payload.get('data',{}).get('sources',[]))
            self.store.atomic(lambda tx:self._terminal(tx,receipt.operation_id,outcome=outcome,error_code=code,
                release=not uncertain,force_unknown=uncertain,reported_status=payload.get('reported_status')))
        except Exception: raise ToolFailure('AUDIT_UNAVAILABLE') from None

    def abandon(self,receipt):
        try:
            self.store.atomic(lambda tx:self._terminal(tx,receipt.operation_id,outcome='unknown',release=False,force_unknown=True))
        except Exception: raise ToolFailure('AUDIT_UNAVAILABLE') from None

    def reconcile_expired(self,*,limit=100):
        try:
            rows=self.store.atomic(lambda tx:tx.scan('operation_leases',limit=limit,
                where=('lease_expires_at','<=',self.now()),order_by='lease_expires_at'))
            count=0
            for key,_ in rows:
                def reconcile(tx):
                    lease=tx.get('operation_leases',key)
                    if not lease or lease['lease_expires_at']>self.now(): return False
                    return self._terminal(tx,key,outcome='unknown',force_unknown=True)
                count+=int(self.store.atomic(reconcile))
            return count
        except Exception: raise ToolFailure('AUDIT_UNAVAILABLE') from None
