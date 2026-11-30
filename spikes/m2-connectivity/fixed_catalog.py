"""Server-owned, connection-scoped operation definitions for the fixed MCP profile."""
import asyncio
import json
import re
from dataclasses import dataclass, replace
from functools import partial
from typing import Callable
from uuid import UUID

from jsonschema import Draft202012Validator, FormatChecker

from bigquery_queries import _key as saved_query_key
from company_resources import CompanyResources, RELEASE_PROBE_ID
from definition_store import DefinitionStore
from semantic_definitions import semantic_target_schema
from tool_contracts import ToolFailure


@dataclass(frozen=True)
class ReplayedJob:
    result_ref: str
    status: str


@dataclass(frozen=True)
class Operation:
    key: str
    version: str
    description: str
    arguments_schema: dict
    example: dict
    result_description: str
    mode: str
    run: Callable
    read: Callable | None = None
    aliases: tuple = ()
    property_id: str | None = None
    view: str | None = None
    query_id: str | None = None
    scope_revision: int | None = None
    bind: Callable | None = None
    recoverable_job: bool = False

    def __post_init__(self):
        if self.mode == 'job' and not callable(self.read):
            raise ValueError('A job operation requires a result reader')
        if self.mode not in {'inline', 'job'} or not callable(self.run):
            raise ValueError('Invalid operation registration')

    @property
    def scope(self):
        scope = dict(property_id=self.property_id, view=self.view, query_id=self.query_id)
        if self.scope_revision is not None:
            scope['scope_revision'] = self.scope_revision
        return scope

    def public(self, connection):
        return dict(connection_id=connection, operation_key=self.key, version=self.version,
                    description=self.description, arguments_schema=self.arguments_schema,
                    example=self.example, result_description=self.result_description, mode=self.mode)


def _page(items, args, field, sort_key):
    needle = args.get('query', '').casefold()
    limit = args.get('limit', 25)
    cursor = args.get('cursor', '')
    matched = sorted((row for row, terms in items
                      if sort_key(row) > cursor and any(needle in term.casefold() for term in terms)),
                     key=sort_key)
    page = matched[:limit]
    return {field: page, 'next_cursor': sort_key(page[-1]) if len(matched) > limit else None}


async def inline_snapshot(value, receipt, arguments, request_key):
    return value


def latest_attempt(tx, root):
    if 'latest_attempt' in root:
        return tx.get('operations', root['latest_attempt']) or {}
    return root


def completed_result(tx, root, now):
    return (root['action'] == 'bridge_run_operation' and root.get('has_result')
            and root['expires_at'].timestamp() > now and latest_attempt(tx, root).get('status') == 'completed')


class FixedCatalog:
    def __init__(self, providers, legacy_result=None):
        self.legacy_result = legacy_result
        self.providers = dict(providers)

    def _connections(self, tx):
        for item in CompanyResources.connections(tx):
            kind = item['kind']
            if kind not in self.providers:
                continue
            cid = item['connection_id']
            config = tx.get('connections', cid) or {}
            if kind == 'bigquery' and config.get('acl_state') != 'verified':
                continue
            name = config.get('display_name') or cid
            yield {**item, 'name': name, 'description': config.get('description') or name}

    def connections(self, tx, args):
        return _page(((row, row.values()) for row in self._connections(tx)), args,
                     'connections', lambda row: row['connection_id'])

    def _kind(self, tx, cid):
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,150}', cid):
            raise ToolFailure('RESOURCE_NOT_ALLOWED')
        if cid == RELEASE_PROBE_ID:
            config = tx.get('release_probes', cid)
        else:
            config = tx.get('connections', cid)
        if config is None and cid == 'ga4-main':
            config = {'kind': 'ga4', 'enabled': True}
        if (not config or config.get('enabled') is not True or config.get('kind') not in self.providers
                or (config['kind'] == 'bigquery' and config.get('acl_state') != 'verified')):
            raise ToolFailure('RESOURCE_NOT_ALLOWED')
        return config['kind']

    def _operations(self, tx, cid, kind, key=None):
        seen = set()
        lookup = getattr(self.providers[kind], 'lookup', None)
        if key is not None and lookup is not None:
            operations = lookup(tx, cid, key=key)
        else:
            operations = self.providers[kind](tx, cid)
        for op in operations:
            if op.property_id and (cid != 'ga4-main' or
                    (tx.get('resources', op.property_id) or {}).get('published') is not True):
                continue
            if op.view and op.view not in (tx.get('connections', cid) or {}).get('published_views', []):
                continue
            if op.query_id:
                saved = tx.get('bq_queries', saved_query_key(cid, op.query_id)) or {}
                if saved.get('published_version') != op.version:
                    continue
            identity = (op.key, op.version)
            if identity in seen:
                raise ValueError('Duplicate published operation key')
            seen.add(identity)
            yield op

    def search(self, tx, args):
        cid = args['connection_id']
        kind = self._kind(tx, cid)
        search = getattr(self.providers[kind], 'search', None)
        if search is not None:
            return search(tx, cid, args)
        return _page(((op.public(cid), (op.key, op.description, *op.aliases))
                      for op in self._operations(tx, cid, kind)), args, 'operations',
                     lambda row: json.dumps([row['operation_key'], row['version']], ensure_ascii=False))

    def resolve(self, tx, cid, key, version):
        kind = self._kind(tx, cid)
        versions = {op.version: op for op in self._operations(tx, cid, kind, key) if op.key == key}
        if version not in versions:
            raise ToolFailure('VERSION_UNAVAILABLE' if versions else 'OPERATION_UNAVAILABLE')
        return versions[version]

    def prepare(self, tx, name, args, actor, now):
        if name == 'bridge_list_connections':
            return self.connections(tx, args)
        if name == 'bridge_search_operations':
            return self.search(tx, args)
        cid = args['connection_id']
        if name == 'bridge_get_result':
            ref = args['result_ref']
            try:
                valid = str(UUID(ref)) == ref
            except ValueError:
                valid = False
            row = tx.get('operations', ref) if valid else None
            # Legacy callers choose their own UUID. It can coincide with the
            # receipt of a different MCP call in the independent audit ledger.
            fixed_run = row is not None and row['action'] == 'bridge_run_operation'
            if valid and not fixed_run and self.legacy_result is not None:
                key, version = self.legacy_result(tx, cid, actor, ref)
                op = self.resolve(tx, cid, key, version)
            else:
                if (not row or row['actor_id'] != actor or row.get('connection_id') != cid
                        or not completed_result(tx, row, now) or row.get('result_ref', ref) != ref):
                    raise ToolFailure('RESOURCE_NOT_ALLOWED')
                op = self.resolve(tx, cid, row['operation_key'], row['operation_version'])
                if row['result_scope'] != op.scope:
                    raise ToolFailure('RESOURCE_NOT_ALLOWED')
            if op.read is None:
                raise ToolFailure('RESOURCE_NOT_ALLOWED')
        else:
            op = self.resolve(tx, cid, args['operation_key'], args['version'])
            if not Draft202012Validator(op.arguments_schema, format_checker=FormatChecker()).is_valid(args['arguments']):
                raise ToolFailure('INVALID_ARGUMENT')
            if op.bind is not None:
                op = op.bind(tx, args['arguments'])
            if op.mode == 'job' and not args.get('request_key'):
                raise ToolFailure('INVALID_ARGUMENT')
        return op


