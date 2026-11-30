"""Transport uncertainty survives retries and output-size replacement."""
import asyncio
import time

import pytest
from execution_state import track_execution,mark_uncertain
from upstream_http import UpstreamHTTP,RetryableUpstream
from tool_contracts import ToolFailure

async def test_retried_success_keeps_earlier_uncertain_attempt_and_is_request_scoped():
    upstream=UpstreamHTTP('http://127.0.0.1:9001/mcp',jitter=lambda:0);calls=[]
    async def attempt(*args):
        calls.append(True)
        if len(calls)==1:raise RetryableUpstream('DEADLINE_EXCEEDED')
        return {'fixture':'success'}
    upstream._attempt=attempt
    with track_execution() as state:
        assert await upstream.call('get_property_details',{'property_id':'123'},'fixture',time.monotonic()+1)=={'fixture':'success'}
        assert state.uncertain is True
    with track_execution() as next_request: assert next_request.uncertain is False

async def test_context_propagates_to_worker_without_mixing_parallel_requests():
    async def execute(uncertain):
        with track_execution() as state:
            if uncertain: await asyncio.to_thread(mark_uncertain)
            await asyncio.sleep(0)
            return state.uncertain
    assert await asyncio.gather(execute(True),execute(False))==[True,False]
