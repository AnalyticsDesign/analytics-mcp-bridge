import pytest

from oauth_support import MemoryDocs
from tool_contracts import ToolFailure


def test_server_catalog_filters_publication_and_pages_each_connection():
    from fixed_catalog import FixedCatalog, Operation
    docs = MemoryDocs()

    def operations(tx, connection):
        for key, property_id in [('visits', '123'), ('users', '123'), ('private', '456')]:
            yield Operation(key, '1', key, {'type': 'object'}, {}, '件数', 'inline',
                            run=lambda *_: None, aliases=('アクセス',), property_id=property_id)

    catalog = FixedCatalog({'ga4': operations})
    docs.atomic(lambda tx: tx.put('resources', '123', {'published': True}))
    def search(**args):
        return docs.atomic(lambda tx: catalog.search(tx, {'connection_id': 'ga4-main', **args}))
    first = search(query='アクセス', limit=1)
    assert [row['operation_key'] for row in first['operations']] == ['users']
    assert search(query='アクセス', limit=1, cursor=first['next_cursor'])['operations'][0]['operation_key'] == 'visits'
    assert search(query='unknown') == {'operations': [], 'next_cursor': None}
    assert [row['operation_key'] for row in search()['operations']] == ['users', 'visits']
    docs.atomic(lambda tx: tx.put('resources', '123', {'published': False}))
    assert search()['operations'] == []
    docs.atomic(lambda tx: tx.put('connections', 'ga4-main', {'kind': 'ga4', 'enabled': False}))
    assert docs.atomic(lambda tx: catalog.connections(tx, {}))['connections'] == []
    with pytest.raises(ToolFailure, match='RESOURCE_NOT_ALLOWED'):
        search()


