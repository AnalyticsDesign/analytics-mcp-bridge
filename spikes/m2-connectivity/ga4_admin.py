"""M2用: 固定GA tokenでAdmin custom definitionsを1ページずつ読む。"""
import asyncio
import math
import re
import time

from google.analytics.admin_v1beta import AnalyticsAdminServiceClient
from google.analytics.data_v1beta import BetaAnalyticsDataClient
from google.api_core import exceptions as api_errors
from google.auth import exceptions as auth_errors
from google.oauth2.credentials import Credentials

from tool_contracts import ToolFailure
from execution_state import mark_uncertain


class GAAdminReader:
    async def page(self, kind, property_id, page_token, credential, deadline) -> dict:
        valid_scope = (
            kind == "accounts" and property_id is None
            or kind in ("dimensions", "metrics") and isinstance(property_id, str)
            and re.fullmatch(r"[1-9][0-9]{0,29}", property_id)
        )
        if (not valid_scope or not isinstance(page_token, str)
                or type(deadline) not in (int, float) or not math.isfinite(deadline)):
            raise ToolFailure("UPSTREAM_INVALID_ARGUMENT")
        if not isinstance(credential, str) or not credential:
            raise ToolFailure("UPSTREAM_UNAUTHENTICATED")
        if deadline <= time.monotonic():
            raise ToolFailure("DEADLINE_EXCEEDED")
        try:
            result = await asyncio.to_thread(self._read_page, kind, property_id, page_token, credential, deadline)
        except asyncio.CancelledError:
            mark_uncertain()
            raise
        # 元のSDK例外を__context__に残さず、固定コードだけを返す。
        if isinstance(result, str):
            if result in {'DEADLINE_EXCEEDED','UPSTREAM_UNAVAILABLE'}: mark_uncertain()
            raise ToolFailure(result)
        return result

    async def reporting_names(self, property_id, credential, deadline):
        """標準項目を含むAPI名。管理者の定義書previewの照合に使う。"""
        if not re.fullmatch(r"[1-9][0-9]{0,29}", property_id) or not credential:
            raise ToolFailure("UPSTREAM_INVALID_ARGUMENT")
        result = await asyncio.to_thread(self._reporting_names, property_id, credential, deadline)
        if isinstance(result, str):
            raise ToolFailure(result)
        return result

    @staticmethod
    def _reporting_names(property_id, credential, deadline):
        client = None
        result = "UPSTREAM_UNAVAILABLE"
        try:
            if deadline <= time.monotonic():
                return "DEADLINE_EXCEEDED"
            client = BetaAnalyticsDataClient(credentials=Credentials(token=credential))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "DEADLINE_EXCEEDED"
            metadata = client.get_metadata(request={"name": f"properties/{property_id}/metadata"},
                                           timeout=min(remaining, 10), retry=None)
            result = {kind: {name for row in getattr(metadata, kind)
                             for name in (row.api_name, *row.deprecated_api_names)}
                      for kind in ("dimensions", "metrics")}
        except Exception as error:
            result = _error_code(error)
        finally:
            if client is not None:
                try:
                    client.transport.close()
                except Exception:
                    result = "UPSTREAM_UNAVAILABLE"
        return result

    @staticmethod
    def _read_page(kind, property_id, page_token, credential, deadline):
        client = None
        result = "UPSTREAM_UNAVAILABLE"
        try:
            if deadline <= time.monotonic():
                return "DEADLINE_EXCEEDED"
            # ADC探索/refresh credentialを使用せず、固定readerが発行したtokenだけを使う。
            client = AnalyticsAdminServiceClient(credentials=Credentials(token=credential))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "DEADLINE_EXCEEDED"
            request = {"page_size": 200, "page_token": page_token}
            if kind == "accounts":
                method, field = client.list_account_summaries, "account_summaries"
            else:
                request["parent"] = f"properties/{property_id}"
                if kind == "dimensions":
                    method, field = client.list_custom_dimensions, "custom_dimensions"
                else:
                    method, field = client.list_custom_metrics, "custom_metrics"
            pager = method(request=request, timeout=min(45, remaining), retry=None)
            # pager本体をiterateすると次ページへ進むため、初回responseだけを取り出す。
            response = next(iter(pager.pages))
            items = getattr(response, field)
            result = {"items": [type(item).to_dict(item, use_integers_for_enums=False,
                                                   preserving_proto_field_name=True) for item in items],
                      "next_page_token": response.next_page_token}
        except Exception as error:
            result = _error_code(error)
        finally:
            # cancellationでもRPCが動くworker内でcloseし、処理中のtransportを閉じない。
            if client is not None:
                try:
                    client.transport.close()
                except Exception:
                    result = "UPSTREAM_UNAVAILABLE"
        return result


def _error_code(error):
    for classes, code in (
        ((api_errors.PermissionDenied, api_errors.Forbidden), "UPSTREAM_PERMISSION_DENIED"),
        ((api_errors.Unauthenticated, auth_errors.GoogleAuthError), "UPSTREAM_UNAUTHENTICATED"),
        ((api_errors.InvalidArgument, api_errors.BadRequest), "UPSTREAM_INVALID_ARGUMENT"),
        ((api_errors.ResourceExhausted, api_errors.TooManyRequests), "UPSTREAM_QUOTA_EXCEEDED"),
        ((api_errors.DeadlineExceeded,), "DEADLINE_EXCEEDED"),
    ):
        if isinstance(error, classes):
            return code
    return "UPSTREAM_UNAVAILABLE"
