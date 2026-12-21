import hashlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from scripts import live_view, wentian, wentian_files


class WentianTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, VISTA_PLAYBOOK_PATH="")
        env.start()
        self.addCleanup(env.stop)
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

    def test_procedure_followup_uses_current_console_documents(self):
        book = self.root.parent / "vista-watchdog-m3/PLAYBOOK.md"
        os.environ["VISTA_PLAYBOOK_PATH"] = str(book)
        book.parent.mkdir()
        book.write_text("进入副本先确认区域", encoding="utf-8")
        context = self.art / "context"
        context.mkdir()
        (context / "PLAYBOOK.md").write_text("旧攻略", encoding="utf-8")
        (context / "GUIDE.md").write_text("旧经验", encoding="utf-8")
        visible = self.root / "run/transport/visible"
        visible.mkdir(parents=True)
        (visible / "GUIDE.md").write_text("移动按钮是 이동", encoding="utf-8")
        (context / "WORKING.md").write_text("刚入场", encoding="utf-8")
        (visible / "private.txt").write_text("private")
        history = [dict(question="进入副本后为什么反复点小地图？", answer="无法判断。", clips=[])]

        def check(folder, work, prompt, progress=None):
            self.assertEqual((work / "PLAYBOOK.md").read_text(encoding="utf-8"), book.read_text(encoding="utf-8"))
            self.assertEqual((work / "GUIDE.md").read_text(encoding="utf-8"), "移动按钮是 이동")
            self.assertEqual((work / "WORKING.md").read_text(encoding="utf-8"), "刚入场")
            self.assertFalse((work / "private.txt").exists())
            self.assertIn("小地图", prompt)
            self.assertIn("PLAYBOOK.md", prompt)
            self.assertIn("GUIDE.md", prompt)
            self.assertIn("操作建议", prompt)
            self.assertNotIn("只分析当前云手机的历史运行情况", prompt)
            return json.dumps(dict(answer="先确认区域", evidence=[])), set()

        with patch.object(wentian, "ask_model", check):
            wentian.analyze(self.root, "为什么不确定？playbook 里有介绍。", history, 3600)
            book.write_text("新版流程", encoding="utf-8")
            result = wentian.analyze(self.root, "正确的操作流程是什么？", history, 3600)
        self.assertFalse(result["clips"])

    def test_skipped_tap_is_marked_in_analysis(self):
        events = self.art / "events.jsonl"
        rows = list(map(json.loads, events.read_text().splitlines()))
        rows[-1]["skipped"] = "stream recovered"
        events.write_text("\n".join(map(json.dumps, rows)))
        actions, *_ = wentian.collect(self.root, self.now-1, time.time())
        self.assertEqual(actions[0]["skipped"], "stream recovered")

    def test_manual_question_without_actions_and_explicit_clear(self):
        (self.art / "events.jsonl").write_text("")
        context = self.art / "context"
        context.mkdir()
        (context / "PLAYBOOK.md").write_text("确认区域", encoding="utf-8")

        def check(folder, work, prompt, progress=None):
            self.assertIn("0 次操作", prompt)
            self.assertEqual((work / "PLAYBOOK.md").read_text(encoding="utf-8"), "确认区域")
            self.assertFalse((work / "GUIDE.md").exists())
            return json.dumps(dict(answer="确认区域", evidence=[])), set()

        with patch.object(wentian, "ask_model", check):
            result = wentian.analyze(self.root, "副本怎么打？", [], 900)
        self.assertEqual(result["answer"], "确认区域")
        empty = self.root.parent / "vista-watchdog-m3/PLAYBOOK.md"
        empty.parent.mkdir()
        empty.write_text("")
        os.environ["VISTA_PLAYBOOK_PATH"] = str(empty)
        with tempfile.TemporaryDirectory() as work:
            self.assertFalse(wentian.stage_documents(wentian.device_roots(self.root), Path(work)))

    def test_only_read_images_are_cited_and_replay_is_integrity_checked(self):
        body = dict(answer="已点击", evidence=["../../fake", "f1.png", "f2.png"])
        with patch.object(wentian, "ask_model", return_value=(json.dumps(body), {"f2.png"})):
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

    def test_device_tree_includes_future_files_but_rejects_other_devices_and_links(self):
        base = self.root.parent
        old = base / "cloudphone-m3-other-20261211-110000"
        state = base / "vista-watchdog-m3"
        other = base / "vista-watchdog-m2"
        for path in (old, state, other, base / "cloudphone-m30-other-20261211-110000",
                     base / "cloudphone-m2-other-20261211-110000"):
            path.mkdir()
        secret = other / "PLAYBOOK.md"
        secret.write_text("unrelated")
        os.environ["VISTA_PLAYBOOK_PATH"] = str(secret)
        (base / "cloudphone-m3-linked-20261211-110000").symlink_to(other)
        (state / "linked").symlink_to(other)
        (state / "hard").hardlink_to(secret)
        roots = wentian.device_roots(self.root)
        self.assertEqual(set(roots), {"current", "state", old.name})
        with tempfile.TemporaryDirectory() as work:
            self.assertFalse(wentian.stage_documents(roots, Path(work)))
        for path in ("state/../vista-watchdog-m2/PLAYBOOK.md", str(secret), "state/linked/PLAYBOOK.md",
                     "state/hard", "m2/PLAYBOOK.md", "current/../../.env"):
            with self.subTest(path=path), self.assertRaises((ValueError, OSError)):
                wentian_files.lookup(roots, "read", path)
        for name, root in roots.items():
            (root / "future").mkdir()
            (root / "future/a.new").write_text("x"*50000+"新增", encoding="utf-8")
            self.assertIn("future/", wentian_files.lookup(roots, "list_files", name))
            path = name + "/future/a.new"
            self.assertEqual(wentian_files.lookup(roots, "read", path, 50000)["content"], "新增")
            self.assertEqual(wentian_files.lookup(roots, "grep", path, query="新增")["matches"][0][0], 50000)

    def test_worker_only_exposes_device_tools_and_checked_images(self):
        requests = []
        class Provider(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append(body)
                if len(requests) == 1:
                    calls = [("read", "current/future.dat"), ("read", "current/../vista-watchdog-m2/x"),
                             ("read_image", "report/f2.png")]
                    output = [dict(type="function_call", name=name, call_id=str(i),
                                   arguments=json.dumps(dict(path=path))) for i, (name, path) in enumerate(calls)]
                else:
                    answer = json.dumps(dict(answer="ok", evidence=["f1.png", "f2.png"]))
                    output = [dict(type="message", content=[dict(type="output_text", text=answer)])]
                self.send_response(200)
                self.end_headers()
                if len(requests) == 2:
                    for delta in ('{"answer":"o', 'k","evidence":["f2.png"]}'):
                        packet = dict(type="response.output_text.delta", delta=delta)
                        self.wfile.write(("data: " + json.dumps(packet) + "\n\n").encode())
                event = dict(type="response.completed", response=dict(output=output))
                self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())

        (self.root / "future.dat").write_text("future-data")
        server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        with patch.dict(os.environ, ARC3_CODEX_BASE_URL=f"http://127.0.0.1:{server.server_port}/v1",
                        ARC3_CODEX_BEARER_TOKEN="fixture"):
            drafts = []
            data = wentian.worker(self.root, "读新增文件和截图", [], 900, drafts.append)
        self.assertEqual(drafts, ["o", "ok"])
        self.assertTrue(requests[0]["stream"])
        self.assertEqual([c["phase"] for c in data["clips"]], ["after"])
        self.assertEqual({t["name"] for t in requests[0]["tools"]},
                         {"list_files", "read", "grep", "read_bytes", "read_image"})
        messages = requests[1]["input"]
        self.assertIn("future-data", messages[-4]["output"])
        self.assertIn("无法读取", messages[-3]["output"])
        self.assertTrue(messages[-1]["content"][-1]["image_url"].startswith("data:image/png"))

    def test_range(self):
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
        finish = threading.Event()
        def respond(folder, work, prompt, progress=None):
            prompts.append(prompt)
            if len(prompts) == 1:
                progress("正在核对 <script>")
                finish.wait(5)
            if (work / "PLAYBOOK.md").exists():
                return json.dumps(dict(answer="根据 PLAYBOOK.md，先核对区域。", evidence=[])), set()
            return json.dumps(dict(answer="画面已变化 <script>", evidence=["f2.png"])), {"f2.png"}
        with patch.object(wentian, "worker", wentian.analyze), patch.object(wentian, "ask_model", respond), sync_playwright() as pw:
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
            page.get_by_text("正在核对 <script>").wait_for()
            self.assertEqual(page.locator("#askMessages script, .citation").count(), 0)
            finish.set()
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
            (self.art / "events.jsonl").write_text("")
            (self.art / "context").mkdir(exist_ok=True)
            (self.art / "context/PLAYBOOK.md").write_text("先核对区域。", encoding="utf-8")
            page.get_by_role("button", name="按我的攻略，刚才应该怎么做？哪一步偏离了？").click()
            page.click("#askSend")
            page.get_by_text("根据 PLAYBOOK.md，先核对区域。").wait_for()
            self.assertEqual(page.locator(".citation").count(), 0)
            self.assertNotIn("本轮没有可核对", page.locator("#askMessages").inner_text())
            self.assertFalse(errors)
            browser.close()
