import hashlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from scripts import live_view, wentian


class WentianTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "cloudphone-m3-codex-20261220-133224"
        self.art = self.root / "run/artifacts"
        (self.art / "evidence").mkdir(parents=True)
        self.now = time.time() - 3
        self.frames = []
        for color in ("red", "blue"):
            out = io.BytesIO()
            Image.new("RGB", (120, 70), color).save(out, "PNG")
            digest = hashlib.sha256(out.getvalue()).hexdigest()
            (self.art / "evidence" / digest).write_bytes(out.getvalue())
            self.frames.append([dict(kind="current", moment="decision-0001-frame-0",
                                     views=[dict(sha256=digest, mime_type="image/png")])])
        rows = [dict(event="evidence_event", observation=self.frames[0]),
                dict(event="tool_started", tool="tap", call_id="c", ts=self.now, arguments={"x": 10, "y": 40}),
                dict(event="tool_result", success=True, observation=self.frames[1], call_id="c"),
                dict(event="cloudphone_step", decision=2, changed=True, latency_s=3)]
        (self.art / "events.jsonl").write_text("\n".join(map(json.dumps, rows))+"\n")
        self.api = wentian.Wentian(self.root)

    def test_only_read_images_are_cited_and_replay_is_integrity_checked(self):
        body = dict(answer="已点击", evidence=["../../fake", "f1.png", "f2.png"])
        with patch.object(wentian, "ask_dsh", return_value=(json.dumps(body), {"f2.png"})):
            data = wentian.analyze(self.root, "分析", [], 900)
        self.assertEqual(len(data["clips"]), 1)
        self.assertEqual(data["clips"][0]["phase"], "after")
        pair = data["clips"][0]["pair"]
        self.assertEqual(set(pair), {"before", "after"})
        ref = data["frames"][pair["before"]]
        path = Path(ref["path"])
        self.assertEqual(wentian.read_frame(ref), path.read_bytes())
        path.write_bytes(b"replaced")
        with self.assertRaises(ValueError):
            wentian.read_frame(ref)
        self.assertFalse((self.root / "control").exists())

    def test_tool_receipts_and_range(self):
        lines = [dict(type="tool_call", tool="read_image", callId="c", input=dict(file_path="f1.png")),
                 dict(type="tool_result", callId="c", status="error"),
                 dict(type="final", text="answer")]
        self.assertEqual(wentian.decode_trace("\n".join(map(json.dumps, lines)), self.root), ("answer", set()))
        lines[1]["status"] = "completed"
        self.assertEqual(wentian.decode_trace("\n".join(map(json.dumps, lines)), self.root), ("answer", {"f1.png"}))
        self.assertFalse(wentian.collect(self.root, self.now+1, time.time())[0])

    def test_busy_isolation_and_timeout(self):
        gate = threading.Event()
        first, other = dict(session="1"*32), dict(session="2"*32)
        def respond(*args):
            gate.wait(3)
            raise TimeoutError()
        with patch.object(wentian, "worker", side_effect=respond):
            self.assertEqual(self.api.request(dict(first, question="一个问题"))[0], 200)
            self.assertEqual(self.api.request(dict(other, question="另一个问题"))[0], 429)
            self.assertEqual(self.api.request(other)[1], {"turns": []})
            gate.set()
            for _ in range(100):
                if not self.api.busy:
                    break
                time.sleep(.01)
            self.assertTrue(self.api.request(first)[1]["error"])
            self.assertFalse(self.api.busy)

    def test_scheduled_auditor_has_priority(self):
        log = self.root.parent / "vista-watchdog-m3/auditor.log"
        log.parent.mkdir()
        log.write_text("Reviewing " + self.root.name + "\n")
        self.assertTrue(wentian.reviewing(self.root))
        log.write_text("Reviewing " + self.root.name + "\nAudit complete\n")
        self.assertFalse(wentian.reviewing(self.root))

    @unittest.skipUnless(os.getenv("VISTA_TEST_CHROME"), "requires a local Chromium executable")
    def test_browser_evidence_and_follow_up(self):
        from playwright.sync_api import sync_playwright
        class H(live_view.Handler):
            live = None
            capture_mode = "artifacts"
        H.state = live_view.RunState(self.root, self.root / "control")
        server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}"
        prompts = []
        def respond(folder, work, prompt):
            prompts.append(prompt)
            return json.dumps(dict(answer="画面已变化 <script>", evidence=["f2.png"])), {"f2.png"}
        with patch.object(wentian, "worker", wentian.analyze), patch.object(wentian, "ask_dsh", respond), sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ["VISTA_TEST_CHROME"])
            page = browser.new_page()
            page.set_default_timeout(6000)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(url)
            self.assertEqual(page.request.post(url+"/api/wentian", data={}).status, 403)
            page.click("[data-tab=ask]")
            self.assertFalse(prompts)
            page.fill("#askInput", "刚才做了什么")
            page.click("#askSend")
            page.click(".citation")
            page.wait_for_function("$('proofImage').naturalWidth===120")
            after = page.locator("#proofImage").get_attribute("src")
            page.click("#proofBefore")
            self.assertNotEqual(page.locator("#proofImage").get_attribute("src"), after)
            page.click("#proofPlay")
            page.wait_for_function("src => $('proofImage').getAttribute('src') === src", arg=after)
            page.keyboard.press("Escape")
            page.reload()
            page.click("[data-tab=ask]")
            page.wait_for_selector(".citation")
            page.fill("#askInput", "为什么")
            page.click("#askSend")
            page.wait_for_function("document.querySelectorAll('.citation').length===2")
            self.assertIn("刚才做了什么", prompts[-1])
            self.assertEqual(page.locator("#askMessages script").count(), 0)
            page.set_viewport_size({"width":375,"height":820})
            self.assertTrue(page.evaluate("$('right').scrollWidth <= $('right').clientWidth"))
            page.click("#newChat")
            page.wait_for_selector("#askWelcome")
            self.assertEqual(page.request.get(url+after).status, 404)
            self.assertFalse(errors)
            browser.close()
