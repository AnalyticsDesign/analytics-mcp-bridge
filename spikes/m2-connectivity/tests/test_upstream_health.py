"""Dedicated sidecar probe observes fixed loopback TCP only, without logging."""
import http.client
import json
from pathlib import Path
import socket
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from conftest import unused_port
from upstream_health import UpstreamHealthServer


def request(port, method="GET", path="/health", body=None, headers=None):
    connection=http.client.HTTPConnection("127.0.0.1",port,timeout=1)
    try:
        connection.request(method,path,body=body,headers=headers or {})
        response=connection.getresponse()
        return response.status,response.read(),dict(response.headers)
    finally: connection.close()


def test_health_is_503_until_fixed_loopback_tcp_listens_then_200():
    target=unused_port(); health=UpstreamHealthServer(port=0,target_port=target)
    health.start()
    try:
        assert health.address[0]=="0.0.0.0"
        status,body,_=request(health.address[1])
        assert (status,json.loads(body))==(503,{"ready":False})
        with socket.socket() as tcp:
            tcp.bind(("127.0.0.1",target)); tcp.listen()
            status,body,_=request(health.address[1])
            assert (status,json.loads(body))==(200,{"ready":True})
    finally: health.close()
    with pytest.raises(OSError): socket.create_connection(("127.0.0.1",health.address[1]),timeout=0.2)


@pytest.mark.parametrize("method,path,want",[("GET","/unknown?token=fixture-secret",404),("GET","/health?token=fixture-secret",404),("GET","http://attacker.example/health",404),("POST","/health",405),("PUT","/health",405),("TRACE","/health",405),("CUSTOMSECRET","/health",405)])
def test_unknown_paths_methods_and_input_are_not_reflected(method,path,want,capsys):
    health=UpstreamHealthServer(port=0,target_port=unused_port()); health.start()
    try:
        status,body,headers=request(health.address[1],method,path,body="fixture-secret-body",headers={"Authorization":"Bearer fixture-secret-header","X-Private":"fixture-secret-header"})
        assert status==want
        assert b"fixture-secret" not in body and b"CUSTOMSECRET" not in body
        assert "fixture-secret" not in str(headers)
    finally: health.close()
    captured=capsys.readouterr()
    assert captured.out==captured.err==""


def test_probe_uses_only_literal_loopback_and_bounded_socket_connect(monkeypatch):
    import upstream_health
    seen=[]
    def offline(address,timeout):
        seen.append((address,timeout))
        raise OSError("fixture-sensitive-transport-error")
    monkeypatch.setattr(upstream_health,"socket",SimpleNamespace(create_connection=offline))
    health=UpstreamHealthServer(port=0,target_port=9191); health.start()
    try:
        assert request(health.address[1],headers={"Host":"attacker.example","X-Upstream-URL":"https://attacker.example"})[:2]==(503,b'{"ready":false}')
        assert seen==[(("127.0.0.1",9191),0.2)]
    finally: health.close()


@pytest.mark.parametrize("options",[{"port":-1},{"port":65536},{"port":True},{"target_port":0},{"target_port":"https://attacker.example"},{"target_host":"attacker.example"},{"host":"127.0.0.1"}])
def test_only_internal_port_injection_is_supported(options):
    with pytest.raises((ValueError,TypeError)): UpstreamHealthServer(**options)


def test_shutdown_does_not_wait_for_slow_http_clients():
    health=UpstreamHealthServer(port=0,target_port=unused_port()); health.start()
    slow=socket.create_connection(("127.0.0.1",health.address[1]),timeout=1)
    try:
        slow.sendall(b"GET /health HTTP/1.1\r\nHost: fixture")
        start=time.monotonic(); health.close()
        assert time.monotonic()-start<1
        health.close()
    finally: slow.close()


@pytest.mark.parametrize("fail",[False,True])
def test_wrapper_main_starts_probe_after_app_and_closes_it_with_loopback_mcp_unchanged(tmp_path,fail):
    report=tmp_path/'lifecycle.json'
    script=r'''
import json,os,sys
from pathlib import Path
from types import SimpleNamespace
import upstream_runtime as runtime
import upstream_health
seen=[]
def app():
    seen.append("app")
    os.write(1,b"fixture-private-app-output")
    return object()
class Health:
    def __init__(self,*args,**kwargs):
        assert not args and not kwargs
        seen.append("health_init")
    def start(self):seen.append("health_start")
    def close(self):seen.append("health_close")
def run(app,**kwargs):
    seen.append(["mcp",kwargs["host"],kwargs["port"]])
    os.write(2,b"fixture-private-server-output")
    if sys.argv[2]=="True":raise RuntimeError("fixture-private-error")
runtime.build_bounded_http_app=app
upstream_health.UpstreamHealthServer=Health
sys.modules["uvicorn"]=SimpleNamespace(run=run)
os.environ.update(PORT="9191",UPSTREAM_HEALTH_HOST="attacker.example",UPSTREAM_HEALTH_PORT="9192",UPSTREAM_URL="https://attacker.example")
code=runtime.main([])
Path(sys.argv[1]).write_text(json.dumps(seen))
raise SystemExit(code)
'''
    process=subprocess.run([sys.executable,"-c",script,str(report),str(fail)],cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True,timeout=5)
    assert process.returncode==(1 if fail else 0)
    assert process.stdout==process.stderr==""
    assert json.loads(report.read_text())==["app","health_init","health_start",["mcp","127.0.0.1",9001],"health_close"]


def test_real_uvicorn_sigterm_exits_without_health_thread_delay(tmp_path):
    import signal
    health_port,target_port=unused_port(),unused_port()
    script=r'''
import sys
from starlette.applications import Starlette
import upstream_runtime as runtime
import upstream_health
import uvicorn
original_health=upstream_health.UpstreamHealthServer
original_run=uvicorn.run
runtime.build_bounded_http_app=lambda:Starlette()
upstream_health.UpstreamHealthServer=lambda:original_health(port=int(sys.argv[1]),target_port=int(sys.argv[2]))
def run(app,**kwargs):
    assert kwargs["host"]=="127.0.0.1" and kwargs["port"]==9001
    kwargs["port"]=int(sys.argv[2])
    return original_run(app,**kwargs)
uvicorn.run=run
raise SystemExit(runtime.main([]))
'''
    process=subprocess.Popen([sys.executable,"-c",script,str(health_port),str(target_port)],cwd=Path(__file__).resolve().parents[1],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    try:
        ready=False; deadline=time.monotonic()+6
        while time.monotonic()<deadline:
            assert process.poll() is None,"fixture stopped before ready"
            try:
                if request(health_port)[0]==200:
                    ready=True; break
            except OSError: pass
            time.sleep(0.02)
        assert ready,"local uvicorn fixture did not become ready"
        start=time.monotonic(); process.send_signal(signal.SIGTERM)
        stdout,stderr=process.communicate(timeout=5)
        assert time.monotonic()-start<5
        assert process.returncode in (0,-signal.SIGTERM)
        assert stdout==stderr==b""
        with pytest.raises(OSError):socket.create_connection(("127.0.0.1",health_port),timeout=0.2)
    finally:
        if process.poll() is None:
            process.kill(); process.communicate(timeout=2)
