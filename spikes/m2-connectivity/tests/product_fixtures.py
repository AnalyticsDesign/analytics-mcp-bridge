"""合成データを用いるGatewayテストの共有フィクスチャ。"""
from copy import deepcopy


class CredentialFixture:
    def __init__(self):
        self.calls = []
    async def get(self, connector_id="ga4-main"):
        self.calls.append(connector_id)
        return "fixture-ga-reader-token"


class ConnectorFixture:
    def __init__(self):
        self.calls, self.verified = [], False
        self.ready_result = True
        self.display_name = "Fixture GA property"
    async def ready(self, credential, deadline):
        self.calls.append(("ready", credential, deadline))
        self.verified = self.ready_result
        return self.ready_result
    async def execute(self, name, arguments, credential, deadline, **kwargs):
        from tool_contracts import ToolContracts
        assert self.verified
        self.calls.append((name, deepcopy(arguments), credential, deadline))
        return ToolContracts().success(name, {"property_id": arguments["property_id"], "property": {
            "name": "properties/" + arguments["property_id"], "display_name": self.display_name,
            "time_zone": "Asia/Tokyo", "currency_code": "JPY"}})


class SinkFixture:
    def __init__(self):
        self.events = []
    async def write(self, event):
        self.events.append(event)


class SchedulerFixture:
    async def verify(self, raw):
        if raw != "fixture-scheduler-token":
            raise ValueError("fixture-rejected")
        return {"fixture": True}
