from copy import deepcopy
from datetime import datetime, timezone
import time

import pytest
from ga4_connector import GA4Connector
from tool_contracts import ToolFailure, ToolInputError

QUALITY={'subject_to_thresholding':False,'data_loss_from_other_row':False,'sampling_metadatas':[]}
REPORT={'dimension_headers':[{'name':'eventName'}],'metric_headers':[{'name':'eventCount'}],
    'rows':[{'dimension_values':[{'value':'generate_lead'}],'metric_values':[{'value':'9007199254740993'}]}],
    'row_count':1,'metadata':QUALITY}
ARGS={'property_id':'111','date_ranges':[{'start_date':'2026-10-01','end_date':'2026-10-31'}],'dimensions':['eventName'],'metrics':['eventCount']}

class Upstream:
    def __init__(self):
        self.calls=[]; self.report=deepcopy(REPORT); self.fail={}; self.timezone='Asia/Tokyo'
    async def call(self,name,args,credential,deadline):
        self.calls.append((name,deepcopy(args),credential))
        if name in self.fail: raise self.fail[name]
        if name=='get_property_details': return {'name':'properties/111','time_zone':self.timezone}
        if name=='run_report': return deepcopy(self.report)
        if name=='run_realtime_report': return {'rows':[],'metadata':deepcopy(QUALITY)}
        if name=='list_key_events': return [{'name':'properties/111/keyEvents/1','event_name':'purchase'}]
        if name=='get_custom_dimensions_and_metrics':
            return {'custom_dimensions':[{'api_name':'customEvent:lead_type','ui_name':'Lead type','custom_definition':True}],
                'custom_metrics':[{'api_name':'customEvent:lead_value','custom_definition':True}, {'api_name':'averageCustomEvent:lead_value','custom_definition':True}]}
        raise AssertionError('Unexpected upstream method')

class Admin:
    def __init__(self): self.calls=[]; self.fail={}
    async def page(self,kind,property_id,page_token,credential,deadline):
        self.calls.append((kind,property_id,page_token,credential))
        if kind in self.fail: raise self.fail[kind]
        if kind=='dimensions':
            return {'items':[{'name':'properties/111/customDimensions/1','parameter_name':'lead_type','scope':'EVENT','display_name':'Lead type'}], 'next_page_token':''}
        return {'items':[{'name':'properties/111/customMetrics/1','parameter_name':'lead_value','scope':'EVENT','display_name':'Lead value'}], 'next_page_token':''}

@pytest.fixture
def env():
    upstream,admin=Upstream(),Admin()
    connector=GA4Connector(upstream,admin,utc_now=lambda:datetime(2026,11,17,1,tzinfo=timezone.utc))
    return connector,upstream,admin

async def execute(env,name,args): return await env[0].execute(name,args,'fixture-ga-only',time.monotonic()+120)

async def test_report_adapts_quota_paging_and_does_not_lose_integer_strings(env):
    result=await execute(env,'ga4_run_report',ARGS)
    assert result['status']=='ok'
    assert result['data']['report']['rows'][0]['metric_values'][0]['value']=='9007199254740993'
    assert result['data']['page']=={'offset':0,'returned_rows':1,'total_rows':1,'has_more':False}
    name,args,credential=env[1].calls[0]
    assert name=='run_report' and credential=='fixture-ga-only' and args['return_property_quota'] is True and args['limit']==1000

@pytest.mark.parametrize('tool,args,key',[('ga4_get_property',{'property_id':'111'},'property'),('ga4_run_realtime_report',{'property_id':'111','dimensions':[],'metrics':['activeUsers']},'report'),('ga4_list_key_events',{'property_id':'111'},'key_events')])
async def test_read_tool_results_keep_upstream_data_under_contract_key(env,tool,args,key):
    result=await execute(env,tool,args)
    assert result['status']=='ok' and key in result['data']

@pytest.mark.parametrize('change',[{'dimensions':['eventName','eventName']},{'metrics':['eventCount','eventCount']}, {'date_ranges':[{'start_date':'2026-11-01','end_date':'2026-10-01'}]}])
async def test_semantic_argument_error_occurs_before_upstream(env,change):
    result=await execute(env,'ga4_run_report',{**ARGS,**change})
    assert result['error']['code']=='INVALID_ARGUMENT' and result['error']['retryable'] is False
    assert not env[1].calls

async def test_invalid_ga_filter_is_nonretryable_and_not_forwarded(env):
    result=await execute(env,'ga4_run_report',{**ARGS,'dimension_filter':{'credential':'never-forward'}})
    assert result['error']['code']=='UPSTREAM_INVALID_ARGUMENT'
    assert not env[1].calls and 'never-forward' not in str(result)

async def test_extra_credentials_fail_input_schema(env):
    with pytest.raises(ToolInputError): await execute(env,'ga4_run_report',{**ARGS,'access_token':'never-forward'})
    assert not env[1].calls

