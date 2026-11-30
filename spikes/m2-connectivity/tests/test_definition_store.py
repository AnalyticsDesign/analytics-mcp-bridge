"""架空定義とtransaction外部境界を使う定義保存・公開CASの検証。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import traceback
from uuid import UUID

import pytest
import rfc8785

from definition_store import DefinitionError, DefinitionStore
from oauth_support import MemoryDocs
from tool_contracts import ROOT, ToolFailure

PROPERTY = "123456789"
STREAM = "ga4-main:ga4_property:123456789"


def encode(document):
    return json.dumps(document, ensure_ascii=False).encode()


@pytest.fixture
def company():
    return json.loads((ROOT / "config/examples/company-definition.json").read_text())


@pytest.fixture
def resource():
    return json.loads((ROOT / "config/examples/ga4-definition.json").read_text())


@pytest.fixture
def state():
    docs = MemoryDocs()
    docs.atomic(lambda tx: tx.put("resources", PROPERTY, {"published": True}))
    return DefinitionStore(now=lambda: 1794873600), docs


def imported(state, document):
    store, docs = state
    parsed = store.parse(encode(document))
    return docs.atomic(lambda tx: store.import_tx(tx, "fixture-admin", parsed))


def published(state, version, revision=0, action="publish"):
    store, docs = state
    return docs.atomic(lambda tx: store.publish_tx(tx, "fixture-admin", version["stream_key"],
                                                 version["version_id"], revision, action))


def test_parser_normalizes_target_and_uses_rfc8785_utf8_hash(state, resource):
    store, _ = state
    parsed = store.parse(encode(resource))
    assert parsed.document == resource
    assert parsed.stream_key == STREAM
    expected = rfc8785.dumps(resource)
    assert parsed.canonical_json.encode() == expected
    assert parsed.content_sha256 == sha256(expected).hexdigest()
    reordered = dict(reversed(list(resource.items())))
    assert store.parse(encode(reordered)).content_sha256 == parsed.content_sha256


def test_company_stream_and_new_import_never_publish_or_overwrite_existing_version(state, company):
    first = imported(state, company)
    store, docs = state
    before = deepcopy(docs.docs[("definition_versions", first["version_id"])])
    second = imported(state, company)
    assert first["stream_key"] == second["stream_key"] == "company"
    assert str(UUID(first["version_id"])) == first["version_id"]
    assert first["version_id"] != second["version_id"]
    assert first["content_sha256"] == second["content_sha256"]
    assert first["errors"] == []
    assert first["created_at"] == "2026-11-17T00:00:00Z"
    assert docs.docs[("definition_versions", first["version_id"])] == before
    pointer = docs.docs[("definition_streams", sha256(b"company").hexdigest())]
    assert pointer["current_version_id"] is None
    assert pointer["publication_revision"] == 0
    assert docs.atomic(lambda tx: store.read_context(tx, PROPERTY)) == {"company": None, "property": None}


@pytest.mark.parametrize("raw", [b'{"secret":"one","secret":"two"}', b'\xef\xbb\xbf{}', b'\xff',
    b'{"x":NaN}', b'{"x":Infinity}', b'[]', b'"fixture-secret"', b'{"x":' + b'[' * 21 + b'0' + b']' * 21 + b'}',
    b'{"$ref":"https://fixture.invalid/secret"}'])
def test_parser_rejects_unsafe_json_without_echoing_input(state, raw):
    with pytest.raises(DefinitionError) as failure:
        state[0].parse(raw)
    assert failure.value.code == "INVALID_DEFINITION"
    assert "secret" not in "".join(traceback.format_exception(failure.value))
    assert failure.value.__context__ is None


def test_parser_enforces_size_before_json_parsing(state):
    with pytest.raises(DefinitionError, match="^DOCUMENT_TOO_LARGE$"):
        state[0].parse(b" " * (256 * 1024 + 1))


@pytest.mark.parametrize("mutation", [
    lambda d: d.update(schema_version="1.1"),
    lambda d: d.update(unexpected="fixture-secret"),
    lambda d: d["target"].update(connector_id="other"),
    lambda d: d["target"].update(external_id="properties/0123"),
    lambda d: d["definitions"].append(deepcopy(d["definitions"][0])),
    lambda d: d["definitions"][0]["effective_period"].update(start="2026-13-01"),
    lambda d: d["definitions"][0]["effective_period"].update(start="2026-12-01", end="2026-01-01"),
    lambda d: d["definitions"][1]["selector"].update(api_names=["x", "x"]),
    lambda d: d["definitions"][1]["selector"].update(registration_name="properties/999/customDimensions/1"),
    lambda d: d["definitions"][1]["selector"].update(registration_name="properties/123456789/customMetrics/1"),
])
def test_schema_and_semantics_are_both_enforced(state, resource, mutation):
    mutation(resource)
    with pytest.raises(DefinitionError, match="^INVALID_DEFINITION$"):
        state[0].parse(encode(resource))


def test_warning_does_not_block_import_of_empty_definitions(state, resource):
    resource["definitions"] = []
    result = imported(state, resource)
    assert result["errors"] == []
    assert result["warnings"][0]["code"] == "EMPTY_DEFINITIONS"
    assert result["warnings"][0]["json_pointer"] == "/definitions"


def test_period_overlap_warns_but_distinct_ids_are_allowed(state, resource):
    overlap = deepcopy(resource["definitions"][0])
    overlap["id"] = "lead-submit-v2"
    resource["definitions"].append(overlap)
    result = imported(state, resource)
    assert "OVERLAPPING_PERIODS" in [warning["code"] for warning in result["warnings"]]


def test_publish_is_cas_and_history_is_immutable(state, resource):
    one = imported(state, resource)
    store, docs = state
    first = published(state, one)
    assert first["publication_revision"] == 1
    assert first["version_id"] == one["version_id"]
    history = deepcopy(docs.docs[("publications", first["publication_id"])])
    resource["change_note"] = "fixture-next"
    two = imported(state, resource)
    with pytest.raises(DefinitionError, match="^REVISION_CONFLICT$"):
        published(state, two, 0)
    second = published(state, two, 1)
    assert second["publication_revision"] == 2
    assert docs.docs[("publications", first["publication_id"])] == history
    context = docs.atomic(lambda tx: store.read_context(tx, PROPERTY))
    assert context["property"]["document"] == resource
    assert context["property"]["version_id"] == two["version_id"]
    assert context["property"]["publication_revision"] == 2
    assert context["company"] is None


def test_concurrent_publish_with_same_revision_has_exactly_one_winner(state, resource):
    version = imported(state, resource)
    def publish():
        try:
            return published(state, version)["publication_revision"]
        except DefinitionError as error:
            return error.code
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: publish(), range(2)))
    assert sorted(results, key=str) == [1, "REVISION_CONFLICT"]


def test_rollback_requires_prior_publication_and_unpublish_clears_only_pointer(state, resource):
    first = imported(state, resource)
    with pytest.raises(DefinitionError, match="^ROLLBACK_NOT_ALLOWED$"):
        published(state, first, 0, "rollback")
    published(state, first)
    resource["change_note"] = "fixture-new-version"
    second = imported(state, resource)
    published(state, second, 1)
    rollback = published(state, first, 2, "rollback")
    assert rollback["publication_revision"] == 3
    store, docs = state
    result = docs.atomic(lambda tx: store.publish_tx(tx, "fixture-admin", STREAM, None, 3, "unpublish"))
    assert result["version_id"] is None and result["publication_revision"] == 4
    assert docs.atomic(lambda tx: store.read_context(tx, PROPERTY))["property"] is None
    assert len([1 for bucket, _ in docs.docs if bucket == "publications"]) == 4
    assert len([1 for bucket, _ in docs.docs if bucket == "definition_versions"]) == 2
    assert published(state, first, 4, "rollback")["publication_revision"] == 5


def test_company_and_property_context_use_published_pointers_only(state, company, resource):
    company_version = imported(state, company)
    property_version = imported(state, resource)
    published(state, company_version)
    published(state, property_version)
    resource["change_note"] = "fixture-private-draft"
    draft = imported(state, resource)
    store, docs = state
    context = docs.atomic(lambda tx: store.read_context(tx, PROPERTY))
    assert context["company"]["document"] == company
    assert context["property"]["version_id"] == property_version["version_id"]
    assert context["property"]["version_id"] != draft["version_id"]
    assert "fixture-private-draft" not in json.dumps(context)


@pytest.mark.parametrize("operation", ["import", "publish", "context"])
def test_unpublished_resource_is_rechecked_inside_transaction(state, resource, operation):
    version = imported(state, resource)
    store, docs = state
    docs.atomic(lambda tx: tx.put("resources", PROPERTY, {"published": False}))
    callbacks = {"import": lambda tx: store.import_tx(tx, "fixture-admin", store.parse(encode(resource))),
                 "publish": lambda tx: store.publish_tx(tx, "fixture-admin", STREAM, version["version_id"], 0, "publish"),
                 "context": lambda tx: store.read_context(tx, PROPERTY)}
    with pytest.raises(ToolFailure, match="^RESOURCE_NOT_ALLOWED$"):
        docs.atomic(callbacks[operation])


def test_version_of_another_property_cannot_be_published_to_requested_stream(state, resource):
    version = imported(state, resource)
    store, docs = state
    docs.atomic(lambda tx: tx.put("resources", "999", {"published": True}))
    with pytest.raises(DefinitionError, match="^INVALID_PUBLICATION$"):
        docs.atomic(lambda tx: store.publish_tx(tx, "fixture-admin", "ga4-main:ga4_property:999",
                                               version["version_id"], 0, "publish"))


@pytest.mark.parametrize("corruption", ["missing", "hash", "json", "schema", "target", "pointer"])
def test_corruption_is_store_unavailable_and_never_not_configured(state, resource, corruption):
    version = imported(state, resource)
    published(state, version)
    store, docs = state
    key = ("definition_versions", version["version_id"])
    if corruption == "missing":
        del docs.docs[key]
    elif corruption == "hash":
        docs.docs[key]["content_sha256"] = "0" * 64
    elif corruption == "json":
        docs.docs[key]["canonical_json"] = "fixture-secret-invalid-json"
    elif corruption in {"schema", "target"}:
        body = deepcopy(resource)
        if corruption == "schema":
            body["schema_version"] = "fixture-secret"
        else:
            body["target"]["external_id"] = "properties/999"
        canonical = rfc8785.dumps(body)
        docs.docs[key]["canonical_json"] = canonical.decode()
        docs.docs[key]["content_sha256"] = sha256(canonical).hexdigest()
    else:
        docs.docs[("definition_streams", sha256(STREAM.encode()).hexdigest())]["publication_revision"] = -1
    with pytest.raises(ToolFailure, match="^STORE_UNAVAILABLE$") as failure:
        docs.atomic(lambda tx: store.read_context(tx, PROPERTY))
    assert "fixture-secret" not in "".join(traceback.format_exception(failure.value))
    assert failure.value.__context__ is None


def test_arbitrary_property_context_is_denied_even_with_company_published(state, company):
    published(state, imported(state, company))
    store, docs = state
    with pytest.raises(ToolFailure, match="^RESOURCE_NOT_ALLOWED$"):
        docs.atomic(lambda tx: store.read_context(tx, "999"))


@pytest.mark.parametrize("change", [
    {"publication_revision": 0}, {"published_at": None}, {"published_at": "fixture-secret-invalid-time"},
    {"published_at": "2026-99-99T00:00:00Z"},
])
def test_pointer_metadata_corruption_is_store_unavailable(state, resource, change):
    version = imported(state, resource)
    published(state, version)
    store, docs = state
    pointer = docs.docs[("definition_streams", sha256(STREAM.encode()).hexdigest())]
    pointer.update(change)
    with pytest.raises(ToolFailure, match="^STORE_UNAVAILABLE$"):
        docs.atomic(lambda tx: store.read_context(tx, PROPERTY))


def test_corrupt_existing_publication_marker_cannot_be_silently_preserved(state, resource):
    version = imported(state, resource)
    published(state, version)
    store, docs = state
    marker_key = sha256((STREAM + "\0" + version["version_id"]).encode()).hexdigest()
    docs.docs[("published_versions", marker_key)]["stream_key"] = "company"
    with pytest.raises(ToolFailure, match="^STORE_UNAVAILABLE$"):
        published(state, version, 1)


def test_store_exception_is_fixed_and_has_no_original_exception_context(state):
    class BrokenTx:
        def get(self, *args):
            raise RuntimeError("fixture-secret-store-details")
    with pytest.raises(ToolFailure, match="^STORE_UNAVAILABLE$") as failure:
        state[0].read_context(BrokenTx(), PROPERTY)
    assert failure.value.__context__ is None
    assert "fixture-secret" not in "".join(traceback.format_exception(failure.value))


def test_parsed_document_mutation_cannot_change_imported_immutable_content(state, company):
    store, docs = state
    parsed = store.parse(encode(company))
    parsed.document["company"]["name"] = "fixture-modified-after-parse"
    before = deepcopy(docs.docs)
    with pytest.raises(DefinitionError, match="^INVALID_DEFINITION$"):
        docs.atomic(lambda tx: store.import_tx(tx, "fixture-admin", parsed))
    assert docs.docs == before


def test_canonical_json_has_exact_jcs_bytes_and_known_hash(state):
    source = b'{"schema_version":"1.0", "document_kind":"company", "company":{"name":"x","business_context":"test"}}'
    parsed = state[0].parse(source)
    canonical = '{"company":{"business_context":"test","name":"x"},"document_kind":"company","schema_version":"1.0"}'
    assert parsed.canonical_json == canonical
    assert parsed.content_sha256 == sha256(canonical.encode()).hexdigest()


def test_schema_ref_resolution_cannot_fetch_network(tmp_path, monkeypatch, company):
    import socket
    schema_dir = tmp_path / "schemas"
    schema_dir.mkdir()
    (schema_dir / "definition.schema.json").write_text(json.dumps({
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$ref": "https://fixture.invalid/untrusted-schema"}))
    def forbidden(*args, **kwargs):
        pytest.fail("Schema resolution attempted network access")
    monkeypatch.setattr(socket, "create_connection", forbidden)
    store = DefinitionStore(root=tmp_path)
    with pytest.raises(DefinitionError, match="^INVALID_DEFINITION$"):
        store.parse(encode(company))


def test_preview_checks_aged_sources_reporting_names_and_scope():
    from datetime import datetime

    definitions = DefinitionStore(now=lambda: datetime.fromisoformat("2026-11-19T12:00:00Z").timestamp())
    document = {
        "sources": [{"type": "ga4_data_api", "retrieved_at": "2026-01-01T00:00:00Z"}],
        "definitions": [{"kind": "dimension", "selector": {
            "api_names": ["present", "missing"], "registration_name": "properties/123/customDimensions/4",
            "scope": "EVENT",
        }}],
    }
    metadata = {
        "reporting_dimensions": [], "reporting_metrics": [],
        "full_reporting_names": {"dimensions": {"present"}, "metrics": set()},
        "registered_dimensions": [{"name": "properties/123/customDimensions/4", "scope": "USER"}],
        "registered_metrics": [],
        "sources": [{"source": source, "complete": True}
                    for source in ("ga4_admin_dimensions", "ga4_admin_metrics", "ga4_data_metadata")],
    }
    warnings = definitions.preview_warnings(document, metadata)
    assert {(row["code"], row["json_pointer"]) for row in warnings} == {
        ("STALE_SOURCE", "/sources/0/retrieved_at"),
        ("API_NAME_MISSING", "/definitions/0/selector/api_names/1"),
        ("REGISTRATION_DIFFERENCE", "/definitions/0/selector/scope"),
    }
