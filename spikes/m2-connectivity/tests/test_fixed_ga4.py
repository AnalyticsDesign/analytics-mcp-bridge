from datetime import datetime, timezone
import json
from types import SimpleNamespace

from jsonschema import Draft202012Validator

from conftest import running
from ga4_connector import GA4Connector
from test_ga4_connector import Admin, ARGS, Upstream
from test_gateway_mcp import Credentials, client, company
from test_definition_store import imported, published as publish_definition
from definition_store import DefinitionStore
from test_operation_store import setup
from test_product_gateway import CONFIG, ENV
from product_fixtures import SchedulerFixture, SinkFixture
from tool_contracts import ToolFailure

SCOPE = {"connection_id": "ga4-main"}
PROPERTY = {"property_id": "111"}
CASES = {
    "resources.list": ("bridge_list_resources", {}),
    "resources.search": ("bridge_search_resources", {}),
    "context.get": ("bridge_get_context", PROPERTY),
    "property.get": ("ga4_get_property", PROPERTY),
    "report.run": ("ga4_run_report", ARGS),
    "realtime.run": ("ga4_run_realtime_report", {**PROPERTY, "dimensions": [], "metrics": ["activeUsers"]}),
    "key_events.list": ("ga4_list_key_events", PROPERTY),
    "custom_definitions.get": ("ga4_get_custom_definitions", PROPERTY),
    "observed_events.list": ("ga4_list_observed_events", {**PROPERTY, "page_size": 1}),
}


class FixtureUpstream(Upstream):
    async def verify(self, credential, deadline):
        return True


def test_ga4_registration_uses_valid_examples():
    from fixed_ga4 import ga4_operations
    docs, *_ = setup()
    registered = ga4_operations(docs, None, None)
    ops = docs.atomic(lambda tx: registered(tx, "ga4-main"))
    assert {op.key for op in ops} == CASES.keys() - {"resources.search"}
    assert all(Draft202012Validator(op.arguments_schema).is_valid(op.example) for op in ops)