@pytest.mark.parametrize('failure',['UPSTREAM_PERMISSION_DENIED','UPSTREAM_UNAUTHENTICATED','UPSTREAM_QUOTA_EXCEEDED','DEADLINE_EXCEEDED'])
async def test_upstream_error_is_never_success_or_raw_message(env,failure):
    env[1].fail['run_report']=ToolFailure(failure)
    result=await execute(env,'ga4_run_report',ARGS)
    assert result['status']=='error' and result['error']['code']==failure and 'data' not in result

async def test_missing_row_count_is_unknown_and_has_more_uses_requested_limit(env):
    env[1].report.pop('row_count')
    result=await execute(env,'ga4_run_report',{**ARGS,'limit':1})
    assert result['data']['page']['total_rows'] is None and result['data']['page']['has_more'] is True
    assert 'ROW_COUNT_UNKNOWN' in [w['code'] for w in result['warnings']]

async def test_custom_definitions_keep_admin_and_reporting_lists_separate(env):
    result=await execute(env,'ga4_get_custom_definitions',{'property_id':'111'})
    assert result['status']=='ok'
    data=result['data']; assert len(data['registered_metrics'])==1 and len(data['reporting_metrics'])==2
    assert data['registered_dimensions'][0]['description']=='' and data['reporting_dimensions'][0]['deprecated_api_names']==[]
    assert len(data['sources'])==3 and all(s['complete'] and s['error_code'] is None for s in data['sources'])
    assert all(call[-1]=='fixture-ga-only' for call in env[2].calls)

async def test_custom_metadata_failure_still_returns_known_admin_definitions(env):
    env[1].fail['get_custom_dimensions_and_metrics']=ToolFailure('UPSTREAM_UNAVAILABLE')
    result=await execute(env,'ga4_get_custom_definitions',{'property_id':'111'})
    assert result['status']=='partial' and result['data']['registered_metrics']
    source=next(s for s in result['data']['sources'] if s['source']=='ga4_data_metadata')
    assert source['complete'] is False and source['error_code']=='UPSTREAM_UNAVAILABLE'

async def test_custom_pages_are_all_consumed_and_failure_preserves_previous_page(env):
    original=env[2].page
    async def paged(kind,property_id,page_token,credential,deadline):
        if kind=='dimensions':
            if not page_token: return {**await original(kind,property_id,page_token,credential,deadline),'next_page_token':'next'}
            raise ToolFailure('UPSTREAM_UNAVAILABLE')
        return await original(kind,property_id,page_token,credential,deadline)
    env[2].page=paged
    result=await execute(env,'ga4_get_custom_definitions',{'property_id':'111'})
    assert result['status']=='partial' and len(result['data']['registered_dimensions'])==1
    assert next(s for s in result['data']['sources'] if s['source']=='ga4_admin_dimensions')['complete'] is False

async def test_all_custom_sources_failed_returns_error_not_empty_success(env):
    env[1].fail['get_custom_dimensions_and_metrics']=ToolFailure('UPSTREAM_PERMISSION_DENIED')
    env[2].fail={'dimensions':ToolFailure('UPSTREAM_PERMISSION_DENIED'),'metrics':ToolFailure('UPSTREAM_PERMISSION_DENIED')}
    result=await execute(env,'ga4_get_custom_definitions',{'property_id':'111'})
    assert result['status']=='error' and result['error']['code']=='UPSTREAM_PERMISSION_DENIED'

async def test_custom_cross_property_registration_is_not_returned(env):
    async def wrong(*args): return {'items':[{'name':'properties/999/customDimensions/1','parameter_name':'x','scope':'EVENT','display_name':'x'}],'next_page_token':''}
    env[2].page=wrong
    result=await execute(env,'ga4_get_custom_definitions',{'property_id':'111'})
    assert result['status']=='partial' and result['data']['registered_dimensions']==[]
    assert result['data']['registered_metrics']==[]

async def test_observed_default_period_is_90_complete_days_in_property_timezone(env):
    env[1].timezone='America/Los_Angeles'
    result=await execute(env,'ga4_list_observed_events',{'property_id':'111'})
    assert result['data']['period']=={'start_date':'2026-08-18','end_date':'2026-11-15','time_zone':'America/Los_Angeles'}
    assert result['data']['events']==[{'event_name':'generate_lead','event_count':'9007199254740993'}]
    call=next(args for name,args,cred in env[1].calls if name=='run_report')
    assert call['dimensions']==['eventName'] and call['metrics']==['eventCount']
    assert call['order_bys']==[{'dimension':{'dimension_name':'eventName'},'desc':False}]
    assert result['data']['completeness']['pagination_complete'] is True

@pytest.mark.parametrize('dates',[{'start_date':'2026-11-01','end_date':'2026-10-01'},{'start_date':'2025-01-01','end_date':'2026-11-01'}])
async def test_observed_invalid_period_is_rejected_before_api(env,dates):
    result=await execute(env,'ga4_list_observed_events',{'property_id':'111',**dates})
    assert result['error']['code']=='INVALID_ARGUMENT' and not env[1].calls

