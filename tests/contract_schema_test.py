"""設計契約のSchema検証。製品のparser/認可/CASを実装・検証するテストではない。"""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource
from referencing.exceptions import NoSuchResource

ROOT = Path(__file__).resolve().parents[1]

def read(path):
    return json.loads((ROOT / path).read_text())

def no_network(uri):
    raise NoSuchResource(ref=uri)

DEFINITION = read("schemas/definition.schema.json")
RESULTS = read("schemas/mcp-results.schema.json")
REGISTRY = Registry(retrieve=no_network).with_resources([
    (schema["$id"], Resource.from_contents(schema))
    for schema in (DEFINITION, RESULTS)
])
TOOLS = {tool["name"]: tool for tool in read("schemas/mcp-tools.json")["tools"]}
EXAMPLES = read("config/examples/mcp-exchanges.json")

def validator(schema):
    return Draft202012Validator(schema, registry=REGISTRY, format_checker=FormatChecker())

class ContractSchemaTest(unittest.TestCase):
    def test_schemas_are_valid_draft_2020_12(self):
        for schema in (DEFINITION, RESULTS):
            Draft202012Validator.check_schema(schema)
        for tool in TOOLS.values():
            Draft202012Validator.check_schema(tool["inputSchema"])
            Draft202012Validator.check_schema(tool["outputSchema"])

    def test_fictional_company_and_property_definitions_validate(self):
        for path in ("config/examples/company-definition.json", "config/examples/ga4-definition.json"):
            with self.subTest(path=path):
                validator(DEFINITION).validate(read(path))

    def test_missing_definitions_is_a_successful_context_result(self):
        result = EXAMPLES["bridge_get_context"]["output"]
        self.assertEqual(result["status"], "not_configured")
        self.assertIsNone(result["data"]["company"])
        self.assertIsNone(result["data"]["property"])
        validator(TOOLS["bridge_get_context"]["outputSchema"]).validate(result)

    def test_published_context_carries_separate_company_and_property_versions(self):
        result = read("config/examples/context-published.json")
        validator(TOOLS["bridge_get_context"]["outputSchema"]).validate(result)
        self.assertNotEqual(result["data"]["company"]["version_id"], result["data"]["property"]["version_id"])

    def test_context_cannot_swap_company_and_resource_documents(self):
        result = read("config/examples/context-published.json")
        company = result["data"]["company"]["document"]
        result["data"]["company"]["document"] = result["data"]["property"]["document"]
        result["data"]["property"]["document"] = company
        self.assertFalse(validator(TOOLS["bridge_get_context"]["outputSchema"]).is_valid(result))

    def test_every_tool_has_a_valid_request_and_response_example(self):
        self.assertEqual(set(TOOLS), set(EXAMPLES))
        for name, example in EXAMPLES.items():
            for direction in ("input", "output"):
                with self.subTest(tool=name, direction=direction):
                    validator(TOOLS[name][direction + "Schema"]).validate(example[direction])

    def test_allowlist_contains_only_the_eight_read_tools(self):
        self.assertEqual(set(TOOLS), {"bridge_list_resources", "ga4_get_property", "ga4_run_report",
            "ga4_run_realtime_report", "ga4_list_key_events", "ga4_get_custom_definitions",
            "ga4_list_observed_events", "bridge_get_context"})
        for tool in TOOLS.values():
            self.assertTrue(tool["annotations"]["readOnlyHint"])
            self.assertFalse(tool["annotations"]["destructiveHint"])

    def test_definition_rejects_unknown_version_keys_and_wrong_resource_or_selector(self):
        original = read("config/examples/ga4-definition.json")
        cases = []
        for field, value in (("schema_version", "2.0"), ("secret", "forbidden")):
            candidate = deepcopy(original); candidate[field] = value; cases.append(candidate)
        for field, value in (("connector_id", "bigquery"), ("kind", "dataset"), ("external_id", "properties/0123")):
            candidate = deepcopy(original); candidate["target"][field] = value; cases.append(candidate)
        candidate = deepcopy(original); candidate["definitions"][0]["selector"] = {"api_names": ["eventCount"]}; cases.append(candidate)
        candidate = deepcopy(original); del candidate["definitions"][0]["meaning"]; cases.append(candidate)
        candidate = deepcopy(original); candidate["definitions"][1]["selector"]["registration_name"] = "properties/123/customMetrics/1"; cases.append(candidate)
        candidate = deepcopy(original); candidate["definitions"][2]["selector"]["api_names"] = []; cases.append(candidate)
        for index, candidate in enumerate(cases):
            with self.subTest(case=index): self.assertFalse(validator(DEFINITION).is_valid(candidate))

    def test_formats_are_checked_for_effective_dates_and_source_timestamps(self):
        for path, value in (("date", "2026-02-30"), ("timestamp", "not-a-time")):
            candidate = read("config/examples/ga4-definition.json")
            if path == "date": candidate["definitions"][0]["effective_period"]["start"] = value
            else: candidate["definitions"][0]["sources"][0]["retrieved_at"] = value
            with self.subTest(path=path): self.assertFalse(validator(DEFINITION).is_valid(candidate))

    def test_all_property_tools_reject_noncanonical_ids_and_extra_credentials(self):
        for name, example in EXAMPLES.items():
            if "property_id" not in example["input"]: continue
            for bad_id in (123, "properties/123", "0123", "-1", "1e3", " 123", "１２３"):
                candidate = deepcopy(example["input"]); candidate["property_id"] = bad_id
                with self.subTest(tool=name, value=bad_id): self.assertFalse(validator(TOOLS[name]["inputSchema"]).is_valid(candidate))
            candidate = deepcopy(example["input"]); candidate["access_token"] = "not-accepted"
            self.assertFalse(validator(TOOLS[name]["inputSchema"]).is_valid(candidate))

    def test_observed_pagination_requires_a_fixed_explicit_period(self):
        schema = TOOLS["ga4_list_observed_events"]["inputSchema"]
        for candidate in ({"property_id": "123", "start_date": "2026-01-01"},
                          {"property_id": "123", "offset": 1000},
                          {"property_id": "123", "page_size": 1001},
                          {"property_id": "123", "offset": 100000}):
            self.assertFalse(validator(schema).is_valid(candidate))
        validator(schema).validate({"property_id": "123", "offset": 1000,
            "start_date": "2026-01-01", "end_date": "2026-01-31"})
        validator(schema).validate({"property_id": "123"})

    def test_last_observed_offsets_remain_requestable(self):
        schema = TOOLS["ga4_list_observed_events"]["inputSchema"]
        for offset in (99000, 99001, 99999):
            with self.subTest(offset=offset):
                validator(schema).validate({"property_id": "123", "offset": offset,
                    "page_size": 1, "start_date": "2026-01-01", "end_date": "2026-01-31"})

    def test_custom_definition_rows_need_concrete_registration_and_api_names(self):
        original = EXAMPLES["ga4_get_custom_definitions"]["output"]
        schema = TOOLS["ga4_get_custom_definitions"]["outputSchema"]
        self.assertEqual(len(original["data"]["registered_metrics"]), 1)
        self.assertEqual(len(original["data"]["reporting_metrics"]), 2)
        for field in ("registered_dimensions", "registered_metrics", "reporting_dimensions", "reporting_metrics"):
            candidate = deepcopy(original); candidate["data"][field] = [{}]
            with self.subTest(field=field): self.assertFalse(validator(schema).is_valid(candidate))

    def test_semantic_and_upstream_argument_errors_are_nonretryable(self):
        for code in ("INVALID_ARGUMENT", "UPSTREAM_INVALID_ARGUMENT"):
            result = {"contract_version": "1.0", "request_id": "00000000-0000-4000-8000-000000000001",
                "status": "error", "error": {"code": code, "message": "Check arguments.", "retryable": False,
                    "details": [{"json_pointer": "/start_date", "message": "Check the date range."}]}, "warnings": []}
            validator(TOOLS["ga4_list_observed_events"]["outputSchema"]).validate(result)

    def test_report_required_fields_and_page_limits(self):
        original = EXAMPLES["ga4_run_report"]["input"]
        schema = TOOLS["ga4_run_report"]["inputSchema"]
        for field, value in (("metrics", []), ("limit", 10001), ("offset", -1), ("date_ranges", [])):
            candidate = deepcopy(original); candidate[field] = value
            with self.subTest(field=field): self.assertFalse(validator(schema).is_valid(candidate))
        candidate = deepcopy(original); del candidate["date_ranges"]
        self.assertFalse(validator(schema).is_valid(candidate))
        candidate = deepcopy(original); candidate["dimensions"] = []
        validator(schema).validate(candidate)

    def test_error_envelopes_are_valid_for_all_tools_but_never_contain_data(self):
        result = {"contract_version": "1.0", "request_id": "00000000-0000-4000-8000-000000000001",
            "status": "error", "error": {"code": "RESOURCE_NOT_ALLOWED", "message": "Access denied.", "retryable": False}, "warnings": []}
        for name, tool in TOOLS.items():
            with self.subTest(tool=name):
                validator(tool["outputSchema"]).validate(result)
                invalid = deepcopy(result); invalid["data"] = {}
                self.assertFalse(validator(tool["outputSchema"]).is_valid(invalid))

    def test_observed_counts_preserve_decimal_precision_and_quality_is_explicit(self):
        original = EXAMPLES["ga4_list_observed_events"]["output"]
        schema = TOOLS["ga4_list_observed_events"]["outputSchema"]
        candidate = deepcopy(original); candidate["data"]["events"][0]["event_count"] = "9007199254740993"
        validator(schema).validate(candidate)
        candidate["data"]["events"][0]["event_count"] = 12
        self.assertFalse(validator(schema).is_valid(candidate))
        candidate = deepcopy(original); del candidate["data"]["completeness"]
        self.assertFalse(validator(schema).is_valid(candidate))

if __name__ == "__main__":
    unittest.main()
