import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

from vista.benchmarks.cloudphone.environment import CloudPhoneBrowser


class RedfingerReconnectTests(unittest.TestCase):
    def setUp(self):
        self.env = object.__new__(CloudPhoneBrowser)
        self.env._page_url_match = None
        self.env._last_redfinger_reconnect = -float("inf")
        self.env._find_capture_target = Mock()
        self.env._wait = Mock()
        self.page = self.env._page = Mock(
            url="https://h5app.gc.com.cn/webapp/player-window?padId=123"
        )
        self.page.is_closed.return_value = False
        self.error = self.page.get_by_text.return_value.and_.return_value.first
        self.reconnect = self.page.get_by_role.return_value.and_.return_value.first

    def test_reconnect_requires_both_visible_controls(self):
        for error_visible, button_visible in (
            (False, False),
            (True, False),
            (False, True),
        ):
            with self.subTest(
                error_visible=error_visible, button_visible=button_visible
            ):
                self.error.is_visible.return_value = error_visible
                self.reconnect.is_visible.return_value = button_visible
                self.assertFalse(self.env._ensure_live_page())
                self.reconnect.click.assert_not_called()
                self.env._wait.assert_not_called()
                self.env._find_capture_target.assert_not_called()

        self.error.is_visible.return_value = True
        self.reconnect.is_visible.return_value = True
        self.assertTrue(self.env._ensure_live_page())
        self.page.get_by_text.assert_called_with("连接云手机异常")
        self.page.get_by_role.assert_called_with("button", name="尝试重连", exact=True)
        self.reconnect.click.assert_called_once()
        self.env._wait.assert_called_once()
        self.env._find_capture_target.assert_called_once()

    def test_reconnect_has_a_cooldown(self):
        self.error.is_visible.return_value = True
        self.reconnect.is_visible.return_value = True
        with patch(
            "vista.benchmarks.cloudphone.environment.time.monotonic",
            return_value=100,
        ) as now:
            self.assertTrue(self.env._ensure_live_page())
            now.return_value = 101
            self.assertFalse(self.env._ensure_live_page())
            self.reconnect.click.assert_called_once()
            now.return_value = 106
            self.assertTrue(self.env._ensure_live_page())
        self.assertEqual(self.reconnect.click.call_count, 2)

    def test_reconnect_ignores_other_pages(self):
        for url in (
            "https://h5app.gc.com.cn/webapp/player-window",
            "https://h5app.gc.com.cn/webapp/?padId=123",
            "https://example.com/webapp/player-window?padId=123",
        ):
            with self.subTest(url=url):
                self.page.url = url
                self.assertFalse(self.env._ensure_live_page())
        self.page.get_by_text.assert_not_called()
        self.reconnect.click.assert_not_called()


@unittest.skipUnless(
    os.getenv("VISTA_TEST_CHROME"), "requires a local Chromium executable"
)
class PlayerWindowTests(unittest.TestCase):
    def test_dashboard_and_game_capture_one_popup_concurrently(self):
        from playwright.sync_api import sync_playwright
        from scripts.live_view import LiveCapture
        from vista.benchmarks.cloudphone.environment import Frame

        with tempfile.TemporaryDirectory() as profile, sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                profile,
                executable_path=os.environ["VISTA_TEST_CHROME"],
                no_viewport=True,
                args=["--remote-debugging-port=0"],
            )
            page = context.pages[0]
            page.set_content(
                "<style>*{margin:0}canvas{margin-top:30px}</style>"
                "<canvas width=640 height=360></canvas>"
            )
            port = (Path(profile) / "DevToolsActivePort").read_text().splitlines()[0]
            url = f"http://127.0.0.1:{port}"
            before = page.evaluate("[innerWidth,innerHeight]")
            barrier = Barrier(2, timeout=10)

            def capture_dashboard():
                with sync_playwright() as driver:
                    viewer = driver.chromium.connect_over_cdp(url).contexts[0].pages[0]
                    cdp = viewer.context.new_cdp_session(viewer)
                    live = object.__new__(LiveCapture)
                    live.capture_target, live.capture_selector = "element", "canvas"
                    live.quality = 65
                    live._cached_info = None
                    live._cached_info_at = 0.0
                    for _ in range(12):
                        barrier.wait()
                        frame = Frame.from_bytes(live._capture_page(viewer, cdp))
                        self.assertEqual((frame.width, frame.height), (640, 360))

            env = CloudPhoneBrowser(
                url=None,
                cdp_url=url,
                capture_selector="canvas",
                settle_ms=0,
                input_mode="mouse",
            )
            try:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    viewer_done = pool.submit(capture_dashboard)
                    for _ in range(12):
                        barrier.wait()
                        frame = env.start().frames[0]
                        self.assertEqual((frame.width, frame.height), (640, 360))
                        self.assertEqual(
                            page.evaluate("[innerWidth,innerHeight]"), before
                        )
                    viewer_done.result()
            finally:
                env.close()
                context.close()

    def test_native_shrink_recovery_and_portrait_rotation(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                executable_path=os.environ["VISTA_TEST_CHROME"]
            )
            context = browser.new_context(no_viewport=True)
            page = context.new_page()
            context.route(
                "**/*",
                lambda route: route.fulfill(
                    content_type="text/html",
                    body="""<style>
                body {margin: 0} canvas {position: absolute; top: 30px;
                width: calc(100vw - 36px); height: calc(100vh - 30px)}
                </style><canvas></canvas>""",
                ),
            )
            page.goto("https://h5app.gc.com.cn/webapp/player-window")
            env = object.__new__(CloudPhoneBrowser)
            env._context = context
            env._page = page
            env.cdp_url = "attached"
            env._redfinger_pad_name = "fixture"
            env.viewport_width, env.viewport_height = 676, 390
            env._last_window_repair = -float("inf")
            env._capture_locator = page.locator("canvas")
            cdp = env._cdp_session = context.new_cdp_session(page)
            window_id = cdp.send("Browser.getWindowForTarget")["windowId"]

            def resize_content(width, height):
                bounds = cdp.send("Browser.getWindowBounds", {"windowId": window_id})[
                    "bounds"
                ]
                cw, ch = page.evaluate("[innerWidth, innerHeight]")
                cdp.send(
                    "Browser.setWindowBounds",
                    {
                        "windowId": window_id,
                        "bounds": {
                            "width": bounds["width"] + width - cw,
                            "height": bounds["height"] + height - ch,
                        },
                    },
                )
                page.wait_for_function(
                    "([w,h]) => innerWidth === w && innerHeight === h",
                    arg=[width, height],
                    timeout=3000,
                )

            resize_content(622, 360)
            self.assertEqual(env._capture_locator.bounding_box()["height"], 330)
            frame = env._capture_one()
            self.assertEqual((frame.width, frame.height), (640, 360))
            self.assertEqual(env._to_page_point(0, 0), (0, 30))
            resize_content(336, 565)
            frame = env._capture_one()
            self.assertEqual((frame.width, frame.height), (300, 535))
            self.assertEqual(env._to_page_point(150, 250), (150, 280))
            browser.close()