async def test_observed_1000_plus_events_have_continuation_and_retain_fixed_period(env):
    env[1].report['rows']=[{'dimension_values':[{'value':f'event_{n:04d}'}],'metric_values':[{'value':'1'}]} for n in range(1000)]
    env[1].report['row_count']=1001
    result=await execute(env,'ga4_list_observed_events',{'property_id':'111','start_date':'2026-10-01','end_date':'2026-10-31'})
    assert result['status']=='partial' and result['data']['page']['next_offset']==1000
    assert result['data']['page']['has_more'] is True and result['data']['completeness']['pagination_complete'] is False

async def test_observed_enumeration_cap_stops_without_claiming_complete(env):
    env[1].report['row_count']=100001
    result=await execute(env,'ga4_list_observed_events',{'property_id':'111','start_date':'2026-10-01','end_date':'2026-10-31','offset':99999,'page_size':1000})
    assert result['status']=='partial' and result['data']['page']['next_offset'] is None
    assert result['data']['page']['has_more'] is True and 'ENUMERATION_LIMIT' in result['data']['completeness']['reasons']
    assert next(args for name,args,cred in env[1].calls if name=='run_report')['limit']==1

@pytest.mark.parametrize('metadata,quality,reason',[(None,'unknown','METADATA_UNAVAILABLE'),({'time_zone':'Asia/Tokyo'},'unknown','METADATA_INCOMPLETE'),({**QUALITY,'subject_to_thresholding':True},'restricted','THRESHOLDING'),({**QUALITY,'data_loss_from_other_row':True},'restricted','OTHER_ROW'),({**QUALITY,'sampling_metadatas':[{'samples_read_count':'5','sampling_space_size':'10'}]},'restricted','SAMPLING')])
async def test_observed_quality_never_claims_unrestricted_for_missing_or_restricted_metadata(env,metadata,quality,reason):
    if metadata is None: env[1].report.pop('metadata')
    else: env[1].report['metadata']=metadata
    result=await execute(env,'ga4_list_observed_events',{'property_id':'111'})
    assert result['status']=='partial'
    assert result['data']['completeness']['data_quality']==quality and reason in result['data']['completeness']['reasons']

async def test_timezone_failure_does_not_guess_utc_or_call_report(env):
    env[1].fail['get_property_details']=ToolFailure('UPSTREAM_PERMISSION_DENIED')
    result=await execute(env,'ga4_list_observed_events',{'property_id':'111'})
    assert result['error']['code']=='UPSTREAM_PERMISSION_DENIED'
    assert not any(name=='run_report' for name,args,cred in env[1].calls)


async def test_offset_past_report_end_is_a_valid_empty_page(env):
    env[1].report['rows']=[]
    result=await execute(env,'ga4_run_report',{**ARGS,'offset':100})
    assert result['status']=='ok'
    assert result['data']['page']=={'offset':100,'returned_rows':0,'total_rows':1,'has_more':False}

async def test_invalid_reporting_row_is_source_failure_while_admin_data_survives(env):
    original=env[1].call
    async def malformed(name,args,credential,deadline):
        if name=='get_custom_dimensions_and_metrics':
            return {'custom_dimensions':[{'api_name':'customEvent:x','custom_definition':'not-a-boolean'}],'custom_metrics':[]}
        return await original(name,args,credential,deadline)
    env[1].call=malformed
    result=await execute(env,'ga4_get_custom_definitions',{'property_id':'111'})
    assert result['status']=='partial' and result['data']['registered_dimensions']
    assert result['data']['reporting_dimensions']==[]
    assert next(s for s in result['data']['sources'] if s['source']=='ga4_data_metadata')['complete'] is False


async def test_custom_inventory_deadline_preserves_completed_source_before_outer_timeout(env):
    import asyncio
    original=env[2].page
    async def delayed(kind,*args):
        if kind=='metrics': await asyncio.sleep(.2)
        return await original(kind,*args)
    env[2].page=delayed
    deadline=time.monotonic()+.08
    async with asyncio.timeout(.08):
        result=await env[0].execute('ga4_get_custom_definitions',{'property_id':'111'},'fixture-ga-only',deadline)
    assert result['status']=='partial' and len(result['data']['registered_dimensions'])==1
    assert next(s for s in result['data']['sources'] if s['source']=='ga4_admin_metrics')['error_code']=='DEADLINE_EXCEEDED'

async def test_ready_requires_manifest_verification_and_does_not_hide_failure(env):
    observed=[]
    async def drift(credential,deadline):
        observed.append(credential)
        raise ToolFailure('UPSTREAM_UNAVAILABLE')
    env[1].verify=drift
    with pytest.raises(ToolFailure): await env[0].ready('fixture-ga-only',time.monotonic()+10)
    assert observed==['fixture-ga-only']


async def test_observed_events_reject_wrong_column_headers(env):
    env[1].report['dimension_headers']=[{'name':'sessionSource'}]
    result=await execute(env,'ga4_list_observed_events',{'property_id':'111'})
    assert result['status']=='error' and result['error']['code']=='UPSTREAM_UNAVAILABLE'
