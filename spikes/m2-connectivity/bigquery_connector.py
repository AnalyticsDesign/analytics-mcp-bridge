"""Execute queries using only the credential bound to the admitted connection."""
import asyncio
import time

from bigquery_api import BigQueryAPI
from bigquery_queries import SavedQueries
from bigquery_jobs import BigQueryJobs
from tool_contracts import ToolFailure


class BigQueryConnector:
    def __init__(self, store, credential_for, api=None, *, now=time.time):
        self.store = store
        self.jobs = BigQueryJobs(store, now=now)
        self.credential_for = credential_for
        self.api = api or BigQueryAPI()

    def enabled(self):
        def read(tx):
            after = None
            while True:
                rows = tx.scan("connections", limit=100, after=after, where=("kind", "==", "bigquery"))
                if any(row.get("enabled") is True for _, row in rows):
                    return True
                if len(rows) < 100:
                    return False
                after = rows[-1][0]
        return self.store.atomic(read)

    async def execute(self, name, args, receipt, *, expected_version=None, fixed_scope=None):
        connection = receipt.data_snapshot["connection_id"]
        actor = receipt.actor_id
        if name == "bigquery_search_queries":
            return await asyncio.to_thread(SavedQueries(self.store).search, connection, args.get("search", ""),
                                           args.get("limit", 25), args.get("cursor"))
        op = args["operation_id"]
        request_id = receipt.operation_id
        if name == "bigquery_run_query":
            ref, query = await asyncio.to_thread(self.jobs.reserve_saved, actor, connection, op,
                                                 args["query_id"], args["values"], request_id=request_id,
                                                 expected_version=expected_version, fixed_scope=fixed_scope)
            token = await self.credential_for(receipt.data_snapshot["fixed_account"]).get("bigquery")
            await asyncio.to_thread(self.api.estimate, ref, query["sql"], token, query["bindings"])
            await asyncio.to_thread(self.jobs.authorize_submission, actor, connection, op, fixed_scope)
            await asyncio.to_thread(self.api.submit, ref, query["sql"], token, parameters=query["bindings"])
            return {"operation_id": op, "version": query["version"]}
        if name == "bigquery_submit":
            ref = await asyncio.to_thread(self.jobs.reserve, actor, connection, op, args["sql"], request_id=request_id,
                                          fixed_scope=fixed_scope)
            token = await self.credential_for(receipt.data_snapshot["free_account"]).get("bigquery")
            await asyncio.to_thread(self.jobs.authorize_submission, actor, connection, op, fixed_scope)
            await asyncio.to_thread(self.api.submit, ref, args["sql"], token)
            return {"operation_id": op}
        ref, purpose = await asyncio.to_thread(
            self.jobs.result_access, actor, op, connection_id=connection, request_id=request_id, fixed_scope=fixed_scope)
        token = await self.credential_for(receipt.data_snapshot[purpose]).get("bigquery")
        result = await asyncio.to_thread(self.api.results, ref, token, page_token=args.get("page_token"),
                                         page_size=args.get("page_size", 100))
        # Do not release a page after a publication change during upstream I/O.
        await asyncio.to_thread(self.jobs.result_access, actor, op, connection_id=connection, fixed_scope=fixed_scope)
        if result.get("errors"):
            raise ToolFailure("UPSTREAM_INVALID_ARGUMENT")
        return {"complete": result.get("jobComplete") is True, "rows": result.get("rows", []),
                "schema": result.get("schema", {}), "next_page_token": result.get("pageToken")}
