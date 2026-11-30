"""検証済み不変定義版・公開pointer CAS。認可/監査は呼出し側txが包む。"""
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cached_property, wraps
from hashlib import sha256
import json
from pathlib import Path
import re
import time
from uuid import UUID, uuid4

from google.api_core.exceptions import Aborted
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry
from referencing.exceptions import NoSuchResource
import rfc8785

from semantic_definitions import (descriptor, require_connection, require_document, require_target,
                                  semantic_schema, semantic_stream, semantic_target_schema)
from tool_contracts import ROOT, ToolFailure

_MAX_BYTES = 256 * 1024
_PROPERTY = re.compile(r"[1-9][0-9]{0,29}\Z")
_STREAM = re.compile(r"ga4-main:ga4_property:([1-9][0-9]{0,29})\Z")


class DefinitionError(Exception):
    def __init__(self, code, *, details=()):
        self.code, self.details = code, tuple(details)
        super().__init__(code)


@dataclass(frozen=True)
class ParsedDefinition:
    document: dict
    stream_key: str
    canonical_json: str
    content_sha256: str


def _hash(value):
    return sha256(value.encode("utf-8")).hexdigest()


def _no_external(uri):
    raise NoSuchResource(ref="external-schema-disabled")


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate-json-key")
        result[key] = value
    return result


def _nonfinite(value):
    raise ValueError("nonfinite-json-number")


