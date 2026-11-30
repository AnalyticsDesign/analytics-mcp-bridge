"""Test-only subprocess. Never deployed; stdout/stderr are discarded by the launcher."""
import json
import sys
import time

import google.auth
from google.analytics import data_v1beta as ga, admin_v1beta as admin
from google.api_core import exceptions as api_errors
import analytics_mcp.tools.reporting.metadata as metadata
import analytics_mcp.tools.reporting.realtime as realtime
import analytics_mcp.tools.admin.info as info
import analytics_mcp.tools.admin.config as config
import analytics_mcp.tools.reporting.core as core
from analytics_mcp.tools.client import _request_credentials
from analytics_mcp.server import parse_args, build_http_app
import uvicorn

class FixtureDataClient:
    def run_report(self, request):
        time.sleep(0.025)
        property_id = request.property.split("/")[-1]
        failures={'403':api_errors.PermissionDenied,'401':api_errors.Unauthorized,'400':api_errors.InvalidArgument,'429':api_errors.ResourceExhausted}
        if property_id in failures: raise failures[property_id]('fixture-sensitive-ga-message')
        events = [("x" * (2 * 1024 * 1024) if property_id == "888" else "fixture-" + property_id)]
        if property_id == "123456789" and [item.start_date for item in request.date_ranges] == ["2025-02-01"]:
            events = ["first_event", "second_event"]
        selected = events[request.offset:request.offset + request.limit] if len(events) > 1 else events
        return ga.RunReportResponse(
            dimension_headers=[ga.DimensionHeader(name="eventName")],
            metric_headers=[ga.MetricHeader(name="eventCount", type_=ga.MetricType.TYPE_INTEGER)],
            rows=[ga.Row(dimension_values=[ga.DimensionValue(value=event)],
                         metric_values=[ga.MetricValue(value="11" if property_id == "111" else "22")])
                  for event in selected],
            row_count=len(events),
            metadata=ga.ResponseMetaData(time_zone="Asia/Tokyo"),
        )

    def get_metadata(self, name):
        return ga.Metadata(dimensions=[ga.DimensionMetadata(api_name='customEvent:lead_type',ui_name='Lead type',custom_definition=True)],
            metrics=[ga.MetricMetadata(api_name='customEvent:lead_value',ui_name='Lead value',custom_definition=True)])
    def run_realtime_report(self, request):
        return ga.RunRealtimeReportResponse(rows=[],row_count=0)

class FixtureAdminClient:
    def get_property(self, request): return admin.Property(name=request.name,display_name='Fixture',time_zone='Asia/Tokyo')
    def list_key_events(self, request): return [admin.KeyEvent(name=request.parent+'/keyEvents/1',event_name='purchase')]

def create_fixture_admin():
    creds = _request_credentials.get()
    if creds is None or creds.token != 'fixture-ga-only': raise PermissionError('Unexpected GA credentials')
    return FixtureAdminClient()

def create_fixture_client():
    creds = _request_credentials.get()
    if creds is None or creds.token != "fixture-ga-only":
        raise PermissionError("Unexpected credentials at GA boundary")
    return FixtureDataClient()

def reject_adc(*args, **kwargs):
    raise AssertionError("ADC fallback is forbidden in this fixture")

core.create_data_api_client = create_fixture_client
metadata.create_data_api_client = create_fixture_client
realtime.create_data_api_client = create_fixture_client
info.create_admin_api_client = create_fixture_admin
config.create_admin_api_client = create_fixture_admin
google.auth.default = reject_adc
app = build_http_app(parse_args(["--transport", "http", "--stateless-http", "--host", "127.0.0.1", "--port", sys.argv[1]]))

class ObservedApp:
    def __init__(self, app): self.app, self.calls = app, 0
    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/__fixture_count":
            body = json.dumps({"tool_calls": self.calls}).encode()
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": body})
            return
        body = bytearray()
        async def observing_receive():
            message = await receive()
            if message["type"] == "http.request":
                body.extend(message.get("body", b""))
                if not message.get("more_body", False) and body:
                    data = json.loads(body)
                    if isinstance(data, dict) and data.get("method") == "tools/call": self.calls += 1
            return message
        await self.app(scope, observing_receive, send)

if __name__ == "__main__":
    uvicorn.run(ObservedApp(app), host="127.0.0.1", port=int(sys.argv[1]), access_log=False, log_level="critical")
