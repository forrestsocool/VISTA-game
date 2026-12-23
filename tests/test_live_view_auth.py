from __future__ import annotations

import base64
import io
import json
import os
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock

from scripts import live_view


class LiveViewAuthTests(unittest.TestCase):
    def test_action_uses_recorded_time_and_full_screen_after_inspection(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = live_view.RunState(Path(tmp), Path(tmp) / "control")
            for kind, width in [("current", 1280), ("derived", 240)]:
                state._apply_event({"event": "tool_result", "observation": [
                    {"kind": kind, "views": [{"width": width, "height": 720}]}
                ]})
            state._apply_event({"event": "tool_started", "ts": 1700000000,
                                "call_id": "id", "tool": "tap", "arguments": {"x": 630, "y": 321}})
            action = state._recent_actions[-1]
            self.assertEqual((action["width"], action["timestamp"]), (1280, 1700000000))

    @unittest.skipUnless(os.getenv("VISTA_TEST_CHROME"), "requires a local Chromium executable")
    def test_light_console_renders_all_gestures_and_beijing_clock(self):
        from playwright.sync_api import sync_playwright

        with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
            self.handler.state = live_view.RunState(Path(tmp), Path(tmp) / "control")
            browser = pw.chromium.launch(executable_path=os.environ["VISTA_TEST_CHROME"])
            page = browser.new_page(timezone_id="America/New_York")
            page.goto(f"http://127.0.0.1:{self.server.server_port}", wait_until="domcontentloaded")
            self.assertEqual(page.evaluate("fmtTime(1700000000)"), "06:13:20")
            self.assertEqual(page.evaluate("getComputedStyle(document.documentElement).colorScheme"), "light")
            for tool in sorted(live_view.ACTION_TOOLS):
                data = page.evaluate("""tool => {
                    const a = {tool, call_id:tool, seq:1, timestamp:Date.now()/1000,
                        width:1280, height:720, arguments:{x:40,y:90,x1:20,y1:30,x2:120,y2:60,
                        steps:[{x:20,y:90},{x:80,y:90}],key:'Back'}};
                    renderActionBar([a], {});
                    renderOverlay([a]);
                    return [document.querySelectorAll('#recentStrip svg').length,
                        $('overlay').childElementCount, $('actionBadge').textContent];
                }""", tool)
                self.assertEqual(data[0], 1)
                self.assertEqual(bool(data[1]), tool in {
                    "tap", "tap_sequence", "long_press", "swipe", "long_press_drag"})
                self.assertTrue(data[2])
            browser.close()

    def test_chart_uses_recorded_time_and_leaves_missing_intervals_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = self.handler.state = live_view.RunState(root, root / "control")
            base = 1700000100
            self.assertEqual(state.trend(900)["points"], [])
            events = []
            for i, (offset, changed) in enumerate([(30, True), (0, None), (44, False), (-1, False)]):
                events.append(dict(event="tool_started", tool="tap", arguments={"x": 25, "y": 43},
                                        call_id=str(i), ts=base+offset))
                events.append(dict(event="cloudphone_step", ts=base+offset,
                                        latency_s=i+1, changed=changed))
            events.append(dict(event="cloudphone_step", latency_s=1, changed=True))
            (root/"artifacts").mkdir()
            log = root/"artifacts/events.jsonl"
            log.write_text("".join(json.dumps(e)+"\n" for e in events))
            status, _, body = self.request("GET", f"/api/trend?span=900&end={base+45}")
            self.assertEqual(status, 200)
            data = json.loads(body)
            self.assertEqual((data["interval"], len(data["points"])), (15, 60))
            first, unknown, missing, pair = data["points"][-4:]
            self.assertEqual(first["change_rate"], 0)
            self.assertIsNone(unknown["change_rate"])
            self.assertIsNone(missing)
            self.assertEqual((pair["steps"], pair["change_rate"], pair["dup_tap_rate"],
                              pair["avg_latency_s"]), (2, 50, 50, 2))
            self.assertEqual(state.trend(900, base)["points"][-1], first)
            self.assertEqual(self.request("GET", "/api/trend?span=-1")[0], 400)
            self.assertEqual(self.request("GET", "/api/trend?end=invalid")[0], 400)
            self.assertEqual(state._window_stats(state._step_metrics)["observed"], 4)
            log.write_text("")
            for _ in range(40):
                if self.request("GET", f"/api/trend?span=900&end={base+45}")[2] == b'{"points":[]}':
                    break
                time.sleep(.05)
            self.assertEqual(state.trend(900)["points"], [])

    @unittest.skipUnless(os.getenv("VISTA_TEST_CHROME"), "requires a local Chromium executable")
    def test_workspace_chart_orders_documents_and_changelog(self):
        from playwright.sync_api import sync_playwright

        with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
            root = Path(tmp)
            state = self.handler.state = live_view.RunState(root, root / "control")
            (root/"artifacts").mkdir()
            (root/"artifacts/events.jsonl").write_text("".join(
                json.dumps(dict(event="cloudphone_step", ts=1700000100+offset,
                                latency_s=2, changed=False))+"\n" for offset in (0,3600,3900)))
            browser = pw.chromium.launch(executable_path=os.environ["VISTA_TEST_CHROME"])
            page = browser.new_page(timezone_id="America/New_York")
            page.set_default_timeout(4500)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{self.server.server_port}")
            page.wait_for_function("trend?.interval===60")
            self.assertIn("天衍 TIANVISTA", page.title())
            page.click("#brand")
            self.assertEqual(page.locator("#modules dt").all_text_contents(),
                             ["画面识别", "自动操作", "定时巡检", "文档", "血量保护", "云手机", "运行分析"])
            page.wait_for_function("$('brandMark').naturalWidth > 0")
            self.assertTrue(page.locator("#brandIcon").get_attribute("href").startswith("data:image/svg+xml"))
            page.keyboard.press("Escape")
            self.assertLess(page.locator(".trendBlock").bounding_box()["height"], 245)
            self.assertFalse(page.is_visible("#metricRows"))
            page.click("#comparison summary")
            self.assertTrue(page.is_visible("#metricRows"))
            page.click("#comparison summary")
            page.click('[data-span="900"]')
            page.wait_for_function("trend?.interval===15")
            self.assertIn("100%", page.text_content("#curve"))
            self.assertIn("2s", page.text_content("#curve"))
            self.assertEqual(page.locator("#curve [data-series]").count(), 3)
            page.click('[data-key="change_rate"]')
            self.assertEqual(page.locator("#curve [data-series]").count(), 2)
            page.click('[data-key="change_rate"]')
            page.locator("#plot").press("ArrowRight")
            self.assertIn("单步耗时", page.inner_text("#tip"))
            self.assertIn("画面变化率", page.inner_text("#tip"))
            self.assertIn("07:20:00", page.inner_text("#tip"))
            page.click("#prev")
            page.wait_for_function("trend && trend.end < trend.latest")
            page.click("#now")
            page.wait_for_function("trend && trend.end === trend.latest")
            page.click("#version")
            self.assertIn("北京时间", page.inner_text("#changes"))
            page.keyboard.press("Escape")
            page.click("#newOrder")
            page.fill("#composerInput", "先整理背包")
            page.click("#sendBtn")
            page.wait_for_selector("#commands [data-cancel]")
            self.assertEqual(page.locator(".orderTags .type").all_text_contents(), ["临时指令", "处理中"])
            page.click("#commands [data-cancel]")
            page.wait_for_selector("#commands [data-kind=已取消]")
            page.click("[data-mode=focus]")
            page.fill("#composerInput", "领取奖励")
            page.click("#sendBtn")
            page.wait_for_selector("#commands [data-kind=阶段目标]")
            self.assertEqual(page.locator(".orderTags .type").all_text_contents(),
                             ["阶段目标", "处理中", "临时指令", "已取消"])
            self.assertNotIn("阶段目标：", page.inner_text("#commands"))
            ledger = live_view.UserDirectiveLedger(root / "control")
            ledger.update(ledger.active()[0]["id"], "verified", evidence="奖励领取成功，已显示到账提示")
            page.wait_for_selector("#commands [data-kind=已完成]")
            self.assertEqual(page.locator(".orderTags .type").all_text_contents()[:2], ["阶段目标", "已完成"])
            page.click("[data-tab=stream]")
            self.assertNotIn("先整理背包", page.inner_text("#timeline"))
            page.click("[data-tab=docs]")
            page.click("#pbModeEdit")
            page.fill("#pbTextarea", "经验一")
            page.click("#pbReplaceBtn")
            page.wait_for_function("$('playbookBody').textContent.includes('经验一')")
            page.click("#pbModeAppend")
            self.assertEqual(page.input_value("#pbTextarea"), "")
            page.fill("#pbTextarea", "经验二")
            page.click("#pbAppendBtn")
            page.wait_for_function("$('playbookBody').textContent.includes('经验二')")
            self.assertEqual(page.inner_text("#playbookBody").count("经验一"), 1)
            for doc in ["guide", "working", "charter", "todos"]:
                page.click(f"[data-doc={doc}]")
                self.assertFalse(page.is_visible("#pbModeEdit"))
                self.assertFalse(page.is_visible("#pbTextarea"))
            page.set_viewport_size({"width": 375, "height": 810})
            page.click("[data-tab=trends]")
            self.assertTrue(page.evaluate("$('pane-trends').scrollWidth <= $('pane-trends').clientWidth"))
            self.assertFalse(errors)
            browser.close()

    def test_timeline_preserves_event_time_and_marks_old_segments(self):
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
        from tests.test_console_api import ConsoleServer
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        class TestHandler(live_view.Handler):
            state = live_view.RunState(root, root/"control")
        self.handler = TestHandler
        self.server = ConsoleServer(self, TestHandler)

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

    @unittest.skipUnless(os.getenv("VISTA_TEST_CHROME"), "requires a local Chromium executable")
    def test_delayed_live_frames_replace_snapshot_and_reconnect_on_handoff(self):
        from PIL import Image
        from playwright.sync_api import sync_playwright

        class Feed:
            _stop = threading.Event()
            frame = None
            error = None
            stream_id = "original"

            def touch_viewer(self):
                pass

            def status(self):
                return {"fps": 15, "has_frame": self.frame is not None,
                        "stream_id": self.stream_id, "error": self.error}

            def wait_next(self, last_seq, timeout):
                self._stop.wait(0.07)
                return self.frame, last_seq + 1, time.time(), None

        feed = Feed()
        self.addCleanup(feed._stop.set)
        self.handler.live = feed
        self.handler.capture_mode = "live"
        with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
            root = Path(tmp)
            self.handler.state = live_view.RunState(root, root / "control")
            visuals = root / "artifacts/context/visuals"
            (root / "transport").mkdir(exist_ok=True)
            visuals.mkdir(parents=True)
            Image.new("RGB", (80, 40)).save(visuals / "old.png")
            browser = pw.chromium.launch(executable_path=os.environ["VISTA_TEST_CHROME"])
            page = browser.new_page()
            page.set_default_timeout(5000)
            page.goto(f"http://127.0.0.1:{self.server.server_port}", wait_until="domcontentloaded")
            page.wait_for_function("document.querySelector('#stream').naturalWidth === 80")
            buf = io.BytesIO()
            Image.new("RGB", (160, 90), "green").save(buf, "JPEG")
            feed.frame = buf.getvalue()
            page.wait_for_function("document.querySelector('#stream').naturalWidth === 160")
            from vista.benchmarks.cloudphone.liveness import auto_handoff, set_paused
            control = root / "control"
            page.wait_for_selector('#handoffStatus.running:has-text("AI 自动操作中")')
            page.get_by_role("button", name="暂停", exact=True).click()
            page.wait_for_selector('#handoffStatus:has-text("人工暂停")')
            page.reload()
            page.wait_for_selector('#manualBtn:has-text("启动")')
            set_paused(control, True, expected=auto_handoff(control))
            page.wait_for_selector('#handoffStatus:has-text("人工暂停 + 自动暂停")')
            page.get_by_role("button", name="启动", exact=True).click()
            page.wait_for_selector('#manualBtn:has-text("暂停")')
            self.assertTrue(live_view.handoff(control).startswith("paused"))
            set_paused(control, False, expected=auto_handoff(control))
            page.wait_for_selector('#handoffStatus.running:has-text("AI 自动操作中")')
            self.assertFalse(page.is_visible("#status"))
            for action in ("pause", "resume"):
                response = page.request.post(f"http://127.0.0.1:{self.server.server_port}/api/command",
                                             data={"action": action})
                self.assertEqual(response.status, 400)
                previous = page.locator("#stream").evaluate("img => img.currentSrc")
                set_paused(control, action == "pause", expected=auto_handoff(control))
                label = "AI 已暂停" if action == "pause" else "AI 自动操作中"
                page.wait_for_selector(f'#handoffStatus:has-text("{label}")')
                page.wait_for_function("""previous => {
                    const img = document.querySelector('#stream');
                    return img.currentSrc !== previous &&
                        img.currentSrc.includes('/stream.mjpg?') && img.naturalWidth === 160;
                }""", arg=previous)
            previous = page.locator("#stream").evaluate("img => img.currentSrc")
            feed.stream_id = "replacement"
            page.wait_for_function("""previous => {
                const img = document.querySelector('#stream');
                return img.currentSrc !== previous && img.naturalWidth === 160;
            }""", arg=previous)
            feed.error = "Player window unavailable"
            feed.frame = None
            page.wait_for_selector("#stage", state="hidden")
            self.assertIn("直播中断", page.locator("#liveBadge").inner_text())
            feed.frame = buf.getvalue()
            feed.error = None
            page.wait_for_selector("#stream", state="visible")
            page.wait_for_function("document.querySelector('#stream').naturalWidth === 160")
            self.assertTrue(live_view.handoff(control).startswith("running"))
            browser.close()

    @unittest.skipUnless(os.getenv("VISTA_TEST_CHROME"), "requires a local Chromium executable")
    def test_replay_uses_matching_frames_then_resumes_live(self):
        from PIL import Image
        from playwright.sync_api import sync_playwright

        with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
            root = Path(tmp)
            evidence = root / "artifacts/evidence"
            evidence.mkdir(parents=True)
            state = self.handler.state = live_view.RunState(root, root / "control")
            for i in range(14):
                digest = f"{i:064x}"
                Image.new("RGB", (100+i, 60)).save(evidence/digest, "WEBP")
                obs = [{"kind": "current", "moment": f"decision-{i:04}-frame-0",
                        "views": [{"width":100+i, "height":60, "sha256":digest, "mime_type":"image/webp"}]}]
                if i:
                    state._apply_event(dict(event="tool_started", ts=1700000000+i, tool="wait",
                                            arguments={"ms": 3000}, call_id=str(i)))
                state._apply_event(dict(event="evidence_event", environment=bool(i), observation=obs))
                if i:
                    state._apply_event(dict(event="tool_result", success=True, call_id=str(i), observation=obs))
            self.assertEqual(self.request("GET", "/api/frame/" + "f"*64)[0], 404)
            self.handler.capture_mode = "live"
            self.handler.live = Mock()
            self.handler.live.status.return_value = dict(fps=1, has_frame=True)
            buf = io.BytesIO()
            Image.new("RGB", (160, 90)).save(buf, "JPEG")
            self.handler.live.latest.return_value = buf.getvalue(), time.time(), None
            browser = pw.chromium.launch(executable_path=os.environ["VISTA_TEST_CHROME"])
            page = browser.new_page(timezone_id="America/New_York")
            page.set_default_timeout(5000)
            frames = []
            page.on("request", lambda r: frames.append(int(r.url.split("/")[-1], 16))
                    if "/api/frame/" in r.url else None)
            page.goto(f"http://127.0.0.1:{self.server.server_port}")
            live = "document.querySelector('#stream').naturalWidth === 160"
            page.wait_for_function(live)
            page.click('[data-seq="2"]')
            page.wait_for_function("document.querySelector('#stream').naturalWidth === 101")
            self.assertIn("06:13:22", page.locator("#frameTime").inner_text())
            self.assertTrue(page.evaluate("""() => {
                const style = getComputedStyle($('frameTime'));
                return style.bottom !== 'auto' && style.right !== 'auto'
                    && style.backgroundColor.startsWith('rgba') && style.pointerEvents === 'none';
            }"""))
            page.click('[data-seq="13"]')
            page.wait_for_function("document.querySelector('#stream').naturalWidth === 112")
            page.keyboard.press("Escape")
            page.wait_for_function(live)
            frames.clear()
            page.click('[data-seq="1"]')
            page.wait_for_function("document.querySelector('#stream').naturalWidth === 100")
            page.wait_for_function(live, timeout=20000)
            self.assertEqual(frames, list(range(12)))
            (evidence / f"{13:064x}").unlink()
            page.click('[data-seq="13"]')
            page.wait_for_function("document.querySelector('#stream').naturalWidth === 112")
            page.wait_for_function(live)
            browser.close()

    def test_all_console_routes_require_credentials(self) -> None:
        self.enable_auth()
        for path in ("/", "/api/state?poll=1", "/api/trend", "/api/command", "/live.jpg", "/stream.mjpg",
                     "/latest.png", "/api/frame/test", "/api/wentian/frame/" + "a"*32):
            with self.subTest(route=path):
                status, headers, body = self.request("GET", path)
                self.assertEqual(status, 401)
                self.assertEqual(headers["WWW-Authenticate"], 'Basic realm="VISTA Live Console", charset="UTF-8"')
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertEqual(body, b"")
        # A command must be rejected before it can reach the control store.
        self.assertEqual(self.request("POST", "/api/command", body='{"action":"stop"}')[0], 401)
        self.assertEqual(self.request("POST", "/api/wentian", body="{}")[0], 401)
        self.assertEqual(self.handler.state.controls.list(), [])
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
        self.assertEqual(json.loads(body)["status"], "waiting")
        self.assertEqual(self.request("POST", "/api/command", auth, "{}")[0], 400)

