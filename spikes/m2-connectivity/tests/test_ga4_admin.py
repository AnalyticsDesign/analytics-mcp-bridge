"""実SDK client/transport/pagerをlocalhost gRPC fixtureで検証する。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from types import SimpleNamespace

import google.auth
from google.analytics.admin_v1beta import types
from google.analytics.admin_v1beta.services.analytics_admin_service.transports.grpc import AnalyticsAdminServiceGrpcTransport
import grpc
import pytest

from ga4_admin import GAAdminReader
from tool_contracts import ToolFailure


@pytest.fixture
def rpc(monkeypatch):
    fixture = SimpleNamespace(calls=[], credentials=[], closed=[], failure=None, block=False,
                              started=threading.Event(), release=threading.Event(), finished=threading.Event(),
                              closed_event=threading.Event())
    def dimension(request, context):
        return serve("dimensions", request, context)
    def metric(request, context):
        return serve("metrics", request, context)
    def accounts(request, context):
        return serve("accounts", request, context)
    def serve(kind, request, context):
        fixture.calls.append((kind, request, context.time_remaining()))
        fixture.started.set()
        if fixture.block:
            assert fixture.release.wait(3)
        try:
            if fixture.failure:
                context.abort(fixture.failure, "fixture-secret-api-free-text")
            if kind == "accounts":
                properties = ("111", "222") if not request.page_token else ("333",)
                token = "" if request.page_token else "fixture-account-page"
                return types.ListAccountSummariesResponse(account_summaries=[types.AccountSummary(
                    account="accounts/9", display_name="Fixture Account",
                    property_summaries=[types.PropertySummary(property=f"properties/{pid}", display_name=f"Fixture {pid}")
                                        for pid in properties])], next_page_token=token)
            if kind == "dimensions":
                return types.ListCustomDimensionsResponse(custom_dimensions=[types.CustomDimension(
                    name="properties/123/customDimensions/9", parameter_name="fixture_dimension",
                    display_name="Fixture dimension", description="Fixture description",
                    scope=types.CustomDimension.DimensionScope.EVENT, disallow_ads_personalization=True)],
                    next_page_token="fixture-next-dimension")
            return types.ListCustomMetricsResponse(custom_metrics=[types.CustomMetric(
                name="properties/123/customMetrics/7", parameter_name="fixture_metric", display_name="Fixture metric",
                description="Fixture description", scope=types.CustomMetric.MetricScope.EVENT,
                measurement_unit=types.CustomMetric.MeasurementUnit.CURRENCY,
                restricted_metric_type=[types.CustomMetric.RestrictedMetricType.COST_DATA])],
                next_page_token="fixture-next-metric")
        finally:
            fixture.finished.set()
    server = grpc.server(ThreadPoolExecutor(max_workers=2))
    server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler(
        "google.analytics.admin.v1beta.AnalyticsAdminService", {
            "ListAccountSummaries": grpc.unary_unary_rpc_method_handler(accounts,
                request_deserializer=types.ListAccountSummariesRequest.deserialize,
                response_serializer=types.ListAccountSummariesResponse.serialize),
            "ListCustomDimensions": grpc.unary_unary_rpc_method_handler(dimension,
                request_deserializer=types.ListCustomDimensionsRequest.deserialize,
                response_serializer=types.ListCustomDimensionsResponse.serialize),
            "ListCustomMetrics": grpc.unary_unary_rpc_method_handler(metric,
                request_deserializer=types.ListCustomMetricsRequest.deserialize,
                response_serializer=types.ListCustomMetricsResponse.serialize),
        }),))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    def channel(host, *, credentials, **kwargs):
        assert host == "analyticsadmin.googleapis.com:443"
        fixture.credentials.append(credentials)
        return grpc.insecure_channel(f"127.0.0.1:{port}")
    monkeypatch.setattr(AnalyticsAdminServiceGrpcTransport, "create_channel", staticmethod(channel))
    original_close = AnalyticsAdminServiceGrpcTransport.close
    def close(transport):
        fixture.closed.append((fixture.finished.is_set(), threading.get_ident()))
        fixture.closed_event.set()
        return original_close(transport)
    monkeypatch.setattr(AnalyticsAdminServiceGrpcTransport, "close", close)
    def no_adc(*args, **kwargs):
        raise AssertionError("ADC forbidden")
    monkeypatch.setattr(google.auth, "default", no_adc)
    try:
        yield fixture
    finally:
        fixture.release.set()
        server.stop(0).wait(3)


@pytest.mark.parametrize("kind", ["dimensions", "metrics"])
async def test_one_page_preserves_cursor_parent_and_normalizes_enum_fields(rpc, kind):
    result = await GAAdminReader().page(kind, "123", "fixture-current", "fixture-ga-token", time.monotonic() + 10)
    assert len(rpc.calls) == 1  # next_page_tokenがあっても次pageは消費しない。
    actual_kind, request, _ = rpc.calls[0]
    assert actual_kind == kind
    assert request.parent == "properties/123"
    assert request.page_size == 200
    assert request.page_token == "fixture-current"
    assert rpc.credentials[0].token == "fixture-ga-token"
    item = result["items"][0]
    assert item["scope"] == "EVENT"
    assert item["description"] == "Fixture description"
    assert "parameterName" not in item
    if kind == "dimensions":
        assert item["parameter_name"] == "fixture_dimension"
        assert item["disallow_ads_personalization"] is True
        assert result["next_page_token"] == "fixture-next-dimension"
    else:
        assert item["measurement_unit"] == "CURRENCY"
        assert item["restricted_metric_type"] == ["COST_DATA"]
        assert result["next_page_token"] == "fixture-next-metric"
    assert rpc.closed == [(True, rpc.closed[0][1])]
    assert rpc.closed[0][1] != threading.get_ident()


@pytest.mark.parametrize("remaining,want", [(5, 5), (90, 45)])
async def test_api_timeout_is_remaining_deadline_capped_at_45_seconds(rpc, remaining, want):
    await GAAdminReader().page("dimensions", "123", "", "fixture-ga-token", time.monotonic() + remaining)
    actual = rpc.calls[0][2]
    assert want - 1 < actual <= want + 0.1


@pytest.mark.parametrize("status,want", [
    (grpc.StatusCode.PERMISSION_DENIED, "UPSTREAM_PERMISSION_DENIED"),
    (grpc.StatusCode.UNAUTHENTICATED, "UPSTREAM_UNAUTHENTICATED"),
    (grpc.StatusCode.INVALID_ARGUMENT, "UPSTREAM_INVALID_ARGUMENT"),
    (grpc.StatusCode.RESOURCE_EXHAUSTED, "UPSTREAM_QUOTA_EXCEEDED"),
    (grpc.StatusCode.UNAVAILABLE, "UPSTREAM_UNAVAILABLE"),
    (grpc.StatusCode.DEADLINE_EXCEEDED, "DEADLINE_EXCEEDED"),
    (grpc.StatusCode.INTERNAL, "UPSTREAM_UNAVAILABLE"),
])
async def test_errors_are_classified_without_free_text_and_rpc_retry_is_disabled(rpc, status, want, caplog):
    rpc.failure = status
    with pytest.raises(ToolFailure) as failure:
        await GAAdminReader().page("metrics", "123", "", "fixture-ga-token", time.monotonic() + 2)
    assert failure.value.code == want
    assert str(failure.value) == want
    assert failure.value.details == []
    assert failure.value.__context__ is None
    assert "fixture-secret" not in caplog.text
    assert len(rpc.calls) == 1
    assert len(rpc.closed) == 1
    assert rpc.closed[0][0] is True


async def test_cancellation_does_not_close_transport_before_rpc_finishes(rpc):
    rpc.block = True
    task = asyncio.create_task(GAAdminReader().page("dimensions", "123", "", "fixture-ga-token", time.monotonic() + 5))
    try:
        assert await asyncio.to_thread(rpc.started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert rpc.closed == []
    finally:
        rpc.release.set()
    assert await asyncio.to_thread(rpc.closed_event.wait, 2)
    assert rpc.closed[0][0] is True


@pytest.mark.parametrize("property_id", ["0", "01", "-1", "123/other", "１２３", 123, "1" * 31])
async def test_noncanonical_property_id_is_rejected_before_rpc(rpc, property_id):
    with pytest.raises(ToolFailure, match="^UPSTREAM_INVALID_ARGUMENT$"):
        await GAAdminReader().page("dimensions", property_id, "", "fixture-ga-token", time.monotonic() + 5)
    assert rpc.calls == []
    assert rpc.credentials == []


async def test_expired_deadline_skips_client_creation(rpc):
    with pytest.raises(ToolFailure, match="^DEADLINE_EXCEEDED$"):
        await GAAdminReader().page("dimensions", "123", "", "fixture-ga-token", time.monotonic() - 1)
    assert rpc.credentials == []


@pytest.mark.parametrize("kind", ["accounts", None])
async def test_unknown_resource_kind_is_rejected_before_rpc(rpc, kind):
    with pytest.raises(ToolFailure, match="^UPSTREAM_INVALID_ARGUMENT$"):
        await GAAdminReader().page(kind, "123", "", "fixture-ga-token", time.monotonic() + 5)
    assert rpc.calls == []

async def test_candidate_paging_crosses_nested_properties_and_ga_page(rpc, monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "apps/gateway"))
    from resource_candidates import ResourceCandidates

    class Reader:
        async def get(self, name):
            assert name == "ga4-main"
            return "fixture-ga-token"

    candidates = ResourceCandidates(Reader(), GAAdminReader())
    first, position = await candidates.page(1, None)
    assert [item["resource_ref"]["external_id"] for item in first] == ["properties/111"]
    assert position == {"token": "", "offset": 1}
    final, position = await candidates.page(2, position)
    assert [item["resource_ref"]["external_id"] for item in final] == ["properties/222", "properties/333"]
    assert final[0]["account_name"] == "Fixture Account"
    assert position is None
    assert [request.page_token for kind, request, _ in rpc.calls if kind == "accounts"] == [
        "", "", "fixture-account-page",
    ]
    assert all(credential.token == "fixture-ga-token" for credential in rpc.credentials)
