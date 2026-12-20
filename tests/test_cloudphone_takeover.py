import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from vista.benchmarks.cloudphone.liveness import AUTO_PAUSE, handoff, set_paused
from vista.benchmarks.cloudphone.takeover import TakeoverMonitor, player_page


class TakeoverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.monitor = TakeoverMonitor(self.directory, "123")

    def test_explicit_takeover_pauses_immediately_and_rechecks_every_five_minutes(self):
        self.monitor.observe("", "busy", 0)
        token = handoff(self.directory)
        self.assertTrue(token.startswith(AUTO_PAUSE))
        for second, due in [(0, False), (299, False), (300, True), (599, False), (600, True)]:
            self.assertEqual(self.monitor.check_due(token, second), due)
        self.assertFalse(set_paused(self.directory, False, expected=token))
        self.assertTrue(handoff(self.directory).startswith("running"))

    def test_old_manual_hold_recovers_after_restart(self):
        token = "paused1"
        (self.directory / "handoff").write_text(token)
        self.assertTrue(self.monitor.check_due(token, 0))
        self.monitor.confirm_stream = Mock(return_value=True)
        page = Mock()
        page.evaluate.side_effect = [1, "busy", 2, 3]
        with patch.object(self.monitor, "probe", return_value=True), patch(
            "vista.benchmarks.cloudphone.takeover.player_page", return_value=page
        ):
            self.monitor.recover(Mock(), token)
            self.assertEqual(handoff(self.directory), token)
            self.monitor.recover(Mock(), token)
            self.assertTrue(handoff(self.directory).startswith("running"))

    def test_frozen_video_pauses(self):
        for now in (0, 1, 16):
            self.monitor.observe("", 2.5, now)
        self.assertTrue(handoff(self.directory).startswith(AUTO_PAUSE))

    def test_player_alone_does_not_resume_until_console_has_frames(self):
        self.monitor.observe("", "busy", 0)
        token = handoff(self.directory)
        self.monitor.confirm_stream = Mock(side_effect=[False, True])
        page = Mock()
        page.evaluate.side_effect = [1, 2]
        with patch.object(self.monitor, "probe", return_value=True), patch(
            "vista.benchmarks.cloudphone.takeover.player_page", return_value=page
        ):
            self.monitor.recover(Mock(), token)
            self.assertEqual(handoff(self.directory), token)
            self.monitor.recover(Mock(), token)
            self.assertTrue(handoff(self.directory).startswith("running"))

    def test_short_video_loss_is_tolerated(self):
        for now, sample in [(1, None), (12, 1.2), (13, None), (27, None)]:
            self.monitor.observe("", sample, now)
        self.assertEqual(handoff(self.directory), "")
        self.monitor.observe("", None, 28)
        self.assertTrue(handoff(self.directory).startswith(AUTO_PAUSE))

    def test_recovery_requires_continuous_playback_on_the_right_pad(self):
        other = Mock(url="https://h5app.gc.com.cn/webapp/player-window?padId=1234")
        target = Mock(url="https://h5app.gc.com.cn/webapp/player-window?padId=123")
        other.is_closed.return_value = target.is_closed.return_value = False
        context = Mock(pages=[other, target])
        self.assertIs(player_page(context, "123"), target)
        self.monitor.observe("", "busy", 0)
        token = handoff(self.directory)
        for samples, expected in [([0, 1, 2, "busy"], False), ([1] * 60, False), (range(16), True)]:
            with patch("vista.benchmarks.cloudphone.takeover.video_time", side_effect=samples):
                self.assertEqual(self.monitor.probe(context, token), expected)

    def test_cancel_probe_on_newer_hold(self):
        self.monitor.observe("", "busy", 0)
        token = handoff(self.directory)
        set_paused(self.directory, False, expected=token)
        set_paused(self.directory, True, expected=handoff(self.directory))
        self.assertTrue(set_paused(self.directory, False, expected=token))
        with patch.object(self.monitor, "open_if_available") as launch:
            self.assertFalse(self.monitor.probe(Mock(), token))
            launch.assert_not_called()

    @unittest.skipUnless(os.getenv("VISTA_TEST_CHROME"), "requires a local Chromium executable")
    @patch("vista.benchmarks.cloudphone.takeover.CHECK_SECONDS", 2)
    @patch("vista.benchmarks.cloudphone.takeover.STABLE_SECONDS", 2)
    def test_monitor_without_dashboard_viewer(self):
        from playwright.sync_api import sync_playwright
        from scripts.live_view import LiveCapture

        base = "https://h5app.gc.com.cn/webapp/"
        player = base + "player-window?padId=123"
        listing = f"""<div class="daily-notice-modal" style="position:fixed;inset:0;z-index:10">
            <button class="close-btn" onclick="this.parentElement.remove()">关闭公告</button></div>
            <div class="pad-item item"><span class="pad-name">m3</span>
            <button class="func" onclick="document.querySelector('#start').hidden=false">Menu</button>
            </div><button hidden id="start" onclick="window.open('{player}')">开始控制</button>"""
        video = """<video muted autoplay></video><script>
            const canvas = document.createElement('canvas');
            document.querySelector('video').srcObject = canvas.captureStream(15);
            setInterval(() => canvas.getContext('2d').fillRect(0,0,20,20), 60);
        </script>"""
        with sync_playwright() as pw:
            profile = self.directory / "profile"
            context = pw.chromium.launch_persistent_context(
                profile, executable_path=os.environ["VISTA_TEST_CHROME"],
                args=["--remote-debugging-port=0"],
            )
            port = (profile / "DevToolsActivePort").read_text().splitlines()[0]
            context.route("**/*", lambda route: route.fulfill(
                content_type="text/html; charset=utf-8",
                body=listing if route.request.url == base else video,
            ))
            web = context.pages[0]
            web.goto(base)
            old = context.new_page()
            old.goto(player)
            old.set_content("云手机被其他客户端控制")
            url = f"http://127.0.0.1:{port}"
            live = LiveCapture(url, page_url_match="padId=123", fps=5)
            self.monitor.confirm_stream = live.confirm_stream
            worker = threading.Thread(target=self.monitor.run, args=(url,))
            worker.start()
            try:
                for prefix in (AUTO_PAUSE, "running"):
                    end = time.monotonic() + 15
                    while not handoff(self.directory).startswith(prefix):
                        self.assertLess(time.monotonic(), end, prefix)
                        web.wait_for_timeout(100)
                    if prefix == AUTO_PAUSE:
                        old.close()
                self.assertIsNotNone(player_page(context, "123"))
                self.assertTrue(live.status()["has_frame"])
                previous = live.status()["stream_id"]
                set_paused(self.directory, True, expected=handoff(self.directory))
                player_page(context, "123").close()
                end = time.monotonic() + 20
                while live.status()["stream_id"] == previous:
                    self.assertLess(time.monotonic(), end)
                    web.wait_for_timeout(100)
                web.wait_for_timeout(4000)
                self.assertTrue(live.status()["has_frame"])
                self.assertTrue(handoff(self.directory).startswith("running"))
            finally:
                self.monitor.stopped.set()
                live.stop()
                live._thread.join(5)
                worker.join(5)
                context.close()