async def test_product_fixed_profile_through_authenticated_mcp():
    import json
    from pathlib import Path
    from types import SimpleNamespace

    from conftest import running
    from fixed_catalog import FixedCatalog, Operation
    from test_product_gateway import CONFIG, ENV
    from product_app import create_app
    from settings import GatewaySettings
    from test_gateway_mcp import client
    from test_operation_store import setup
    from product_fixtures import ConnectorFixture, CredentialFixture, SchedulerFixture, SinkFixture

    docs, _, _, clock, tokens = setup()
    env = SimpleNamespace(tokens={'alice': tokens[0], 'bob': tokens[1]})
    jobs = {}
    async def run(receipt, args, request_key):
        assert request_key
        jobs[receipt.operation_id] = args['count']
        if args['count'] == 999:
            return {'status': 'complete', 'warnings': [], 'data': {'large': 'x' * (2 * 1024 * 1024)}}
        return {'status': 'pending', 'warnings': []}
    async def read(receipt, ref, cursor, limit):
        return {'status': 'complete', 'data': {'count': jobs[ref]}, 'warnings': []}
    operations = [Operation('count', '1', 'Count visits', {'type': 'object',
        'properties': {'count': {'type': 'integer'}}, 'required': ['count'], 'additionalProperties': False},
        {'count': 1}, '件数', 'job', run, read, property_id='123')]
    app = create_app(GatewaySettings.from_dict(CONFIG, environ=ENV), store=docs,
                     credential_provider=CredentialFixture(), connector=ConnectorFixture(),
                     google=SimpleNamespace(), audit_sink=SinkFixture(), scheduler_verifier=SchedulerFixture(),
                     now=clock, fixed_catalog=FixedCatalog({'ga4': lambda tx, connection: operations}))
    names = ['bridge_list_connections', 'bridge_search_operations', 'bridge_run_operation', 'bridge_get_result']
    manifest = json.loads((Path(__file__).resolve().parents[3] / 'schemas/fixed-mcp-tools.json').read_text())['tools']
    async with running(app) as url, client(url, env) as alice, client(url, env, user='bob') as bob:
        async def check_contract():
            tools = (await alice.list_tools()).tools
            assert [tool.model_dump(by_alias=True, exclude_unset=True, exclude_none=True) for tool in tools] == manifest
        await check_contract()
        from dataclasses import replace
        operations.append(replace(operations[0], key='new_operation'))
        await check_contract()
        assert {row['operation_key'] for row in (await alice.call_tool(names[1], {'connection_id': 'ga4-main'})).structured_content['operations']} == {'count', 'new_operation'}
        assert (await alice.call_tool(names[0], {})).structured_content['connections'][0]['connection_id'] == 'ga4-main'
        scope = {'connection_id': 'ga4-main'}
        search = (await alice.call_tool(names[1], scope)).structured_content
        op = search['operations'][0]
        args = dict(scope, operation_key=op['operation_key'], version=op['version'], arguments={'count': 7}, request_key='first')
        result = (await alice.call_tool(names[2], args)).structured_content
        ref = result['result_ref']
        lookup = dict(scope, result_ref=ref)
        assert (await alice.call_tool(names[3], lookup)).structured_content['data'] == {'count': 7}
        async def denied(session, name, params, code):
            reply = await session.call_tool(name, params)
            assert reply.is_error and code in reply.content[0].text
        assert (await alice.call_tool(names[2], args)).structured_content['result_ref'] == ref
        await denied(alice, names[2], dict(args, arguments={'count': 8}), 'INVALID_ARGUMENT')
        await denied(bob, names[3], lookup, 'RESOURCE_NOT_ALLOWED')
        docs.atomic(lambda tx: tx.put('connections', 'other', {'kind': 'ga4', 'enabled': True}))
        await denied(alice, names[3], dict(lookup, connection_id='other'), 'RESOURCE_NOT_ALLOWED')
        operations[0] = replace(operations[0], property_id='456')
        await denied(alice, names[3], lookup, 'RESOURCE_NOT_ALLOWED')
        operations[0] = replace(operations[0], property_id='123')
        operations.append(replace(operations[0], version='2'))
        page = (await alice.call_tool(names[1], dict(scope, query='Count', limit=1))).structured_content
        assert page['operations'][0]['version'] == '1'
        page = (await alice.call_tool(names[1], dict(scope, query='Count', limit=1, cursor=page['next_cursor']))).structured_content
        assert page['operations'][0]['version'] == '2'
        assert (await alice.call_tool(names[3], lookup)).structured_content['data'] == {'count': 7}
        await denied(alice, names[2], dict(args, version='0'), 'VERSION_UNAVAILABLE')
        await denied(alice, names[2], dict(args, arguments={'count': '7'}), 'INVALID_ARGUMENT')
        await denied(alice, names[2], dict(args, operation_key='unknown'), 'OPERATION_UNAVAILABLE')
        docs.atomic(lambda tx: tx.put('resources', '123', {'published': False}))
        await denied(alice, names[2], args, 'OPERATION_UNAVAILABLE')
        await denied(alice, names[3], lookup, 'OPERATION_UNAVAILABLE')
        assert (await alice.call_tool(names[1], scope)).structured_content['operations'] == []
        await check_contract()
        assert len(jobs) == 1
        rows = [row for (bucket, _), row in docs.docs.items() if bucket == 'operations' and row['action'] == names[2]]
        assert len(rows) == 1 and rows[0]['operation_version'] == '1'
        assert [event['event']['outcome'] for (bucket, key), event in docs.docs.items()
                if bucket == 'audit_outbox' and key.startswith(ref)] == ['accepted', 'completed']
        docs.atomic(lambda tx: tx.put('resources', '123', {'published': True}))
        await denied(alice, names[2], dict(args, arguments={'count': 999}, request_key='oversized'), 'RESULT_TOO_LARGE')
        from uuid import uuid4
        # The oversized execution retains one uncertainty lease. A second
        # admission occupies the remaining user slot before the next MCP call.
        app.operations.admit(tokens[0], None, names[2], str(uuid4()), connection_id='ga4-main', fixed_arguments=dict(args, request_key='held'))
        await denied(alice, names[2], dict(args, request_key='another'), 'RATE_LIMITED')
        assert len(jobs) == 2
        from datetime import datetime, timezone
        def expire(tx):
            original = tx.get('operations', ref)
            tx.put('operations', ref, {**original, 'expires_at': datetime.fromtimestamp(clock() - 1, timezone.utc)})
        docs.atomic(expire)
        await denied(alice, names[3], lookup, 'RESOURCE_NOT_ALLOWED')
        docs.atomic(lambda tx: tx.put('connections', 'ga4-main', {'enabled': False, 'kind': 'ga4'}))
        await denied(alice, names[2], args, 'RESOURCE_NOT_ALLOWED')
        await denied(alice, names[3], lookup, 'RESOURCE_NOT_ALLOWED')


