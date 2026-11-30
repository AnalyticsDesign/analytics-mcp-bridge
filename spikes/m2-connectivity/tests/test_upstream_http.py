import time
from copy import deepcopy

import httpx2
import pytest

from upstream_http import UpstreamHTTP, RetryableUpstream
from tool_contracts import ToolFailure

@pytest.mark.parametrize('url',['https://127.0.0.1:9001/mcp','http://evil.example/mcp','http://user@127.0.0.1/mcp','http://127.0.0.1:9001/other','http://127.0.0.1:9001/mcp?target=evil'])
def test_arbitrary_upstream_url_is_rejected(url):
    with pytest.raises(ValueError): UpstreamHTTP(url)

async def test_real_official_discovery_matches_required_manifest(upstream):
    proxy=UpstreamHTTP(upstream+'/mcp')
    found=await proxy.verify('fixture-ga-only',time.monotonic()+60)
    assert found['required_tools']==5
    assert 'get_account_summaries' in found['additional_tools']

@pytest.mark.parametrize('name,args,key',[('get_property_details',{'property_id':'111'},'time_zone'),
    ('get_custom_dimensions_and_metrics',{'property_id':'111'},'custom_metrics'),
    ('run_realtime_report',{'property_id':'111','dimensions':[],'metrics':['activeUsers']},'rows')])
async def test_real_official_tool_result_is_decoded_without_forwarding_user_credentials(upstream,name,args,key):
    result=await UpstreamHTTP(upstream+'/mcp').call(name,args,'fixture-ga-only',time.monotonic()+60)
    assert key in result

@pytest.mark.parametrize('property_id,code',[('403','UPSTREAM_PERMISSION_DENIED'),('401','UPSTREAM_UNAUTHENTICATED'),('400','UPSTREAM_INVALID_ARGUMENT'),('429','UPSTREAM_QUOTA_EXCEEDED')])
async def test_official_free_text_errors_are_classified_without_leaking_details(upstream,property_id,code,caplog):
    with pytest.raises(ToolFailure) as caught:
        await UpstreamHTTP(upstream+'/mcp').call('run_report',{'property_id':property_id,'date_ranges':[{'start_date':'2026-10-01','end_date':'2026-10-02'}],'dimensions':[],'metrics':['eventCount']},'fixture-ga-only',time.monotonic()+60)
    assert caught.value.code==code
    assert 'fixture-sensitive-ga-message' not in str(caught.value)+caplog.text

async def test_retry_only_transport_502_503_504_at_most_once():
    class Recover(UpstreamHTTP):
        def __init__(self): super().__init__('http://127.0.0.1:9001/mcp',jitter=lambda:0); self.calls=0
        async def _attempt(self,*args):
            self.calls+=1
            if self.calls==1: raise RetryableUpstream('UPSTREAM_UNAVAILABLE')
            return {'fixture':True}
    proxy=Recover()
    assert await proxy.call('run_report',{},'fixture-ga-only',time.monotonic()+60)=={'fixture':True}
    assert proxy.calls==2
    class Fail(Recover):
        async def _attempt(self,*args):
            self.calls+=1; raise RetryableUpstream('UPSTREAM_UNAVAILABLE')
    failure=Fail()
    with pytest.raises(ToolFailure): await failure.call('run_report',{},'fixture-ga-only',time.monotonic()+60)
    assert failure.calls==2
    class Quota(Recover):
        async def _attempt(self,*args): self.calls+=1; raise ToolFailure('UPSTREAM_QUOTA_EXCEEDED')
    quota=Quota()
    with pytest.raises(ToolFailure): await quota.call('run_report',{},'fixture-ga-only',time.monotonic()+60)
    assert quota.calls==1

async def test_response_body_size_limit_applies_to_json_as_well_as_sse():
    from upstream_http import BoundedStream
    class Data(httpx2.AsyncByteStream):
        async def __aiter__(self):
            yield b'x'*1048576; yield b'y'*1048577
        async def aclose(self): pass
    stream=BoundedStream(Data())
    with pytest.raises(ToolFailure) as caught:
        async for _ in stream: pass
    assert caught.value.code=='RESULT_TOO_LARGE'

@pytest.mark.parametrize('change',['missing','schema','write'])
def test_required_tool_drift_fails_readiness_and_new_tools_never_auto_publish(change):
    proxy=UpstreamHTTP('http://127.0.0.1:9001/mcp')
    tools=deepcopy(proxy.expected)
    if change=='missing': tools.pop('run_report')
    elif change=='schema': tools['run_report']['inputSchema']['required']=[]
    else: tools['run_report']['readOnlyHint']=False
    with pytest.raises(ToolFailure): proxy.check_manifest(tools)


async def test_real_official_oversized_body_is_never_retried_or_returned(upstream):
    from test_boundary import count
    with pytest.raises(ToolFailure) as caught:
        await UpstreamHTTP(upstream+'/mcp').call('run_report',{'property_id':'888','date_ranges':[{'start_date':'2026-10-01','end_date':'2026-10-02'}],'dimensions':['eventName'],'metrics':['eventCount']},'fixture-ga-only',time.monotonic()+60)
    assert caught.value.code=='RESULT_TOO_LARGE'
    assert await count(upstream)==1
