import hashlib
import hmac
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(REPO_ROOT, "scripts", "staging"))

import smoke_test  # noqa: E402


class _MockStagingState:
    def __init__(self):
        self.req_count = 0
        self.verify_token = "smoke-verify-tok"
        self.app_secret = "smoke-meta-secret"
        self.valid_email = "smoke@example.com"
        self.valid_password = "SmokePassword123!"
        self.cookie_token = "jwt-smoke-token-123"
        self.fail_health = False
        self.omit_httponly = False


def _make_handler(state: _MockStagingState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def _send(self, code: int, body: bytes, content_type: str = "application/json", headers=None):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/api/health":
                state.req_count += 1
                if state.fail_health:
                    self._send(503, b'{"ok":false}')
                    return
                inst = f"api-{1 if state.req_count % 2 else 2}"
                self._send(200, json.dumps({"ok": True, "instance": inst}).encode("utf-8"))
                return

            if parsed.path == "/api/auth/status":
                self._send(200, json.dumps({"setupRequired": False}).encode("utf-8"))
                return

            if parsed.path == "/api/auth/me":
                cookie_hdr = self.headers.get("Cookie", "")
                if f"synapticchat_token={state.cookie_token}" in cookie_hdr:
                    self._send(200, json.dumps({"user": {"email": state.valid_email}}).encode("utf-8"))
                else:
                    self._send(401, b'{"detail":"Not authenticated"}')
                return

            if parsed.path == "/api/webhook/whatsapp":
                qs = parse_qs(parsed.query)
                if qs.get("hub.mode") == ["subscribe"] and qs.get("hub.verify_token") == [state.verify_token]:
                    challenge = (qs.get("hub.challenge") or [""])[0]
                    self._send(200, challenge.encode("utf-8"), content_type="text/plain")
                else:
                    self._send(403, b'{"detail":"Verification failed"}')
                return

            if parsed.path == "/":
                self._send(200, b"<!doctype html><html><body>Synaptic Chat</body></html>", content_type="text/html")
                return

            self._send(404, b'{"detail":"Not found"}')

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length)
            parsed = urlparse(self.path)

            if parsed.path == "/api/auth/login":
                data = json.loads(raw.decode("utf-8"))
                if data.get("email") == state.valid_email and data.get("password") == state.valid_password:
                    attrs = "Path=/; SameSite=Lax" if state.omit_httponly else "HttpOnly; Path=/; SameSite=Lax"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Set-Cookie", f"synapticchat_token={state.cookie_token}; {attrs}")
                    self.send_header("Set-Cookie", "other_cookie=abc; Path=/")
                    self.end_headers()
                    self.wfile.write(json.dumps({"user": {"email": state.valid_email, "role": "admin"}}).encode("utf-8"))
                else:
                    self._send(401, b'{"detail":"Invalid credentials"}')
                return

            if parsed.path == "/api/webhook/whatsapp":
                sig = self.headers.get("X-Hub-Signature-256", "")
                expected = "sha256=" + hmac.new(state.app_secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
                if hmac.compare_digest(sig, expected):
                    self._send(200, json.dumps({"ok": True, "stored": 0}).encode("utf-8"))
                else:
                    self._send(403, b'{"detail":"Invalid webhook signature"}')
                return

            self._send(404, b'{"detail":"Not found"}')

    return Handler


class TestSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.state = _MockStagingState()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(cls.state))
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.state.fail_health = False
        self.state.omit_httponly = False

    def test_health_login_webhook_full_pass(self):
        smoke_test.check_health(self.base_url, timeout=2.0, retries=2, retry_delay=0.05)
        smoke_test.check_login(
            self.base_url,
            email=self.state.valid_email,
            password=self.state.valid_password,
            timeout=2.0,
        )
        smoke_test.check_webhook(
            self.base_url,
            verify_token=self.state.verify_token,
            meta_app_secret=self.state.app_secret,
            timeout=2.0,
        )

    def test_login_and_webhook_without_optional_secrets(self):
        smoke_test.check_login(self.base_url, timeout=2.0)
        smoke_test.check_webhook(self.base_url, timeout=2.0)

    def test_health_failure_raises_smoke_error(self):
        self.state.fail_health = True
        with self.assertRaises(smoke_test.SmokeTestError):
            smoke_test.check_health(self.base_url, timeout=1.0, retries=2, retry_delay=0.01)

    def test_wrong_smoke_password_fails(self):
        with self.assertRaises(smoke_test.SmokeTestError):
            smoke_test.check_login(
                self.base_url,
                email=self.state.valid_email,
                password="bad-password",
                timeout=2.0,
            )

    def test_wrong_webhook_secret_fails(self):
        with self.assertRaises(smoke_test.SmokeTestError):
            smoke_test.check_webhook(
                self.base_url,
                verify_token=self.state.verify_token,
                meta_app_secret="wrong-secret",
                timeout=2.0,
            )

    def test_rejects_non_http_scheme(self):
        with self.assertRaises(smoke_test.SmokeTestError):
            smoke_test._http_request("file:///etc/passwd")

    def test_rejects_cookie_without_httponly(self):
        self.state.omit_httponly = True
        with self.assertRaises(smoke_test.SmokeTestError):
            smoke_test.check_login(
                self.base_url,
                email=self.state.valid_email,
                password=self.state.valid_password,
                timeout=2.0,
            )


if __name__ == "__main__":
    unittest.main()