def test_query_catalog_checks_current_published_version_and_connection_acl():
    from bigquery_queries import SavedQueries
    from fixed_catalog import FixedCatalog, Operation
    docs = MemoryDocs()
    cids = ['one', 'two']
    versions = {}
    for cid in cids:
        docs.atomic(lambda tx: tx.put('connections', cid, {'kind': 'bigquery', 'enabled': True, 'acl_state': 'verified'}))
        row = docs.atomic(lambda tx: SavedQueries.draft(tx, cid, 'sales', 0,
                          {'sql': 'SELECT 1', 'description': 'Sales', 'parameters': {}}))
        versions[cid] = row['draft_version']
    def provider(tx, cid):
        yield Operation('sales', versions[cid], 'Monthly sales', {'type': 'object'}, {},
                        '件数', 'inline', run=lambda *_: None, query_id='sales')
    catalog = FixedCatalog({'bigquery': provider})
    def search(cid):
        return docs.atomic(lambda tx: catalog.search(tx, {'connection_id': cid}))['operations']
    for cid in cids:
        assert search(cid) == []
        docs.atomic(lambda tx: SavedQueries.publish(tx, cid, 'sales', 1, versions[cid]))
        assert search(cid)[0]['version'] == versions[cid]
    docs.atomic(lambda tx: tx.put('connections', 'one', {'enabled': True, 'kind': 'bigquery', 'acl_state': 'pending'}))
    assert docs.atomic(lambda tx: catalog.connections(tx, {}))['connections'][0]['connection_id'] == 'two'
    with pytest.raises(ToolFailure, match='RESOURCE_NOT_ALLOWED'):
        search('one')


async def test_product_deployment_setting_selects_fixed_discovery():
    from test_product_gateway import CONFIG, ENV
    from settings import GatewaySettings
    from product_app import create_app
    from product_fixtures import ConnectorFixture, CredentialFixture, SchedulerFixture, SinkFixture
    from types import SimpleNamespace
    from test_operation_store import setup
    from test_gateway_mcp import client
    from conftest import running
    docs, _, _, clock, tokens = setup()
    docs.atomic(lambda tx: tx.put('companies', 'client', {'resources': [
        {'connection_id': 'ga4-main', 'kind': 'ga4_property', 'external_id': 'properties/123'}]}))
    settings = GatewaySettings.from_dict({**CONFIG, 'mcp_profile': 'fixed'}, environ=ENV)
    app = create_app(settings, store=docs, now=clock, credential_provider=CredentialFixture(),
                     connector=ConnectorFixture(), google=SimpleNamespace(), audit_sink=SinkFixture(),
                     scheduler_verifier=SchedulerFixture())
    async with running(app) as url, client(url, SimpleNamespace(tokens={'alice': tokens[0]})) as session:
        scope = {'connection_id': 'ga4-main'}
        operations = (await session.call_tool('bridge_search_operations', scope)).structured_content['operations']
        op = next(row for row in operations if row['operation_key'] == 'list_resources')
        result = await session.call_tool('bridge_run_operation', {**scope, 'operation_key': op['operation_key'],
            'version': op['version'], 'arguments': op['example']})
        assert {r['external_id'] for r in result.structured_content['data']['resources']} == {
            'properties/123', 'properties/456', 'properties/789', 'properties/999'}
        search = dict(scope, operation_key='resources.search', version='1')
        async def find(**arguments):
            reply = await session.call_tool('bridge_run_operation', dict(search, arguments=arguments))
            assert not reply.is_error
            return reply.structured_content
        company = await find(company_id='client')
        assert [r['external_id'] for r in company['data']['resources']] == ['properties/123']
        first = await find(unclassified=True, limit=1)
        assert [r['external_id'] for r in first['data']['resources']] == ['properties/456']
        rest = await find(unclassified=True, cursor=first['next_cursor'])
        assert [r['external_id'] for r in rest['data']['resources']] == ['properties/789', 'properties/999']



def test_job_registration_requires_a_result_reader():
    from fixed_catalog import Operation
    with pytest.raises(ValueError, match='result reader'):
        Operation('report', '1', 'Report', {'type': 'object'}, {}, 'Rows', 'job', run=lambda: None)


