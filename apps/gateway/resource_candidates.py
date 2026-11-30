"""固定GA読取SAで管理者向け候補を取得する。公開状態の書き込みは行わない。"""
import asyncio
import re
import time

from operation_store import resource_ref
from tool_contracts import ToolFailure


class ResourceCandidates:
    def __init__(self, credential_provider, admin_reader):
        self.credentials = credential_provider
        self.admin = admin_reader

    @staticmethod
    def _properties(accounts):
        for account in accounts:
            name = account.get("display_name")
            for item in account.get("property_summaries", ()):
                match = re.fullmatch(r"properties/([1-9][0-9]{0,29})", item.get("property", ""))
                display = item.get("display_name")
                if not match or not isinstance(display, str) or not 1 <= len(display) <= 200:
                    raise ToolFailure("UPSTREAM_UNAVAILABLE")
                yield {"resource_ref": resource_ref(match[1]), "display_name": display,
                       "account_name": name[:200] if isinstance(name, str) else None}

    async def page(self, size, position):
        token, offset = (position["token"], position["offset"]) if position else ("", 0)
        deadline = time.monotonic() + 60
        results = []
        seen = set()
        async with asyncio.timeout(60):
            credential = await self.credentials.get("ga4-main")
            for _ in range(25):
                seen.add(token)
                response = await self.admin.page("accounts", None, token, credential, deadline)
                rows = list(self._properties(response["items"]))
                end = offset + size - len(results)
                results.extend(rows[offset:end])
                if end < len(rows):
                    return results, {"token": token, "offset": end}
                token, offset = response["next_page_token"], 0
                if not token:
                    return results, None
                if token in seen or not isinstance(token, str) or len(token) > 8192:
                    raise ToolFailure("UPSTREAM_UNAVAILABLE")
                if len(results) == size:
                    break
        return results, {"token": token, "offset": offset}
