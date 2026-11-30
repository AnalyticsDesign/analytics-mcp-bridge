"""Cloud Run probe専用HTTP。公開MCPへはせず固定loopbackのTCPだけを見る。"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import threading


class _QuietHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def handle_error(self, request, client_address):
        # Broken pipe/timeoutのtracebackや入力をconsoleへ出さない。
        pass


class UpstreamHealthServer:
    def __init__(self, *, port=9002, target_port=9001):
        # Port DIはローカル検証用のみ。bind host/target host/URLは受け取らない。
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("Invalid internal health port")
        if type(target_port) is not int or not 1 <= target_port <= 65535:
            raise ValueError("Invalid internal target port")
        target = ("127.0.0.1", target_port)

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.connection.settimeout(0.25)

            def log_message(self, format, *args):
                pass

            def _respond(self, status, body):
                self.send_response_only(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                if self.command != "HEAD":
                    self.wfile.write(body)

            def send_error(self, code, message=None, explain=None):
                # BaseHTTPRequestHandlerの既定HTMLはmethod/pathを反射する。
                if code == 501:
                    self._respond(405, b'{"error":"METHOD_NOT_ALLOWED"}')
                else:
                    self._respond(code, b'{"error":"BAD_REQUEST"}')

            def do_GET(self):
                if self.path != "/health":
                    return self._respond(404, b'{"error":"NOT_FOUND"}')
                try:
                    with socket.create_connection(target, timeout=0.2):
                        pass
                except OSError:
                    return self._respond(503, b'{"ready":false}')
                self._respond(200, b'{"ready":true}')

            def do_POST(self):
                self._respond(405, b'{"error":"METHOD_NOT_ALLOWED"}')

        self._server = _QuietHTTPServer(("0.0.0.0", port), Handler)
        self._thread = None
        self._closed = False

    @property
    def address(self):
        return self._server.server_address

    def start(self):
        if self._closed or self._thread is not None:
            raise RuntimeError("Health server cannot be started")
        self._thread = threading.Thread(target=self._server.serve_forever,
            kwargs={"poll_interval": 0.1}, name="ga4-sidecar-health", daemon=True)
        self._thread.start()
        return self

    def close(self):
        if self._closed:
            return
        try:
            if self._thread is not None and self._thread.is_alive():
                self._server.shutdown()
        finally:
            self._server.server_close()
            if self._thread is not None and self._thread.ident is not None:
                self._thread.join(timeout=0.5)
            self._closed = True
