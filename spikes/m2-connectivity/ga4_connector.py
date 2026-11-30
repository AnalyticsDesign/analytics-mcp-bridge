"""GA4固有の意味検証・応答変換。公開認可は呼出し側の受理transactionで行う。"""
import asyncio
from datetime import date, datetime, timedelta, timezone
import re
import time
from zoneinfo import ZoneInfo

from google.analytics import data_v1beta as ga
from jsonschema import Draft202012Validator, FormatChecker

from tool_contracts import ToolContracts, ToolFailure

GA_TOOLS={'ga4_get_property','ga4_run_report','ga4_run_realtime_report','ga4_list_key_events','ga4_get_custom_definitions','ga4_list_observed_events'}

def warning(code, message): return {'code':code,'message':message}
def invalid(pointer):
    raise ToolFailure('INVALID_ARGUMENT',details=[{'json_pointer':pointer,'message':'Check the argument and date order.'}])

def quality(report):
    metadata=report.get('metadata')
    if not isinstance(metadata,dict): return 'unknown',['METADATA_UNAVAILABLE'],None
    reasons=[]
    if metadata.get('subject_to_thresholding'): reasons.append('THRESHOLDING')
    if metadata.get('data_loss_from_other_row'): reasons.append('OTHER_ROW')
    if metadata.get('sampling_metadatas'): reasons.append('SAMPLING')
    restriction=metadata.get('schema_restriction_response') or {}
    if restriction.get('active_metric_restrictions'): reasons.append('SCHEMA_RESTRICTION')
    if metadata.get('data_truncation_reasons'): reasons.append('DATA_TRUNCATION')
    if reasons: return 'restricted',reasons,metadata
    if not {'subject_to_thresholding','data_loss_from_other_row','sampling_metadatas'} <= set(metadata):
        return 'unknown',['METADATA_INCOMPLETE'],metadata
    return 'unrestricted',[],metadata

def page_info(report, offset, limit):
    rows=report.get('rows',[]); total=report.get('row_count')
    if (not isinstance(rows,list) or len(rows)>limit or (total is not None and (type(total) is not int or total<0 or (bool(rows) and total<offset+len(rows))))):
        raise ToolFailure('UPSTREAM_UNAVAILABLE')
    more=offset+len(rows)<total if total is not None else len(rows)>=limit
    if more and not rows: raise ToolFailure('UPSTREAM_UNAVAILABLE')
    return {'offset':offset,'returned_rows':len(rows),'total_rows':total,'has_more':more}

