"""Memory-only PKCE handoff to the system browser."""

import base64
import hashlib
import hmac
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from .factory_bridge import base_url
from .logging_setup import registry
from .platform_client import NativePlatformError


class DesktopLoginFlow:
    def __init__(self, mfg_url, source_id, *, timeout_s=300):
        self.origin = base_url(mfg_url, allow_http=urlsplit(mfg_url).hostname == "127.0.0.1")
        self.source_id = source_id
        self.timeout_s = timeout_s
        self.finished = threading.Event()
        self.cancelled = threading.Event()
        self.thread = None
        self.code = None

    def start(self):
        if self.thread is not None:
            raise NativePlatformError("login_already_started")
        self.verifier = secrets.token_urlsafe(64)
        self.state = secrets.token_urlsafe(32)
        registry.add(self.verifier)
        registry.add(self.state)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).decode().rstrip("=")
        flow = self

        class Callback(BaseHTTPRequestHandler):
            def log_message(self, *args):
                # The request line contains single-use credentials.
                return

            def do_GET(self):
                url = urlsplit(self.path)
                params = parse_qs(url.query)
                if url.path != "/cb":
                    self.send_error(404)
                    return
                states, codes = params.get("state", []), params.get("code", [])
                if (len(states) != 1 or not hmac.compare_digest(states[0].encode(), flow.state.encode())
                        or len(codes) != 1 or not 0 < len(codes[0]) <= 1024):
                    self.send_error(400)
                    return
                flow.code = codes[0]
                registry.add(flow.code)
                reply = "登录完成，可以关闭此页面，回到上位机。".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

        class Server(HTTPServer):
            def get_request(self):
                sock, address = super().get_request()
                sock.settimeout(min(1, flow.timeout_s))
                return sock, address

        server = Server(("127.0.0.1", 0), Callback)
        server.timeout = 0.1

        def serve():
            deadline = time.monotonic() + self.timeout_s
            try:
                while not self.cancelled.is_set() and self.code is None and time.monotonic() < deadline:
                    server.handle_request()
            finally:
                server.server_close()
                self.finished.set()

        redirect = f"http://127.0.0.1:{server.server_port}/cb"
        self.thread = threading.Thread(target=serve, name="rp1-desktop-callback", daemon=True)
        self.thread.start()
        return self.origin + "/api/v1/auth/feishu/desktop/start?" + urlencode({
            "redirect": redirect, "state": self.state, "workstation": self.source_id,
            "code_challenge": challenge, "code_challenge_method": "S256",
        })

    def wait(self):
        if self.thread is None:
            raise NativePlatformError("login_not_started")
        self.finished.wait()
        if self.cancelled.is_set():
            raise NativePlatformError("cancelled")
        if self.code is None:
            raise NativePlatformError("desktop_login_timeout")
        return self.code, self.verifier

    def cancel(self):
        self.cancelled.set()
