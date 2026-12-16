from __future__ import annotations

import base64
import json
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from unittest.mock import Mock

from scripts import live_view


class LiveViewAuthTests(unittest.TestCase):
    def test_timeline_preserves_event_time_and_marks_old_segments(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "segment_001.stdout.jsonl"
            rows = [{"method": "item/started", "params": {"item": {
                "type": "dynamicToolCall", "tool": "tap", "id": str(i)}}} for i in range(2)]
            rows[0]["logged_at"] = 1700000000
            path.write_text("\n".join(map(json.dumps, rows)))
            first, second = live_view.RunState._parse_segment(path)
            self.assertEqual(first["logged_at"], 1700000000)
            self.assertEqual(second["segment_time"], path.stat().st_mtime)

    username = "看板"
    password = "test:秘密"

    def setUp(self) -> None:
        class TestHandler(live_view.Handler):
            state = Mock()
            live = None
            capture_mode = "artifacts"

        TestHandler.state.snapshot.return_value = {"run": "auth-test"}
        self.handler = TestHandler
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(
        self,
        method: str,
        path: str,
        authorization: str | None = None,
        body: str | None = None,
        *,
        forwarded_proto: str | None = None,
    ):
        headers = {}
        if authorization is not None:
            headers["Authorization"] = authorization
        if forwarded_proto is not None:
            headers["X-Forwarded-Proto"] = forwarded_proto
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    @staticmethod
    def basic(credential: str) -> str:
        return "Basic " + base64.b64encode(credential.encode("utf-8")).decode("ascii")

    def enable_auth(self) -> None:
        self.handler.auth_user = self.username.encode("utf-8")
        self.handler.auth_password = self.password.encode("utf-8")

    def test_auth_is_off_by_default(self) -> None:
        self.assertEqual(self.request("GET", "/")[0], 200)
        self.assertEqual(self.request("GET", "/api/state")[0], 200)
        self.assertEqual(self.request("POST", "/api/command", body="{}")[0], 400)

    def test_all_console_routes_require_credentials(self) -> None:
        self.enable_auth()
        for path in ("/", "/api/state?poll=1", "/api/command", "/live.jpg", "/stream.mjpg", "/latest.png"):
            with self.subTest(route=path):
                status, headers, body = self.request("GET", path)
                self.assertEqual(status, 401)
                self.assertEqual(headers["WWW-Authenticate"], 'Basic realm="VISTA Live Console", charset="UTF-8"')
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(body, b"")
        # A command must be rejected before it can reach the control store.
        self.assertEqual(self.request("POST", "/api/command", body='{"action":"stop"}')[0], 401)
        self.handler.state.controls.append.assert_not_called()
        self.handler.state.snapshot.assert_not_called()
        self.handler.state.latest_image.assert_not_called()
        self.assertEqual(self.request("GET", "/healthz")[0], 200)

    def test_wrong_or_invalid_credentials_are_rejected(self) -> None:
        self.enable_auth()
        for credential in (
            "Bearer token",
            "Basic !!!!",
            "Basic",
            self.basic(self.username),
            self.basic(f"{self.username}:wrong"),
            self.basic(f"wrong:{self.password}"),
        ):
            with self.subTest(authorization=credential):
                self.assertEqual(self.request("GET", "/", credential)[0], 401)

    def test_forwarded_http_never_challenges_for_credentials(self) -> None:
        self.enable_auth()
        auth = self.basic(f"{self.username}:{self.password}")
        for protocol in ("http", "https, http"):
            with self.subTest(protocol=protocol):
                status, headers, _ = self.request("GET", "/", auth, forwarded_proto=protocol)
                self.assertEqual(status, 403)
                self.assertIsNone(headers["WWW-Authenticate"])
        self.assertEqual(self.request("GET", "/", auth, forwarded_proto="https")[0], 200)

    def test_valid_credentials_reach_console_handlers(self) -> None:
        self.enable_auth()
        auth = self.basic(f"{self.username}:{self.password}").replace("Basic", "bAsIc", 1)
        status, headers, body = self.request("GET", "/", auth)
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertTrue(body.startswith(b"<!doctype html>"))
        status, _, body = self.request("GET", "/api/state", auth)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"run": "auth-test"})
        self.assertEqual(self.request("POST", "/api/command", auth, "{}")[0], 400)

