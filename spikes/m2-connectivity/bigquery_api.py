"""BigQuery jobs REST API. Endpoints are derived from server-owned references."""
from urllib.parse import quote

import requests

from tool_contracts import ToolFailure


class BigQueryAPI:
    def __init__(self, request=None):
        self.request = request or self._request

    @staticmethod
    def _request(method, url, **kwargs):
        with requests.Session() as session:
            session.trust_env = False
            return session.request(method, url, **kwargs)

    def _call(self, ref, token, method, path, *, conflict=False, etag=None, **kwargs):
        endpoint = "https://bigquery.googleapis.com/bigquery/v2/projects/" + quote(ref["project"], safe="")
        try:
            headers = {"Authorization": "Bearer " + token}
            if etag is not None:
                headers["If-Match"] = etag
            response = self.request(method, endpoint + path,
                                    headers=headers, timeout=10,
                                    allow_redirects=False, **kwargs)
            if conflict and response.status_code == 409:
                return None
            if response.status_code == 403:
                raise ToolFailure("UPSTREAM_PERMISSION_DENIED")
            if response.status_code == 400:
                raise ToolFailure("UPSTREAM_INVALID_ARGUMENT")
            if response.status_code == 429:
                raise ToolFailure("UPSTREAM_QUOTA_EXCEEDED")
            if response.status_code != 200:
                raise ToolFailure("UPSTREAM_UNAVAILABLE")
            return response.json()
        except (requests.RequestException, ValueError):
            raise ToolFailure("UPSTREAM_UNAVAILABLE") from None

    @staticmethod
    def query_config(ref, sql, parameters):
        query = {"query": sql, "useLegacySql": False, "useQueryCache": False,
                 "maximumBytesBilled": str(ref["maximum_bytes_billed"])}
        if parameters:
            query.update(parameterMode="NAMED", queryParameters=parameters)
        return query

    def estimate(self, ref, sql, token, parameters):
        config = self.query_config(ref, sql, parameters)
        result = self._call(ref, token, "POST", "/jobs",
                            json={"jobReference": {"projectId": ref["project"], "location": ref["location"]},
                                  "configuration": {"dryRun": True, "query": config}})
        stats = result.get("statistics", {}).get("query", {})
        if stats.get("statementType") != "SELECT":
            raise ToolFailure("UPSTREAM_INVALID_ARGUMENT")
        size = int(stats["totalBytesProcessed"])
        if size < 0 or size > ref["maximum_bytes_billed"]:
            raise ToolFailure("UPSTREAM_INVALID_ARGUMENT")
        return size

    def submit(self, ref, sql, token, *, parameters=None):
        job = {"projectId": ref["project"], "location": ref["location"], "jobId": ref["job_id"]}
        query = self.query_config(ref, sql, parameters)
        result = self._call(ref, token, "POST", "/jobs", conflict=True,
                            json={"jobReference": job, "configuration": {"query": query}})
        if result is None:
            result = self._call(ref, token, "GET", "/jobs/" + quote(ref["job_id"], safe=""),
                                params={"location": ref["location"]})
            existing = result.get("configuration", {}).get("query", {})
            if any(existing.get(key) != value for key, value in query.items()):
                raise ToolFailure("UPSTREAM_INVALID_ARGUMENT")
        if result.get("jobReference") != job:
            raise ToolFailure("UPSTREAM_UNAVAILABLE")
        return job

    def results(self, ref, token, *, page_token=None, page_size=100):
        params = {"location": ref["location"], "timeoutMs": 0, "maxResults": page_size}
        if page_token:
            params["pageToken"] = page_token
        return self._call(ref, token, "GET", "/queries/" + quote(ref["job_id"], safe=""), params=params)

    def reconcile_view(self, source_project, source_dataset, view, publish, token, *, authorize=None):
        project, dataset, table = view.split(".")
        entry = {"view": {"projectId": project, "datasetId": dataset, "tableId": table}}
        ref = {"project": source_project}
        path = "/datasets/" + quote(source_dataset, safe="")
        current = self._call(ref, token, "GET", path)
        access = current.get("access")
        if not isinstance(access, list) or not current.get("etag"):
            raise ToolFailure("UPSTREAM_UNAVAILABLE")
        if authorize is not None and not authorize():
            raise ToolFailure("RESOURCE_NOT_ALLOWED")
        if (entry in access) != publish:
            updated = access + [entry] if publish else [item for item in access if item != entry]
            self._call(ref, token, "PATCH", path, etag=current["etag"], json={"access": updated})
        verified = self._call(ref, token, "GET", path)
        if not isinstance(verified.get("access"), list):
            raise ToolFailure("UPSTREAM_UNAVAILABLE")
        return entry in verified["access"]