async def test_product_fixed_ga4_matches_legacy_and_rechecks_publication():
    from product_app import create_app
    from settings import GatewaySettings

    docs, _, _, clock, tokens = setup(count=1)
    upstream, admin, credentials = FixtureUpstream(), Admin(), Credentials()
    # 日時を固定し、観測イベントとカスタム定義の取得日時まで両経路で比較する。
    connector = GA4Connector(upstream, admin, utc_now=lambda: datetime(2026, 11, 17, tzinfo=timezone.utc))
    upstream.report["metadata"]["subject_to_thresholding"] = True
    upstream.report["row_count"] = 2
    admin.fail["metrics"] = ToolFailure("UPSTREAM_PERMISSION_DENIED")
    profile = {"execution_project": "billing-project", "source_project": "source-project", "source_dataset": "src",
               "location": "US", "maximum_bytes_billed": 1000, "views": ["source-project.pub.sales"],
               "free_account": "reader-free@source-project.iam.gserviceaccount.com",
               "fixed_account": "reader-fixed@source-project.iam.gserviceaccount.com"}

    def app(mode):
        settings = GatewaySettings.from_dict({**CONFIG, "connection_profiles": {"demo": profile},
                                              "mcp_profile": mode}, environ=ENV)
        return create_app(settings, store=docs, credential_provider=credentials, connector=connector,
                          google=SimpleNamespace(), audit_sink=SinkFixture(), scheduler_verifier=SchedulerFixture(), now=clock)

    def publish(value):
        docs.atomic(lambda tx: tx.put("resources", "111", {"published": value, "display_name": "Fixture 111"}))

    publish(True)
    user = SimpleNamespace(tokens={"alice": tokens[0]})
    async with (running(app("legacy")) as old_url, running(app("fixed")) as url,
                client(old_url, user) as old, client(url, user) as fixed):
        discovery = (await fixed.call_tool("bridge_search_operations", SCOPE)).structured_content
        versions = {op["operation_key"]: op["version"] for op in discovery["operations"]}
        assert CASES.keys() <= versions.keys()

        async def run(key, arguments, **extra):
            return await fixed.call_tool("bridge_run_operation", {**SCOPE, "operation_key": key,
                                         "version": versions[key], "arguments": arguments, **extra})

        for key, (name, args) in CASES.items():
            legacy = (await old.call_tool(name, args)).structured_content
            result = (await run(key, args)).structured_content
            assert result["status"] == ("partial" if legacy["status"] == "partial" else "complete")
            assert result["warnings"] == [w["code"] + ": " + w["message"] for w in legacy["warnings"]]
            expected = legacy["data"]
            if key == "context.get":
                expected = {**expected, "context_status": legacy["status"]}
                assert expected["context_status"] == "not_configured"
            assert result["data"] == expected, key

        definitions = (DefinitionStore(now=clock), docs)
        version = imported(definitions, company("Fixture company")["document"])
        publish_definition(definitions, version)
        configured = (await run("context.get", PROPERTY)).structured_content
        legacy_context = (await old.call_tool("bridge_get_context", PROPERTY)).structured_content
        assert configured["data"] == {**legacy_context["data"], "context_status": "ok"}
        assert configured["warnings"] == ["CONTEXT_PARTIAL: Some published definitions are not configured."]

        from tool_contracts import ROOT
        doc = json.loads((ROOT / "config/examples/ga4-definition.json").read_text())
        target = {"kind": "ga4_property", "external_id": "properties/111"}
        doc["target"].update(target)
        doc["definitions"] = []
        draft = imported(definitions, doc)
        publish_definition(definitions, draft)
        common = (await run("semantic_context.get", {"target": target})).structured_content
        legacy_property = (await run("context.get", PROPERTY)).structured_content["data"]["property"]
        assert common["data"]["resource"] == legacy_property
        assert common["data"]["resource"]["version_id"] == draft["version_id"]
        assert common["data"]["company"] == configured["data"]["company"]
        assert common["warnings"] == ["CONNECTION_NOT_CONFIGURED"]

        start = len(upstream.calls)
        for _ in range(2):
            assert not (await run("property.get", PROPERTY, request_key="same")).is_error
        assert len(upstream.calls) == start + 2
        continuation = {**PROPERTY, "offset": 1, "start_date": "2026-08-19", "end_date": "2026-11-16"}
        last_page = (await run("observed_events.list", continuation)).structured_content
        assert not last_page["data"]["page"]["has_more"]

        published = (await run("resources.list", {})).structured_content["data"]["resources"]
        page = (await run("resources.list", {"limit": 1})).structured_content
        next_page = (await run("resources.list", {"cursor": page["next_cursor"]})).structured_content
        assert page["data"]["resources"] + next_page["data"]["resources"] == published

        upstream.fail["get_property_details"] = ToolFailure("UPSTREAM_PERMISSION_DENIED")
        denied = await run("property.get", PROPERTY)
        assert denied.is_error and json.loads(denied.content[0].text)["error"]["code"] == "UPSTREAM_PERMISSION_DENIED"
        # 取得途上で不確定になったソースを含む回答でも、受付枠・監査は旧経路と同じ扱いにする。
        admin.fail["metrics"] = ToolFailure("DEADLINE_EXCEEDED")
        incomplete = (await run("custom_definitions.get", PROPERTY)).structured_content
        assert incomplete["status"] == "partial"
        rows = [row for (bucket, _), row in docs.docs.items() if bucket == "operations"
                and row.get("operation_key") == "custom_definitions.get"]
        uncertain = next(row for row in rows if row["status"] == "unknown")
        assert uncertain["property_id"] == "111" and len(uncertain["slot_ids"]) == 3
        publish(False)
        semantic_denial = await run("semantic_context.get", {"target": target})
        assert semantic_denial.is_error and json.loads(semantic_denial.content[0].text)["error"]["code"] == "RESOURCE_NOT_ALLOWED"
        baseline = len(upstream.calls), len(credentials.calls)
        for key, (name, args) in CASES.items():
            if "property_id" in args:
                for response in (await old.call_tool(name, args), await run(key, args)):
                    assert response.is_error and json.loads(response.content[0].text)["error"]["code"] == "RESOURCE_NOT_ALLOWED"
        assert (len(upstream.calls), len(credentials.calls)) == baseline
