from types import SimpleNamespace
import time

import pytest

from conftest import running
from ga4_connector import GA4Connector
from gateway_mcp import create_gateway_mcp_app
from identity_core import IdentityCore
from oauth_http import create_oauth_app
from test_gateway_mcp import env, client, payload, EXAMPLES
from upstream_http import UpstreamHTTP
from test_boundary import count

class DirectAdminFixture:
    async def page(self,kind,property_id,page_token,credential,deadline):
        assert credential=='fixture-ga-only' and page_token=='' and deadline>time.monotonic()
        segment='customDimensions' if kind=='dimensions' else 'customMetrics'
        return {'items':[{'name':f'properties/{property_id}/{segment}/1','parameter_name':'lead','scope':'EVENT','display_name':'Lead'}],'next_page_token':''}

def attach(env,upstream):
    async def fixed(name):
        assert name=='ga4-main'; env.credentials.calls.append(name); return 'fixture-ga-only'
    env.credentials.get=fixed
    connector=GA4Connector(UpstreamHTTP(upstream+'/mcp'),DirectAdminFixture())
    env.mcp=create_gateway_mcp_app(connector,env.policy,env.credentials)
    env.app=create_oauth_app(env.core,IdentityCore(env.docs,'https://bridge.example'),SimpleNamespace(),mcp_app=env.mcp)

@pytest.mark.parametrize('mode',['auto','legacy'])
async def test_eight_tools_cross_oauth_gateway_real_official_mcp_and_ga_sdk_fixture(env,upstream,mode):
    attach(env,upstream)
    async with running(env.app) as url, client(url,env,mode=mode) as mcp:
        for name,example in EXAMPLES.items():
            response=await mcp.call_tool(name,example['input'])
            value=payload(response)
            assert not response.is_error, (name,value)
            if name=='bridge_get_context': assert value['status']=='not_configured'
            if name=='ga4_run_report': assert value['data']['report']['rows'][0]['dimension_values'][0]['value']=='fixture-123456789'
            if name=='ga4_get_custom_definitions': assert len(value['data']['sources'])==3
    assert await count(upstream)==7

async def test_private_property_all_six_ga_tools_are_rejected_before_real_upstream(env,upstream):
    attach(env,upstream)
    async with running(env.app) as url, client(url,env) as mcp:
        credential_baseline=list(env.credentials.calls)
        for name,example in EXAMPLES.items():
            if name.startswith('ga4_'):
                response=await mcp.call_tool(name,{**example['input'],'property_id':'999'})
                assert response.is_error and payload(response)['error']['code']=='RESOURCE_NOT_ALLOWED'
    assert await count(upstream)==0 and env.credentials.calls==credential_baseline
