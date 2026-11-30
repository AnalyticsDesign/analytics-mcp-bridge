"""実HTTP/公式MCPを使い、GA APIの外部通信だけを架空backendに置き換える。"""
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import socket
import subprocess
import sys

import httpx2
import pytest
import uvicorn


def unused_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]

@pytest.fixture
async def upstream():
    port = unused_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GOOGLE_", "GCLOUD_", "GCP_"))}
    process = subprocess.Popen([sys.executable, str(Path(__file__).with_name("upstream_fixture.py")), str(port)], env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    try:
        async with httpx2.AsyncClient(trust_env=False) as client:
            for _ in range(200):
                if process.poll() is not None:
                    raise RuntimeError("Fixture process failed before ready")
                try:
                    response = await client.get(url + "/__fixture_count")
                    if response.status_code == 200: break
                except httpx2.TransportError:
                    pass
                await asyncio.sleep(0.025)
            else: raise RuntimeError("Fixture ready deadline exceeded")
        yield url
    finally:
        process.terminate()
        try: process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill(); process.wait(timeout=5)

@asynccontextmanager
async def running(app):
    port = unused_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical", access_log=False))
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(200):
            if task.done(): await task
            if server.started: break
            await asyncio.sleep(0.01)
        else: raise RuntimeError("Probe ready deadline exceeded")
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5)
