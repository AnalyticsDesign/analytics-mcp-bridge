"""Company membership classifies existing resources; publication remains authoritative."""
import re

from tool_contracts import ToolFailure


# A permits user-defined connection IDs starting with a letter.
RELEASE_PROBE_ID = "00000000-0000-4000-8000-000000000003"


def _rows(tx, bucket, where=None):
    after = None
    while True:
        rows = tx.scan(bucket, limit=100, after=after, where=where)
        yield from rows
        if len(rows) < 100:
            return
        after = rows[-1][0]


def _resource_key(resource):
    return tuple(resource[key] for key in ("connection_id", "kind", "external_id"))


class CompanyResources:
    @staticmethod
    def connections(tx):
        rows = {key: row for key, row in _rows(tx, "connections")}
        rows.setdefault("ga4-main", {"kind": "ga4", "enabled": True})
        probe = tx.get("release_probes", RELEASE_PROBE_ID)
        if probe:
            rows[RELEASE_PROBE_ID] = probe
        return [{"connection_id": key, "kind": row["kind"]} for key, row in sorted(rows.items())
                if row.get("enabled") is True]

    @staticmethod
    def published(tx):
        resources = []
        ga4 = tx.get("connections", "ga4-main")
        if ga4 is None or ga4.get("enabled") is True:
            for pid, _ in _rows(tx, "resources", ("published", "==", True)):
                resources.append({"connection_id": "ga4-main", "kind": "ga4_property",
                                  "external_id": "properties/" + pid})
        for connection, row in _rows(tx, "connections", ("kind", "==", "bigquery")):
            if row.get("enabled") is True and row.get("acl_state") == "verified":
                resources.extend({"connection_id": connection, "kind": "bigquery_view", "external_id": view}
                                 for view in row["published_views"])
        return resources

    @staticmethod
    def save(tx, company, name, expected):
        if (not isinstance(company, str) or not re.fullmatch("[a-z][a-z0-9_-]{0,62}", company)
                or not isinstance(name, str) or not 1 <= len(name.strip()) <= 100):
            raise ToolFailure("INVALID_ARGUMENT")
        row = tx.get("companies", company) or {"revision": 0, "resources": []}
        if expected != row["revision"]:
            raise ToolFailure("REVISION_CONFLICT")
        row.update(name=name.strip(), revision=expected + 1)
        tx.put("companies", company, row)
        return {"id": company, **row}

    @classmethod
    def link(cls, tx, company, resource, enabled, expected):
        if (type(enabled) is not bool or not isinstance(resource, dict)
                or set(resource) != {"connection_id", "kind", "external_id"}
                or not all(isinstance(v, str) for v in resource.values())):
            raise ToolFailure("INVALID_ARGUMENT")
        row = tx.get("companies", company)
        if not row:
            raise ToolFailure("RESOURCE_NOT_ALLOWED")
        if row["revision"] != expected:
            raise ToolFailure("REVISION_CONFLICT")
        members = {_resource_key(item): item for item in row["resources"]}
        if enabled:
            if resource not in cls.published(tx):
                raise ToolFailure("RESOURCE_NOT_ALLOWED")
            members[_resource_key(resource)] = resource
        else:
            members.pop(_resource_key(resource), None)
        row.update(resources=list(members.values()), revision=expected + 1)
        tx.put("companies", company, row)
        return {"id": company, **row}

    @classmethod
    def search(cls, tx, company, *, unclassified=False):
        published = cls.published(tx)
        if company is None and not unclassified:
            return published
        if company is None:
            classified = {_resource_key(ref) for _, row in _rows(tx, "companies") for ref in row["resources"]}
            return [ref for ref in published if _resource_key(ref) not in classified]
        row = tx.get("companies", company)
        if not row:
            raise ToolFailure("RESOURCE_NOT_ALLOWED")
        members = {_resource_key(ref) for ref in row["resources"]}
        return [ref for ref in published if _resource_key(ref) in members]