def test_uncertain_idempotent_job_recovers_with_one_result_reference():
    from uuid import uuid4
    from fixed_catalog import FixedCatalog, Operation, ReplayedJob
    from operation_store import OperationStore
    from test_operation_store import setup

    docs, core, definitions, clock, tokens = setup()
    op = Operation('submit', '1', 'Job', {'type': 'object'}, {}, 'Rows', 'job',
                   run=lambda *_: None, read=lambda *_: None, recoverable_job=True)
    policy = OperationStore(core, definitions, now=clock, fixed_catalog=FixedCatalog({'ga4': lambda tx, cid: [op]}))
    args = dict(connection_id='ga4-main', operation_key='submit', version='1', request_key='retry', arguments={})
    def admit():
        return policy.admit(tokens[0], None, 'bridge_run_operation', str(uuid4()),
                            connection_id='ga4-main', fixed_arguments=args)
    first = admit()
    policy.abandon(first)
    second = admit()
    assert second.result_ref == first.result_ref == first.operation_id
    assert first.operation_id != second.operation_id
    with pytest.raises(ToolFailure, match='RATE_LIMITED'):
        admit()
    policy.finish(second, {'status': 'ok', 'reported_status': 'pending'})
    assert admit() == ReplayedJob(first.result_ref, 'pending')
    read = dict(connection_id='ga4-main', result_ref=first.result_ref)
    receipt = policy.admit(tokens[0], None, 'bridge_get_result', str(uuid4()), connection_id='ga4-main', fixed_arguments=read)
    assert receipt.data_snapshot.key == 'submit'
    assert docs.atomic(lambda tx: tx.get('operations', first.operation_id))['status'] == 'unknown'


async def test_canary_users_receive_their_own_contract_on_the_same_url():
    import asyncio
    from bigquery_connector import BigQueryConnector
    from types import SimpleNamespace
    from conftest import running
    from test_product_gateway import CONFIG, ENV
    from product_app import create_app
    from settings import GatewaySettings
    from product_fixtures import ConnectorFixture, CredentialFixture, SchedulerFixture, SinkFixture
    from test_gateway_mcp import client
    from test_operation_store import setup
    docs, _, _, clock, tokens = setup(count=2)
    docs.atomic(lambda tx: tx.put("connections", "sales", {"kind": "bigquery", "enabled": True, "acl_state": "verified", "published_views": []}))
    cfg = {**CONFIG, 'mcp_profile': 'fixed', 'fixed_profile_user_ids': ['reader0']}
    app = create_app(GatewaySettings.from_dict(cfg, environ=ENV), store=docs, google=SimpleNamespace(),
                     credential_provider=CredentialFixture(), connector=ConnectorFixture(),
                     audit_sink=SinkFixture(), scheduler_verifier=SchedulerFixture(), now=clock,
                     bigquery=BigQueryConnector(docs, None, now=clock))
    users = SimpleNamespace(tokens={'alice': tokens[0], 'bob': tokens[1]})
    async with running(app) as url, client(url, users) as alice, client(url, users, user='bob') as bob:
        new, old = await asyncio.gather(alice.list_tools(), bob.list_tools())
        assert len(new.tools) == 4 and len(old.tools) == 14
        fixed_list, legacy_list = await asyncio.gather(
            alice.call_tool('bridge_list_connections', {}), bob.call_tool('bridge_list_connections', {}))
        assert 'connections' in fixed_list.structured_content
        assert 'connections' in legacy_list.structured_content['data']
        accepted = docs.atomic(lambda tx: tx.scan('operations', limit=100))
        from mcp.shared.exceptions import MCPError
        with pytest.raises(MCPError, match='legacy profile'):
            await bob.call_tool('bridge_search_operations', {'connection_id': 'ga4-main'})
        assert docs.atomic(lambda tx: tx.scan('operations', limit=100)) == accepted
        for session in (alice, bob):
            result = await session.call_tool('bridge_list_resources', {})
            assert result.structured_content['status'] == 'ok'
            assert result.structured_content['data']['resources']


def test_empty_pilot_keeps_every_user_on_legacy():
    from gateway_mcp import ToolProfiles
    from test_product_gateway import CONFIG, ENV
    from settings import GatewaySettings

    config = {**CONFIG, 'mcp_profile': 'fixed', 'fixed_profile_user_ids': []}
    settings = GatewaySettings.from_dict(config, environ=ENV)
    legacy, fixed = object(), object()
    profiles = ToolProfiles(legacy, fixed, settings.fixed_profile_user_ids)
    assert profiles.for_user('reader0') is legacy
