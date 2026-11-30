"""固定loopbackの公式MCPへ、GA短期tokenだけで要求単位の接続を作る。"""
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import random
import re
import time
from urllib.parse import urlsplit

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from tool_contracts import ToolFailure, MAX_RESULT_BYTES
from execution_state import mark_uncertain

class RetryableUpstream(Exception):
    def __init__(self, code): self.code=code; super().__init__(code)

class BoundedStream(httpx2.AsyncByteStream):
    def __init__(self, original): self.original=original
    async def __aiter__(self):
        total=0
        async for piece in self.original:
            total+=len(piece)
            if total>MAX_RESULT_BYTES: raise ToolFailure('RESULT_TOO_LARGE')
            yield piece
    async def aclose(self): await self.original.aclose()

def _known_exception(error):
    queue=[error]; seen=set()
    while queue:
        item=queue.pop(0)
        if id(item) in seen: continue
        seen.add(id(item))
        if isinstance(item,(ToolFailure,RetryableUpstream,httpx2.HTTPStatusError,httpx2.TransportError,TimeoutError)): return item
        queue.extend(getattr(item,'exceptions',()))
        if item.__cause__ is not None: queue.append(item.__cause__)
    return error

def _status_failure(status):
    if status in {502,503,504}: return RetryableUpstream('DEADLINE_EXCEEDED' if status==504 else 'UPSTREAM_UNAVAILABLE')
    return ToolFailure({400:'UPSTREAM_INVALID_ARGUMENT',401:'UPSTREAM_UNAUTHENTICATED',403:'UPSTREAM_PERMISSION_DENIED',429:'UPSTREAM_QUOTA_EXCEEDED'}.get(status,'UPSTREAM_UNAVAILABLE'))

class UpstreamHTTP:
    def __init__(self, url, *, jitter=random.random):
        parsed=urlsplit(url)
        if (parsed.scheme!='http' or parsed.hostname!='127.0.0.1' or parsed.username or parsed.password
                or parsed.path!='/mcp' or parsed.query or parsed.fragment): raise ValueError('A fixed loopback MCP URL is required')
        self.url,self.jitter=url,jitter
        self.expected=json.loads(Path(__file__).with_name('upstream-manifest.json').read_text())['tools']

    def check_manifest(self, actual):
        if any(actual.get(name)!=expected for name,expected in self.expected.items()): raise ToolFailure('UPSTREAM_UNAVAILABLE')
        return {'required_tools':len(self.expected),'additional_tools':sorted(set(actual)-set(self.expected))}

    @asynccontextmanager
    async def _session(self, credential, deadline):
        if not isinstance(credential,str) or not credential: raise ToolFailure('UPSTREAM_UNAUTHENTICATED')
        remaining=deadline-time.monotonic()
        if remaining<=0: raise ToolFailure('DEADLINE_EXCEEDED')
        timeout=min(45,remaining)
        async def limit(response): response.stream=BoundedStream(response.stream)
        async with httpx2.AsyncClient(headers={'Authorization':'Bearer '+credential,'x-bridge-deadline':str(time.time()+timeout)},
                trust_env=False,follow_redirects=False,timeout=httpx2.Timeout(timeout,connect=min(5,timeout)),event_hooks={'response':[limit]}) as http:
            async with Client(streamable_http_client(self.url,http_client=http,max_sse_event_size=MAX_RESULT_BYTES),cache=None,
                    read_timeout_seconds=timeout) as client:
                yield client

    async def verify(self, credential, deadline):
        try:
            async with asyncio.timeout(min(45,deadline-time.monotonic())):
                async with self._session(credential,deadline) as client:
                    tools=(await client.list_tools()).tools
            actual={tool.name:{'inputSchema':tool.input_schema,'readOnlyHint':tool.annotations.read_only_hint if tool.annotations else None} for tool in tools}
            return self.check_manifest(actual)
        except ToolFailure: raise
        except Exception: raise ToolFailure('UPSTREAM_UNAVAILABLE') from None

    async def _attempt(self, name, arguments, credential, deadline):
        async with self._session(credential,deadline) as client:
            response=await client.call_tool(name,arguments)
        try:
            body=response.structured_content
            if body is None:
                text=[part.text for part in response.content if part.type=='text']
                if len(text)!=1: raise ValueError()
                def reject_constant(value): raise ValueError()
                body=json.loads(text[0],parse_constant=reject_constant)
        except Exception: raise ToolFailure('UPSTREAM_UNAVAILABLE') from None
        if response.is_error:
            message=body.get('error','') if isinstance(body,dict) else ''
            prefix=re.match(r"^Failed to execute tool '"+re.escape(name)+r"': ([0-9]{3})(?:\s|:)",message) if isinstance(message,str) else None
            raise _status_failure(int(prefix.group(1))) if prefix else ToolFailure('UPSTREAM_UNAVAILABLE')
        if not isinstance(body,(dict,list)) or (isinstance(body,dict) and 'error' in body): raise ToolFailure('UPSTREAM_UNAVAILABLE')
        return body

    async def call(self, name, arguments, credential, deadline):
        if name not in self.expected: raise ToolFailure('UPSTREAM_INVALID_ARGUMENT')
        for attempt in range(2):
            remaining=deadline-time.monotonic()
            if remaining<=0: raise ToolFailure('DEADLINE_EXCEEDED')
            try:
                async with asyncio.timeout(min(45,remaining)):
                    return await self._attempt(name,arguments,credential,deadline)
            except asyncio.CancelledError:
                mark_uncertain()
                raise
            except Exception as caught:
                error=_known_exception(caught)
                if isinstance(error,ToolFailure):
                    if error.code in {'DEADLINE_EXCEEDED','UPSTREAM_UNAVAILABLE','RESULT_TOO_LARGE'}: mark_uncertain()
                    raise error from None
                if isinstance(error,httpx2.HTTPStatusError): error=_status_failure(error.response.status_code)
                elif isinstance(error,(httpx2.TimeoutException,TimeoutError)): error=RetryableUpstream('DEADLINE_EXCEEDED')
                elif isinstance(error,httpx2.TransportError): error=RetryableUpstream('UPSTREAM_UNAVAILABLE')
                if not isinstance(error,RetryableUpstream):
                    raise error if isinstance(error,ToolFailure) else ToolFailure('UPSTREAM_UNAVAILABLE') from None
                mark_uncertain()
                wait=self.jitter()
                if attempt or deadline-time.monotonic()<=wait: raise ToolFailure(error.code) from None
                await asyncio.sleep(wait)
        raise ToolFailure('UPSTREAM_UNAVAILABLE')