def product_catalog(store, connector, provider, bigquery):
    """Install the shared resource reader. Data adapters register their own operations."""

    definitions = DefinitionStore()
    semantic_schema = {"type": "object", "properties": {"target": semantic_target_schema()},
                       "additionalProperties": False}

    def common(tx, cid, *, semantic_enabled=True):
        async def read_resources(receipt, args, request_key):
            def current(transaction):
                return [row for row in CompanyResources.published(transaction) if row['connection_id'] == cid]
            rows = await asyncio.to_thread(store.atomic, current)
            return {'status': 'complete', 'data': {'resources': rows}, 'warnings': []}

        yield Operation('list_resources', '1', 'List published resources for this connection.',
                        {'type': 'object', 'properties': {}, 'additionalProperties': False}, {},
                        'Published resource identifiers.', 'inline', read_resources,
                        aliases=('リソース', '公開対象'))

        async def search_resources(receipt, args, request_key):
            def current(transaction):
                rows = CompanyResources.search(transaction, args.get('company_id'),
                                               unclassified=args.get('unclassified', False))
                items = ((row, [row['external_id']]) for row in rows if row['connection_id'] == cid)
                return _page(items, args, 'resources', lambda row: row['external_id'])
            page = await asyncio.to_thread(store.atomic, current)
            return {'status': 'complete', 'data': {'resources': page['resources']},
                    'next_cursor': page['next_cursor'], 'warnings': []}

        yield Operation('resources.search', '1', 'Find published resources by company or unclassified status. '
                        'Pass next_cursor as cursor to get another page.',
                        {'type': 'object', 'properties': {
                            'company_id': {'type': 'string', 'pattern': '^[a-z][a-z0-9_-]{0,62}$'},
                            'unclassified': {'type': 'boolean'}, 'cursor': {'type': 'string', 'minLength': 1},
                            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}},
                         'not': {'required': ['company_id', 'unclassified']}, 'additionalProperties': False}, {},
                        'Published resource identifiers for this connection.', 'inline', search_resources,
                        aliases=('会社', '未分類'))

        if not semantic_enabled:
            return

        def bind_semantic(transaction, arguments):
            # Resolve the target, its references and all pointers in the admission transaction.
            target = arguments.get("target")
            result = definitions.read_semantic(transaction, cid, target)
            pid = target["external_id"].removeprefix("properties/") if target and target["kind"] == "ga4_property" else None
            return replace(semantic, property_id=pid, run=partial(inline_snapshot, result))

        semantic = Operation("semantic_context.get", "1",
                             "Read published company and connection definitions. Supply a published target for "
                             "resource grain, keys, metric aggregation and effective dates. Use the catalog version "
                             "of query.<id> for a saved query target.",
                             semantic_schema, {}, "Published definitions, version metadata and missing-scope warnings.",
                             "inline", inline_snapshot, bind=bind_semantic,
                             aliases=("業務定義", "セマンティック", "指標", "粒度", "集計方法"))
        yield semantic

    from fixed_ga4 import ga4_operations
    ga4 = ga4_operations(store, connector, provider)
    def ga4_catalog(tx, cid):
        yield from common(tx, cid, semantic_enabled=cid == "ga4-main")
        yield from ga4(tx, cid)

    providers = {'ga4': ga4_catalog}
    if bigquery is None:
        return FixedCatalog(providers)

    from fixed_bigquery import BigQueryCatalog
    bq = BigQueryCatalog(bigquery, common)
    providers['bigquery'] = bq
    return FixedCatalog(providers, bq.legacy_result)