def _guard_store(method):
    @wraps(method)
    def guarded(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except (DefinitionError, ToolFailure, Aborted):
            raise
        except Exception:
            pass
        raise ToolFailure("STORE_UNAVAILABLE")
    return guarded


def _valid_timestamp(value):
    return isinstance(value, str) and value.endswith("Z") and FormatChecker().conforms(value, "date-time")


def _uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def _definition_diff(before, after):
    result = {"added": [], "removed": [], "changed": []}

    def compare(old, new, path):
        for key in sorted(old.keys() | new.keys()):
            pointer = path + "/" + key.replace("~", "~0").replace("/", "~1")
            if key not in old:
                result["added"].append({"pointer": pointer, "after": new[key]})
            elif key not in new:
                result["removed"].append({"pointer": pointer, "before": old[key]})
            elif isinstance(old[key], dict) and isinstance(new[key], dict):
                compare(old[key], new[key], pointer)
            elif old[key] != new[key] or type(old[key]) is not type(new[key]):
                result["changed"].append({"pointer": pointer, "before": old[key], "after": new[key]})

    compare(before, after, "")
    return result


class DefinitionStore:
    def __init__(self, root=ROOT, now=time.time):
        schema = json.loads((Path(root) / "schemas/definition.schema.json").read_text())
        Draft202012Validator.check_schema(schema)
        self.validator = Draft202012Validator(schema, format_checker=FormatChecker(),
                                               registry=Registry(retrieve=_no_external))
        self.root = root
        self.now = now

    @cached_property
    def semantic_validator(self):
        schema = semantic_schema(self.root)
        Draft202012Validator.check_schema(schema)
        return Draft202012Validator(schema, format_checker=FormatChecker(), registry=Registry(retrieve=_no_external))

    @cached_property
    def target_validator(self):
        return Draft202012Validator(semantic_target_schema())

    def validator_for(self, body):
        if isinstance(body, dict) and body.get("schema_version") == "2.0":
            return self.semantic_validator
        return self.validator

    def parse(self, raw_bytes) -> ParsedDefinition:
        if not isinstance(raw_bytes, bytes):
            raise DefinitionError("INVALID_DEFINITION")
        if len(raw_bytes) > _MAX_BYTES:
            raise DefinitionError("DOCUMENT_TOO_LARGE")
        try:
            text = raw_bytes.decode("utf-8")
            if text.startswith("\ufeff"):
                raise ValueError("bom")
            document = json.loads(text, object_pairs_hook=_pairs, parse_constant=_nonfinite)
            if not isinstance(document, dict):
                raise ValueError("not-object")
            pending = [(document, 1)]
            while pending:
                value, depth = pending.pop()
                if depth > 20:
                    raise ValueError("depth")
                children = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
                pending.extend((child, depth + 1) for child in children if isinstance(child, (dict, list)))
            if not self.validator_for(document).is_valid(document):
                raise ValueError("schema")
            self._semantics(document)
            if document["schema_version"] == "2.0":
                stream = semantic_stream(**descriptor(document))
            else:
                stream = ("company" if document["document_kind"] == "company" else
                      "ga4-main:ga4_property:" + document["target"]["external_id"].split("/")[1])
            canonical = rfc8785.dumps(document).decode("utf-8")
            return ParsedDefinition(document, stream, canonical, _hash(canonical))
        except DefinitionError:
            raise
        except Exception:
            pass
        # JSON/schema例外本文や入力のreprを例外chainにも保持しない。
        raise DefinitionError("INVALID_DEFINITION")

    @staticmethod
    def _semantics(document):
        semantic = document["schema_version"] == "2.0"
        field = "metrics" if semantic else "definitions"
        entries = document.get(field, [])
        seen = set()
        def invalid(code, pointer, message):
            raise DefinitionError("INVALID_DEFINITION", details=(
                {"code": code, "json_pointer": pointer, "message": message},
            ))

        for index, entry in enumerate(entries):
            path = f"/{field}/{index}"
            if entry["id"] in seen:
                invalid("DUPLICATE_ID", path + "/id", "定義のIDが文書内で重複しています。")
            seen.add(entry["id"])
            period = entry.get("effective_period", {})
            if period.get("end") is not None and period["start"] > period["end"]:
                invalid("INVALID_PERIOD", path + "/effective_period/end", "終了日は開始日以降を指定してください。")
            if semantic:
                continue
            registration = entry["selector"].get("registration_name")
            if registration and not registration.startswith(document["target"]["external_id"] + "/"):
                invalid("REGISTRATION_TARGET_MISMATCH", path + "/selector/registration_name",
                        "登録名のプロパティが定義書の対象と一致しません。")
            for position, source in enumerate(entry.get("sources", [])):
                if (source["type"] == "ga4_data_api" and re.fullmatch(
                        r"properties/[1-9][0-9]*/custom(?:Dimensions|Metrics)/[1-9][0-9]*", source["reference"])):
                    invalid("SOURCE_TYPE_MISMATCH", f"{path}/sources/{position}/reference",
                            "Data APIの取得元にAdmin APIの登録名が指定されています。")

    def _timestamp(self):
        return datetime.fromtimestamp(self.now(), timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    @staticmethod
    def _require_resource(tx, property_id):
        if not isinstance(property_id, str) or not _PROPERTY.fullmatch(property_id):
            raise ToolFailure("RESOURCE_NOT_ALLOWED")
        resource = tx.get("resources", property_id)
        if not isinstance(resource, dict) or resource.get("published") is not True:
            raise ToolFailure("RESOURCE_NOT_ALLOWED")

    def _require_stream(self, tx, stream_key):
        if stream_key == "company":
            return
        if isinstance(stream_key, str) and re.fullmatch(r"semantic:[a-f0-9]{64}", stream_key):
            info = tx.get("semantic_streams", stream_key.removeprefix("semantic:"))
            if info is None:
                raise DefinitionError("INVALID_PUBLICATION")
            if semantic_stream(**info) != stream_key:
                raise ToolFailure("STORE_UNAVAILABLE")
            config = require_connection(tx, info["connection_id"])
            if info["target"]:
                require_target(tx, info["connection_id"], config, info["target"])
            return
        match = _STREAM.fullmatch(stream_key) if isinstance(stream_key, str) else None
        if not match:
            raise DefinitionError("INVALID_PUBLICATION")
        self._require_resource(tx, match[1])

    @staticmethod
    def _pointer(tx, stream_key):
        pointer = tx.get("definition_streams", _hash(stream_key))
        if pointer is None:
            return {"current_version_id": None, "publication_revision": 0, "published_at": None}
        if (not isinstance(pointer, dict) or type(pointer.get("publication_revision")) is not int
                or pointer["publication_revision"] < 0 or "current_version_id" not in pointer
                or (pointer["current_version_id"] is not None and not _uuid(pointer["current_version_id"]))
                or "published_at" not in pointer):
            raise ToolFailure("STORE_UNAVAILABLE")
        revision, current, timestamp = pointer["publication_revision"], pointer["current_version_id"], pointer["published_at"]
        if ((revision == 0 and (current is not None or timestamp is not None))
                or (revision > 0 and not _valid_timestamp(timestamp))):
            raise ToolFailure("STORE_UNAVAILABLE")
        return pointer

    def _version(self, tx, version_id, stream_key):
        row = tx.get("definition_versions", version_id)
        parsed = None
        try:
            if isinstance(row, dict) and isinstance(row.get("canonical_json"), str):
                parsed = self.parse(row["canonical_json"].encode("utf-8"))
        except DefinitionError:
            pass
        if (parsed is None or parsed.canonical_json != row["canonical_json"]
                or row.get("stream_key") != stream_key or parsed.stream_key != stream_key
                or row.get("content_sha256") != parsed.content_sha256):
            raise ToolFailure("STORE_UNAVAILABLE")
        return parsed

    @_guard_store
    def import_tx(self, tx, actor_id, parsed) -> dict:
        # frozen dataclass内のdictの後変更や内部APIでの偽造も保存前に排除する。
        checked = self.parse(parsed.canonical_json.encode("utf-8"))
        if checked != parsed:
            raise DefinitionError("INVALID_DEFINITION")
        info = None
        if checked.document["schema_version"] == "2.0":
            require_document(tx, checked.document)
            info = descriptor(checked.document)
            existing_info = tx.get("semantic_streams", checked.stream_key.removeprefix("semantic:"))
            if existing_info is not None and existing_info != info:
                raise ToolFailure("STORE_UNAVAILABLE")
        else:
            self._require_stream(tx, checked.stream_key)
        pointer_key = _hash(checked.stream_key)
        existing = tx.get("definition_streams", pointer_key)
        self._pointer(tx, checked.stream_key)
        version_id, created_at = str(uuid4()), self._timestamp()
        if tx.get("definition_versions", version_id) is not None:
            raise ToolFailure("STORE_UNAVAILABLE")
        tx.put("definition_versions", version_id, {"canonical_json": checked.canonical_json,
            "stream_key": checked.stream_key, "content_sha256": checked.content_sha256,
            "created_at": created_at, "created_by": actor_id})
        if info is not None and existing_info is None:
            tx.put("semantic_streams", checked.stream_key.removeprefix("semantic:"), info)
        if existing is None:
            tx.put("definition_streams", pointer_key, {"current_version_id": None,
                   "publication_revision": 0, "published_at": None})
        return {"version_id": version_id, "stream_key": checked.stream_key,
                "content_sha256": checked.content_sha256, "created_at": created_at,
                "errors": [], "warnings": self._warnings(checked.document)}

    @_guard_store
    def publish_tx(self, tx, actor_id, stream_key, version_id, expected_revision, action) -> dict:
        if (action not in ("publish", "rollback", "unpublish") or type(expected_revision) is not int
                or expected_revision < 0 or ((action == "unpublish") != (version_id is None))
                or (version_id is not None and not _uuid(version_id))):
            raise DefinitionError("INVALID_PUBLICATION")
        self._require_stream(tx, stream_key)
        pointer = self._pointer(tx, stream_key)
        if pointer["publication_revision"] != expected_revision:
            raise DefinitionError("REVISION_CONFLICT")
        marker_key = _hash(stream_key + "\0" + version_id) if version_id is not None else None
        marker = None
        if version_id is not None:
            row = tx.get("definition_versions", version_id)
            if not isinstance(row, dict) or row.get("stream_key") != stream_key:
                raise DefinitionError("INVALID_PUBLICATION")
            document = self._version(tx, version_id, stream_key).document
            if document["schema_version"] == "2.0":
                require_document(tx, document)
            marker = tx.get("published_versions", marker_key)
            if marker is not None and (not isinstance(marker, dict) or marker.get("stream_key") != stream_key
                    or marker.get("version_id") != version_id or not _uuid(marker.get("publication_id"))
                    or not _valid_timestamp(marker.get("published_at"))):
                raise ToolFailure("STORE_UNAVAILABLE")
            if action == "rollback" and marker is None:
                raise DefinitionError("ROLLBACK_NOT_ALLOWED")
        return self._record_publication(tx, actor_id, stream_key, version_id, expected_revision, action,
                                        marker_key if marker is None else None, self._timestamp())

    @staticmethod
    def _record_publication(tx, actor_id, stream_key, version_id, expected_revision, action, marker_key, timestamp):
        publication_id = str(uuid4())
        if tx.get("publications", publication_id) is not None:
            raise ToolFailure("STORE_UNAVAILABLE")
        revision = expected_revision + 1
        publication = {"stream_key": stream_key, "version_id": version_id, "publication_revision": revision,
                       "published_at": timestamp, "action": action, "created_by": actor_id}
        tx.put("publications", publication_id, publication)
        tx.put("definition_streams", _hash(stream_key), {"current_version_id": version_id,
               "publication_revision": revision, "published_at": timestamp})
        if marker_key is not None:
            tx.put("published_versions", marker_key, {"stream_key": stream_key, "version_id": version_id,
                   "publication_id": publication_id, "published_at": timestamp})
        return {"publication_id": publication_id, "version_id": version_id,
                "publication_revision": revision, "published_at": timestamp}

    @_guard_store
    def preview_tx(self, tx, version_id, stream_key, expected_revision):
        self._require_stream(tx, stream_key)
        pointer = self._pointer(tx, stream_key)
        if pointer["publication_revision"] != expected_revision:
            raise DefinitionError("REVISION_CONFLICT")
        proposed = self._version(tx, version_id, stream_key).document
        current_id = pointer["current_version_id"]
        current = self._version(tx, current_id, stream_key).document if current_id is not None else {}
        return {"base_revision": expected_revision, "target": proposed.get("target"),
                "entry_count": len(proposed.get("metrics", proposed.get("definitions", []))), **_definition_diff(current, proposed),
                "warnings": self._warnings(proposed)}, proposed

    def preview_warnings(self, document, metadata):
        if document.get("schema_version") == "2.0":
            return []
        warnings = []

        def add(code, pointer, message):
            warnings.append({"code": code, "json_pointer": pointer, "message": message})

        def check_sources(sources, pointer):
            cutoff = datetime.fromtimestamp(self.now() - 90 * 86400, timezone.utc)
            for position, source in enumerate(sources):
                timestamp = source.get("retrieved_at")
                if (source["type"] in {"ga4_admin_api", "ga4_data_api"} and timestamp
                        and datetime.fromisoformat(timestamp) < cutoff):
                    add("STALE_SOURCE", f"{pointer}/{position}/retrieved_at", "GA4の取得元情報が90日以上前のものです。")

        check_sources(document.get("sources", []), "/sources")
        checkable = [entry for entry in document.get("definitions", []) if entry["kind"] != "event"]
        if checkable and metadata is None:
            add("METADATA_UNAVAILABLE", "/definitions", "現在のGA4カスタム項目とは照合できませんでした。")
        complete = {row["source"] for row in (metadata or {}).get("sources", []) if row["complete"]}
        if metadata is not None and len(complete) != 3:
            add("METADATA_INCOMPLETE", "/definitions", "一部のGA4カスタム項目は照合できませんでした。")

        full_names = (metadata or {}).get("full_reporting_names")
        if metadata is not None and full_names is None:
            add("STANDARD_METADATA_UNAVAILABLE", "/definitions", "標準のAPI項目を照合できませんでした。")
        known_names = {}
        registrations = {}
        if metadata is not None:
            for kind in ("dimensions", "metrics"):
                known_names[kind] = {name for row in metadata["reporting_" + kind]
                                     for name in [row["api_name"], *row["deprecated_api_names"]]}
                registrations[kind] = {row["name"]: row for row in metadata["registered_" + kind]}

        for index, entry in enumerate(document.get("definitions", [])):
            path = f"/definitions/{index}"
            check_sources(entry.get("sources", []), path + "/sources")
            if metadata is None or entry["kind"] == "event":
                continue
            selector = entry["selector"]
            kind = entry["kind"] + "s"
            for position, name in enumerate(selector["api_names"]):
                pointer = f"{path}/selector/api_names/{position}"
                if full_names is not None:
                    if name not in full_names[kind]:
                        add("API_NAME_MISSING", pointer, "現在のGA4メタデータにAPI名が見つかりません。")
                elif "ga4_data_metadata" in complete and name not in known_names[kind] and name.startswith(
                        ("customEvent:", "customUser:", "customItem:", "averageCustomEvent:", "countCustomEvent:")):
                    add("CUSTOM_API_NAME_MISSING", pointer, "現在のカスタム項目一覧にAPI名が見つかりません。")
            name = selector.get("registration_name")
            if name:
                row = registrations[kind].get(name)
                if row is None and "ga4_admin_" + kind in complete:
                    add("REGISTRATION_MISSING", path + "/selector/registration_name",
                        "現在のGA4設定にこの登録リソースが見つかりません。")
                if row:
                    for field in ("parameter_name", "scope"):
                        if field in selector and selector[field] != row[field]:
                            add("REGISTRATION_DIFFERENCE", path + "/selector/" + field,
                                "現在のGA4登録値と異なります。")
        return warnings

    @staticmethod
    def was_published(tx, stream_key, version_id):
        return tx.get("published_versions", _hash(stream_key + "\0" + version_id)) is not None

    @_guard_store
    def read_context(self, tx, property_id) -> dict:
        self._require_resource(tx, property_id)
        streams = {"company": "company", "property": "ga4-main:ga4_property:" + property_id}
        # 呼出し側が渡した同じsnapshot transaction内で2pointer・2本文を読む。
        pointers = {key: self._pointer(tx, stream) for key, stream in streams.items()}
        result = {}
        for key, stream in streams.items():
            pointer = pointers[key]
            version_id = pointer["current_version_id"]
            result[key] = None if version_id is None else {"version_id": version_id,
                "publication_revision": pointer["publication_revision"], "published_at": pointer["published_at"],
                "document": self._version(tx, version_id, stream).document}
        return result

    @_guard_store
    def read_semantic(self, tx, cid, target=None):
        config = require_connection(tx, cid)
        streams = {"company": "company", "connection": semantic_stream("connection", cid)}
        if target is not None:
            if not self.target_validator.is_valid(target):
                raise ToolFailure("INVALID_ARGUMENT")
            require_target(tx, cid, config, target)
            streams["resource"] = ("ga4-main:ga4_property:" + target["external_id"].split("/")[1]
                                   if target["kind"] == "ga4_property" else semantic_stream("resource", cid, target))
        warnings, data = [], {}
        for slot, stream in streams.items():
            pointer = self._pointer(tx, stream)
            vid = pointer["current_version_id"]
            data[slot] = None
            if vid is None:
                warnings.append(slot.upper() + "_NOT_CONFIGURED")
                continue
            document = self._version(tx, vid, stream).document
            if slot == "resource" and document["schema_version"] == "2.0":
                if target["kind"] == "bigquery_query" and document["target"]["version"] != target["version"]:
                    warnings.append("QUERY_VERSION_MISMATCH")
                    continue
                require_document(tx, document)
            data[slot] = {"version_id": vid, "publication_revision": pointer["publication_revision"],
                          "published_at": pointer["published_at"], "document": document}
            if any(w["code"] == "OVERLAPPING_PERIODS" for w in self._warnings(document)):
                warnings.append("OVERLAPPING_PERIODS")
        data["context_status"] = "ok" if any(data.values()) else "not_configured"
        return {"status": "complete", "warnings": warnings, "data": data}

    @staticmethod
    def _warnings(document):
        if document.get("scope") == "resource":
            groups, warnings = {}, []
            for i, metric in enumerate(document["metrics"]):
                key = ((metric["field"],) if "field" in metric else (metric["numerator"], metric["denominator"]))
                period = metric["effective_period"]
                start, end = period["start"], period["end"] or "9999-12-31"
                ranges = groups.setdefault(key, [])
                if any(start <= e and s <= end for s, e in ranges) and len(warnings) < 20:
                    warnings.append({"code": "OVERLAPPING_PERIODS", "json_pointer": f"/metrics/{i}",
                                     "message": "同じ列の指標に重複する適用期間があります。"})
                ranges.append((start, end))
            return warnings
        if document.get("document_kind") != "resource":
            return []
        entries = document["definitions"]
        if not entries:
            return [{"code": "EMPTY_DEFINITIONS", "json_pointer": "/definitions",
                     "message": "No definitions were provided."}]
        warnings, groups = [], {}
        for index, entry in enumerate(entries):
            selector = entry["selector"]
            names = [selector["event_name"]] if entry["kind"] == "event" else selector["api_names"]
            period = entry.get("effective_period", {})
            start, end = period.get("start", "0001-01-01"), period.get("end") or "9999-12-31"
            overlap = False
            for name in names:
                key = (entry["kind"], name)
                if any(start <= previous_end and previous_start <= end for previous_start, previous_end in groups.get(key, [])):
                    overlap = True
                groups.setdefault(key, []).append((start, end))
            if overlap and len(warnings) < 20:
                warnings.append({"code": "OVERLAPPING_PERIODS", "json_pointer": f"/definitions/{index}",
                                 "message": "Definitions for the same selector have overlapping effective periods."})
        return warnings

@_guard_store
def clear_semantic_resource_tx(tx, actor_id, connection_id, kind, external_id):
    """Clear the resource pointer in the same transaction as explicit ledger unpublication."""
    stream = semantic_stream("resource", connection_id, {"kind": kind, "external_id": external_id})
    pointer = DefinitionStore._pointer(tx, stream)
    if pointer["current_version_id"] is None:
        return
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return DefinitionStore._record_publication(tx, actor_id, stream, None, pointer["publication_revision"],
                                               "unpublish", None, timestamp)