class GA4Connector:
    def __init__(self, upstream, admin, *, contracts=None, utc_now=lambda:datetime.now(timezone.utc), inventory_limit=100000):
        if not 1<=inventory_limit<=100000: raise ValueError('Invalid inventory limit')
        self.upstream,self.admin=upstream,admin
        self.contracts,self.utc_now,self.inventory_limit=contracts or ToolContracts(),utc_now,inventory_limit
        fields=self.contracts.manifest['ga4_get_custom_definitions']['outputSchema']['oneOf'][0]['properties']['data']['properties']
        self._row_validators={key:Draft202012Validator(fields[key]['items'],format_checker=FormatChecker())
            for key in ('registered_dimensions','registered_metrics','reporting_dimensions','reporting_metrics')}

    async def ready(self, credential, deadline):
        try:
            async with asyncio.timeout(max(0,deadline-time.monotonic())):
                return await self.upstream.verify(credential,deadline)
        except TimeoutError: raise ToolFailure('DEADLINE_EXCEEDED') from None

    async def _call(self, name, arguments, credential, deadline):
        remaining=deadline-time.monotonic()
        if remaining<=0: raise ToolFailure('DEADLINE_EXCEEDED')
        try:
            async with asyncio.timeout(remaining):
                return await self.upstream.call(name,arguments,credential,deadline)
        except TimeoutError: raise ToolFailure('DEADLINE_EXCEEDED') from None

    def _day(self, value, zone):
        today=self.utc_now().astimezone(ZoneInfo(zone)).date()
        if value=='today': return today
        if value=='yesterday': return today-timedelta(days=1)
        if re.fullmatch(r'[0-9]+daysAgo',value): return today-timedelta(days=int(value[:-7]))
        return date.fromisoformat(value)

    async def _report_arguments(self, name, arguments, credential, deadline):
        for field in ('dimensions','metrics'):
            if len(arguments[field])!=len(set(arguments[field])): invalid('/'+field)
        if name=='ga4_run_report':
            ranges=arguments['date_ranges']
            zone='UTC'
            if any(not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}',value) for item in ranges for key,value in item.items() if key in {'start_date','end_date'}):
                details=await self._call('get_property_details',{'property_id':arguments['property_id']},credential,deadline)
                zone=details.get('time_zone')
                if not zone: raise ToolFailure('UPSTREAM_UNAVAILABLE')
            try:
                if any(self._day(item['start_date'],zone)>self._day(item['end_date'],zone) for item in ranges): invalid('/date_ranges')
            except (ValueError,OverflowError): invalid('/date_ranges')
        payload={**arguments,'limit':arguments.get('limit',1000),'return_property_quota':True}
        try:
            proto={key:value for key,value in payload.items() if key!='property_id'}
            proto.update(property='properties/'+payload['property_id'],
                dimensions=[{'name':name} for name in payload['dimensions']],
                metrics=[{'name':name} for name in payload['metrics']])
            # SDKのprotobuf parserでfilter/order等の未知fieldもAPI実行前に拒否する。
            if name=='ga4_run_report': ga.RunReportRequest(proto)
            else: ga.RunRealtimeReportRequest(proto)
        except (ValueError,TypeError): raise ToolFailure('UPSTREAM_INVALID_ARGUMENT') from None
        return payload

    async def execute(self, name, arguments, credential, deadline, *, request_id=None):
        self.contracts.validate_input(name,arguments)
        if name not in GA_TOOLS: raise ValueError('This connector executes only GA4 tools')
        try:
            if not isinstance(credential,str) or not credential: raise ToolFailure('UPSTREAM_UNAUTHENTICATED')
            property_id=arguments['property_id']
            status,warnings='ok',[]
            if name in {'ga4_run_report','ga4_run_realtime_report'}:
                payload=await self._report_arguments(name,arguments,credential,deadline)
                report=await self._call(name.removeprefix('ga4_'),payload,credential,deadline)
                data={'property_id':property_id,'report':report}
                q,reasons,_=quality(report)
                if q!='unrestricted':
                    status='partial'; warnings.append(warning('DATA_QUALITY_'+q.upper(),'GA4 metadata limits the completeness assessment.'))
                if name=='ga4_run_report':
                    data['page']=page_info(report,arguments.get('offset',0),payload['limit'])
                    if data['page']['total_rows'] is None: warnings.append(warning('ROW_COUNT_UNKNOWN','The upstream did not provide a total row count.'))
            elif name=='ga4_get_property':
                details=await self._call('get_property_details',arguments,credential,deadline)
                if details.get('name') not in {None,'properties/'+property_id}: raise ToolFailure('UPSTREAM_UNAVAILABLE')
                data={'property_id':property_id,'property':details}
            elif name=='ga4_list_key_events':
                events=await self._call('list_key_events',arguments,credential,deadline)
                if not isinstance(events,list) or len(events)>100000: raise ToolFailure('RESULT_TOO_LARGE')
                data={'property_id':property_id,'key_events':events}
            elif name=='ga4_get_custom_definitions':
                data,status,warnings=await self._custom(property_id,credential,deadline)
            else:
                data,status,warnings=await self._observed(arguments,credential,deadline)
            return self.contracts.success(name,data,status=status,warnings=warnings,request_id=request_id)
        except ToolFailure as failure: return self.contracts.failure(name,failure,request_id=request_id)
        except Exception: return self.contracts.failure(name,ToolFailure('UPSTREAM_UNAVAILABLE'),request_id=request_id)

    def _registered(self, item, kind, property_id):
        segment='customDimensions' if kind=='dimensions' else 'customMetrics'
        if not isinstance(item,dict) or not re.fullmatch(r'properties/'+property_id+'/'+segment+r'/[1-9][0-9]*',item.get('name','')):
            raise ToolFailure('UPSTREAM_UNAVAILABLE')
        result={'name':item['name'],'parameter_name':item.get('parameter_name',''),'scope':item.get('scope',''),
            'display_name':item.get('display_name',''),'description':item.get('description',''),'raw':item}
        self._row_validators['registered_'+kind].validate(result)
        return result

    def _reporting(self, item):
        result= {'api_name':item['api_name'],'ui_name':item.get('ui_name',''),'description':item.get('description',''),
            'deprecated_api_names':item.get('deprecated_api_names',[]),'custom_definition':item.get('custom_definition',False),'raw':item}
        self._row_validators['reporting_dimensions'].validate(result)
        return result

    async def _custom(self, property_id, credential, deadline):
        # 外側deadlineのcancelを捕まえず、取得済みのsourceを組み立てる余白を先に確保する。
        deadline-=min(.5,max(0,deadline-time.monotonic())/4)
        data={'property_id':property_id,'registered_dimensions':[],'registered_metrics':[],'reporting_dimensions':[],'reporting_metrics':[],'sources':[]}
        errors=[]
        for kind in ('dimensions','metrics'):
            items=data['registered_'+kind]; token=''; seen=set(); failure=None
            try:
                while True:
                    if deadline-time.monotonic()<=0: raise ToolFailure('DEADLINE_EXCEEDED')
                    async with asyncio.timeout(max(0,deadline-time.monotonic())):
                        page=await self.admin.page(kind,property_id,token,credential,deadline)
                    normalized=[self._registered(item,kind,property_id) for item in page['items']]
                    remaining=self.inventory_limit-len(items)
                    items.extend(normalized[:remaining])
                    next_token=page.get('next_page_token','')
                    if len(normalized)>remaining or (len(items)>=self.inventory_limit and next_token):
                        failure='ENUMERATION_LIMIT'; break
                    if not next_token: break
                    if not isinstance(next_token,str) or next_token in seen: raise ToolFailure('UPSTREAM_UNAVAILABLE')
                    seen.add(next_token); token=next_token
            except ToolFailure as exc: failure=exc.code
            except TimeoutError: failure='DEADLINE_EXCEEDED'
            except Exception: failure='UPSTREAM_UNAVAILABLE'
            data['sources'].append({'source':'ga4_admin_'+kind,'fetched_at':self.utc_now().isoformat(),'complete':failure is None,'error_code':failure})
            if failure: errors.append(failure)
        failure=None
        try:
            metadata=await self._call('get_custom_dimensions_and_metrics',{'property_id':property_id},credential,deadline)
            for kind in ('dimensions','metrics'):
                incoming=metadata['custom_'+kind]
                if not isinstance(incoming,list): raise ToolFailure('UPSTREAM_UNAVAILABLE')
                data['reporting_'+kind]=[self._reporting(item) for item in incoming[:self.inventory_limit]]
                if len(incoming)>self.inventory_limit: failure='ENUMERATION_LIMIT'
        except ToolFailure as exc: failure=exc.code
        except Exception: failure='UPSTREAM_UNAVAILABLE'
        data['sources'].append({'source':'ga4_data_metadata','fetched_at':self.utc_now().isoformat(),'complete':failure is None,'error_code':failure})
        if failure: errors.append(failure)
        if errors and not any(source['complete'] for source in data['sources']) and not any(data[key] for key in data if key not in {'property_id','sources'}):
            raise ToolFailure(errors[0] if len(set(errors))==1 and errors[0]!='ENUMERATION_LIMIT' else 'UPSTREAM_UNAVAILABLE')
        return data,('partial' if errors else 'ok'),([warning('SOURCE_INCOMPLETE','Some definition sources could not be fully retrieved.')] if errors else [])

    async def _observed(self, arguments, credential, deadline):
        start,end=arguments.get('start_date'),arguments.get('end_date')
        if start is not None:
            if date.fromisoformat(start)>date.fromisoformat(end) or (date.fromisoformat(end)-date.fromisoformat(start)).days>=366:
                invalid('/start_date')
        details=await self._call('get_property_details',{'property_id':arguments['property_id']},credential,deadline)
        zone=details.get('time_zone')
        if not zone: raise ToolFailure('UPSTREAM_UNAVAILABLE')
        try:
            if start is None:
                last=self.utc_now().astimezone(ZoneInfo(zone)).date()-timedelta(days=1)
                start,end=(last-timedelta(days=89)).isoformat(),last.isoformat()
            else: ZoneInfo(zone)
        except (KeyError,ValueError): raise ToolFailure('UPSTREAM_UNAVAILABLE') from None
        offset=arguments.get('offset',0); limit=min(arguments.get('page_size',1000),100000-offset)
        report=await self._call('run_report',{'property_id':arguments['property_id'],'date_ranges':[{'start_date':start,'end_date':end}],
            'dimensions':['eventName'],'metrics':['eventCount'],'order_bys':[{'dimension':{'dimension_name':'eventName'},'desc':False}],
            'offset':offset,'limit':limit,'return_property_quota':True},credential,deadline)
        for key,expected in (('dimension_headers','eventName'),('metric_headers','eventCount')):
            headers=report.get(key,[])
            if (report.get('rows') or headers) and [header.get('name') for header in headers]!=[expected]:
                raise ToolFailure('UPSTREAM_UNAVAILABLE')
        page=page_info(report,offset,limit); events=[]
        for row in report.get('rows',[]):
            if len(row['dimension_values'])!=1 or len(row['metric_values'])!=1: raise ToolFailure('UPSTREAM_UNAVAILABLE')
            event,count=row['dimension_values'][0]['value'],row['metric_values'][0]['value']
            if not isinstance(count,str) or not re.fullmatch(r'[0-9]+',count): raise ToolFailure('UPSTREAM_UNAVAILABLE')
            events.append({'event_name':event,'event_count':count})
        q,reasons,metadata=quality(report)
        next_offset=offset+len(events)
        if page['total_rows'] is None: reasons.append('ROW_COUNT_UNKNOWN')
        if page['has_more'] and next_offset>=100000: reasons.append('ENUMERATION_LIMIT')
        page['next_offset']=next_offset if page['has_more'] and next_offset<100000 else None
        complete=page['total_rows'] is not None and not page['has_more']
        data={'property_id':arguments['property_id'],'events':events,'period':{'start_date':start,'end_date':end,'time_zone':zone},
            'fetched_at':self.utc_now().isoformat(),'page':page,'completeness':{'pagination_complete':complete,'data_quality':q,'reasons':reasons,'raw_metadata':metadata}}
        warnings=[warning('REAGGREGATION_POSSIBLE','GA4 data may be recalculated between pages; this is not a fixed snapshot.')]
        return data,('partial' if page['has_more'] or q!='unrestricted' or not complete else 'ok'),warnings


def context_result(contracts, context, property_id, request_id):
    company, property_doc = context["company"], context["property"]
    warnings = []
    if (company is None) != (property_doc is None):
        warnings.append(warning("CONTEXT_PARTIAL", "Some published definitions are not configured."))
    status = "not_configured" if company is None and property_doc is None else "ok"
    return contracts.success("bridge_get_context", {"property_id": property_id, **context},
                             status=status, warnings=warnings, request_id=request_id)
