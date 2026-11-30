"""Published GA4 operations for the fixed MCP profile."""
from dataclasses import replace
from functools import partial

from definition_store import DefinitionStore
from fixed_catalog import Operation
from ga4_connector import context_result
from operation_store import property_key, published_property
from tool_contracts import ToolContracts, ToolFailure


# Include the property in each invocation so one operation version covers all published properties.
GA4_READS = (
    ("property.get", "ga4_get_property", ("プロパティ設定",), "GA4 property settings."),
    ("report.run", "ga4_run_report", ("レポート", "集計"), "Report rows, metadata, quota and page information."),
    ("realtime.run", "ga4_run_realtime_report", ("リアルタイム",), "Realtime report rows and metadata."),
    ("key_events.list", "ga4_list_key_events", ("キーイベント",), "Configured GA4 key events."),
    ("custom_definitions.get", "ga4_get_custom_definitions", ("カスタム定義", "ディメンション", "指標"),
     "Registered and reporting dimensions and metrics, with source completeness."),
    ("observed_events.list", "ga4_list_observed_events", ("観測イベント", "イベント一覧"),
     "Event counts, property-local period, completeness and next offset."),
)

_PAGE = {"type": "object", "properties": {
    "cursor": {"type": "string", "pattern": "^[1-9][0-9]{0,29}$"},
    "limit": {"type": "integer", "minimum": 1, "maximum": 100}},
    "additionalProperties": False}


def _inline(value):
    if value["status"] == "error":
        error = value["error"]
        raise ToolFailure(error["code"], details=error.get("details", ()), retry_after=error.get("retry_after_seconds"))
    return {"status": "partial" if value["status"] == "partial" else "complete", "data": value["data"],
            "warnings": [item["code"] + ": " + item["message"] for item in value["warnings"]]}


async def _snapshot(value, receipt, arguments, request_key):
    return value


def ga4_operations(store, connector, provider):
    contracts = ToolContracts()
    definitions = DefinitionStore()

    async def execute(name, receipt, arguments, request_key):
        try:
            credential = await provider.get("ga4-main")
        except Exception:
            raise ToolFailure("UPSTREAM_UNAUTHENTICATED") from None
        if not isinstance(credential, str) or not credential:
            raise ToolFailure("UPSTREAM_UNAUTHENTICATED")
        value = await connector.execute(name, arguments, credential, receipt.deadline, request_id=receipt.operation_id)
        contracts.validate_output(name, value)
        return _inline(value)

    def registration(key, name, aliases, result, *, snapshot=None, schema=None):
        legacy = contracts.manifest[name]
        args_schema = schema or legacy["inputSchema"]
        example = {}
        if "property_id" in args_schema["properties"]:
            example["property_id"] = "123"
        if key in {"report.run", "realtime.run"}:
            example.update(dimensions=[], metrics=["activeUsers"])
        if key == "report.run":
            example["date_ranges"] = [{"start_date": "7daysAgo", "end_date": "yesterday"}]
        description = legacy["description"]
        if key == "report.run":
            description = "Run a read-only GA4 report for a published property. For business definitions search for context."
        if name.startswith("ga4_"):
            description += " Retrying after a disconnect performs another read."

        def bind(tx, arguments):
            pid = property_key(arguments["property_id"]) if "property_id" in arguments else None
            bound = replace(op, property_id=pid)
            if snapshot is not None:
                bound = replace(bound, run=partial(_snapshot, snapshot(tx, arguments)))
            return bound

        op = Operation(key, "1", description, args_schema, example, result, "inline",
                       partial(execute, name), aliases=(name, *aliases), bind=bind)
        return op

    def context(tx, arguments):
        pid = arguments["property_id"]
        value = context_result(contracts, definitions.read_context(tx, pid), pid, None)
        result = _inline(value)
        result["data"] = {**result["data"], "context_status": value["status"]}
        return result

    def resources(tx, arguments):
        limit = arguments.get("limit", 100)
        rows = tx.scan("resources", limit=limit + 1, after=arguments.get("cursor"), where=("published", "==", True))
        page = [published_property(key, row) for key, row in rows[:limit]]
        return {"status": "complete", "warnings": [], "data": {"resources": page},
                "next_cursor": page[-1]["property_id"] if len(rows) > limit else None}

    registered = (
        *(registration(*item) for item in GA4_READS),
        registration("context.get", "bridge_get_context", ("業務定義", "コンテキスト"),
                     "Published company and property definitions. context_status is not_configured when both are missing.",
                     snapshot=context),
        registration("resources.list", "bridge_list_resources", ("プロパティ一覧",),
                     "Published GA4 property identifiers and display names. Pass next_cursor as cursor for the next page.",
                     snapshot=resources, schema=_PAGE),
    )

    def operations(tx, cid):
        # The existing GA4 reader, ACL and definition streams all belong to ga4-main.
        return registered if cid == "ga4-main" else ()

    return operations
