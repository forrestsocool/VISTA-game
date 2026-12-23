from __future__ import annotations

import base64
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from vista.benchmarks.cloudphone.environment import (
    BrowserStep,
    CloudPhoneBrowser,
    Frame,
    normalize_capture_frame,
)
from vista.benchmarks.cloudphone.profiles import system_prompt
from vista.benchmarks.cloudphone.session import CloudPhoneSession


def make_frame(width: int, height: int, *, color: str = "black") -> Frame:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return Frame.from_png(buffer.getvalue())


class FakeRuntime:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self._start = BrowserStep(
            (make_frame(640, 360),),
            {
                "url": "https://example.test/player",
                "title": "player",
                "done": False,
                "score_text": None,
            },
        )
        self._action = BrowserStep(
            (make_frame(1280, 720),),
            {
                "url": "https://example.test/player",
                "title": "player",
                "done": False,
                "score_text": None,
            },
        )

    def start(self) -> BrowserStep:
        return self._start

    def act(self, name: str, arguments: dict[str, object]) -> BrowserStep:
        return self._action

    def close(self) -> None:
        pass


class CaptureGeometryTests(unittest.TestCase):
    def test_attached_portrait_capture_maps_only_visible_pixels(self) -> None:
        env = object.__new__(CloudPhoneBrowser)
        env.cdp_url = "http://localhost:9222"
        env._redfinger_pad_name = None
        env._page = Mock()
        env._page.viewport_size = None
        env._page.evaluate.return_value = {"width": 300, "height": 535}
        env._cdp_session = Mock()
        env._cdp_session.send.return_value = {
            "data": base64.b64encode(make_frame(300, 535).png).decode()
        }
        env._capture_locator = Mock()
        env._capture_locator.bounding_box.return_value = {
            "x": -38, "y": -53, "width": 376, "height": 641,
        }
        frame = env._capture_one()
        self.assertEqual((frame.width, frame.height), (300, 535))
        self.assertEqual(env._to_page_point(150, 250), (150, 250))
        env._capture_locator.screenshot.assert_not_called()
        env._page.screenshot.assert_not_called()
        env._cdp_session.send.assert_called_once_with(
            "Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False}
        )

    def test_large_capture_is_normalized_to_the_model_budget(self) -> None:
        frame = normalize_capture_frame(make_frame(1280, 720))

        self.assertEqual((frame.width, frame.height), (640, 360))
        self.assertEqual(frame.mime_type, "image/png")

    def test_jpeg_capture_normalization(self) -> None:
        frame = normalize_capture_frame(make_frame(1280, 720), jpeg_quality=80)

        self.assertEqual((frame.width, frame.height), (640, 360))
        self.assertEqual(frame.mime_type, "image/jpeg")
        self.assertTrue(frame.png.startswith(b"\xff\xd8"))

    def test_webp_normalization_preserves_720p_with_larger_budget(self) -> None:
        frame = normalize_capture_frame(
            make_frame(1280, 720), image_format="webp", max_pixels=921600
        )

        self.assertEqual((frame.width, frame.height), (1280, 720))
        self.assertEqual(frame.mime_type, "image/webp")
        self.assertEqual(frame.png[:4], b"RIFF")
        self.assertEqual(frame.png[8:12], b"WEBP")
        self.assertEqual(Frame.from_bytes(frame.png), frame)

    def test_capture_format_environment_overrides_quality_based_default(self) -> None:
        original = make_frame(1280, 720)
        with patch.dict(os.environ, {
            "VISTA_CAPTURE_FORMAT": "png",
            "VISTA_CAPTURE_JPEG_QUALITY": "65",
            "VISTA_CAPTURE_MAX_PIXELS": "0",
        }):
            png = normalize_capture_frame(original)
            jpeg = normalize_capture_frame(original, image_format="jpeg")
        self.assertEqual((png.width, png.height, png.mime_type), (640, 360, "image/png"))
        self.assertEqual((jpeg.width, jpeg.height, jpeg.mime_type), (640, 360, "image/jpeg"))

    def test_native_frame_maps_to_the_css_box_and_falls_back_to_screenshot(self) -> None:
        env = object.__new__(CloudPhoneBrowser)
        env.cdp_url = "http://localhost:9222"
        env._redfinger_pad_name = None
        env._page = Mock(viewport_size={"width": 700, "height": 410})
        env._capture_locator = Mock()
        box = {"x": 25, "y": 30, "width": 640, "height": 360}
        env._capture_locator.bounding_box.return_value = box
        native = io.BytesIO()
        Image.new("RGB", (1280, 720)).save(native, format="WEBP", lossless=True)
        env._capture_locator.evaluate.return_value = (
            "data:image/webp;base64," + base64.b64encode(native.getvalue()).decode("ascii")
        )
        settings = {
            "VISTA_CAPTURE_FORMAT": "webp",
            "VISTA_CAPTURE_MAX_PIXELS": "921600",
            "VISTA_CAPTURE_NATIVE_VIDEO": "1",
            "VISTA_CAPTURE_JPEG_QUALITY": "65",
        }
        with patch.dict(os.environ, settings):
            frame = env._capture_one()
            self.assertEqual((frame.width, frame.height, frame.mime_type), (1280, 720, "image/webp"))
            self.assertEqual(env._last_capture_box, box)
            self.assertEqual(env._to_page_point(0, 0), (25, 30))
            self.assertEqual(env._to_page_point(960, 540), (505, 300))
            env._capture_locator.screenshot.assert_not_called()

            env._capture_locator.evaluate.side_effect = RuntimeError("tainted canvas")
            env._capture_locator.screenshot.return_value = make_frame(640, 360).png
            frame = env._capture_one()
            self.assertEqual((frame.width, frame.height, frame.mime_type), (640, 360, "image/webp"))
            self.assertEqual(env._to_page_point(480, 270), (505, 300))
            env._capture_locator.screenshot.assert_called_once_with()

    def test_saved_webp_is_sent_to_codex_and_available_to_inspect(self) -> None:
        from vista.backends.codex.runner import _image_input_from_path
        from vista.core.support import TaskContext

        runtime = FakeRuntime()
        frame = normalize_capture_frame(
            make_frame(1280, 720), image_format="webp", max_pixels=921600
        )
        runtime._start = BrowserStep((frame,), runtime._start.state)
        session = CloudPhoneSession(runtime, game_id="test", goal="test")
        context = TaskContext(session.task, "codex")
        with tempfile.TemporaryDirectory() as directory:
            context.bind(Mock(), Path(directory) / "context")
            [saved] = context._selected_images()
            self.assertEqual(saved.name, "turn_000000_frame_0.webp")
            self.assertEqual(saved.read_bytes(), frame.png)
            self.assertTrue(
                _image_input_from_path(saved)["url"].startswith("data:image/webp;base64,")
            )
            reply = next(tool for tool in context.tools if tool.spec.name == "inspect").handler(
                {
                    "question": "What is in the lower right?",
                    "views": [{
                        "event": 0,
                        "label": "HUD",
                        "region": {"x": 960, "y": 540, "width": 300, "height": 100},
                    }],
                }
            )
            self.assertTrue(reply.success, reply.event_text)

    def test_prompt_uses_the_latest_screenshot_dimensions(self) -> None:
        prompt = system_prompt(
            goal="test",
            max_decisions=0,
            viewport_width=640,
            viewport_height=360,
            input_mode="mouse",
        )

        self.assertIn("most recent screenshot", prompt)
        self.assertIn("can change", prompt)
        self.assertNotIn("The current capture is 640x360 pixels", prompt)

    def test_action_reports_capture_size_change(self) -> None:
        session = CloudPhoneSession(
            FakeRuntime(),
            game_id="test",
            goal="test",
            max_decisions=0,
            viewport=(640, 360),
            input_mode="mouse",
        )

        reply = session._act("wait", {"ms": 0})

        self.assertIn(
            "Capture size changed from 640x360 to 1280x720",
            reply.event_text or "",
        )
        self.assertNotIn("The decision budget is spent.", reply.event_text or "")

    def test_redfinger_disables_reload_tool(self) -> None:
        session = CloudPhoneSession(
            FakeRuntime(),
            game_id="redfinger",
            goal="test",
            url="https://h5app.gc.com.cn/webapp/player-window",
            max_decisions=0,
        )
        tool_names = [binding.spec.name for binding in session.tools]
        self.assertFalse(session.allow_reload)
        self.assertNotIn("reload", tool_names)

        generic = CloudPhoneSession(
            FakeRuntime(),
            game_id="generic",
            goal="test",
            url="https://example.test/player",
            max_decisions=0,
        )
        self.assertTrue(generic.allow_reload)
        self.assertIn("reload", [binding.spec.name for binding in generic.tools])

    def test_compact_thresholds_for_custom_provider_models(self) -> None:
        import os
        from unittest.mock import patch
        from vista.backends.codex.runner import resolve_compact_thresholds

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VISTA_AUTO_COMPACT_LIMIT", None)
            os.environ.pop("VISTA_MODEL_CONTEXT_WINDOW", None)
            thresholds = resolve_compact_thresholds("agent2api/deepseek-v4.1-flash")
            self.assertEqual(thresholds.model_context_window, 258_400)
            self.assertEqual(thresholds.normal_auto_compact_limit, 186_400)
            self.assertEqual(thresholds.checkpoint_auto_compact_limit, 226_400)

        with patch.dict(os.environ, {"VISTA_AUTO_COMPACT_LIMIT": "18000"}):
            override = resolve_compact_thresholds("agent2api/deepseek-v4.1-flash")
            self.assertEqual(override.normal_auto_compact_limit, 18_000)
            self.assertEqual(override.checkpoint_auto_compact_limit, 58_000)

    def test_play_loop_sends_new_screenshot_after_action(self) -> None:
        import tempfile
        from pathlib import Path
        from vista.backends.session import BackendResult
        from vista.benchmarks.cloudphone.profiles import make_experiment, make_profile
        from vista.benchmarks.cloudphone.run import play_loop
        from vista.core.runtime import TaskRuntime

        class TwoStepRuntime(FakeRuntime):
            def __init__(self) -> None:
                super().__init__()
                self.calls = 0

            def act(self, name: str, arguments: dict[str, object]) -> BrowserStep:
                self.calls += 1
                color = (self.calls * 40, 0, 0)
                buf = io.BytesIO()
                Image.new("RGB", (640, 360), color).save(buf, format="PNG")
                return BrowserStep(
                    (Frame.from_png(buf.getvalue()),),
                    {
                        "url": "https://example.test/player",
                        "title": "player",
                        "done": self.calls >= 2,
                        "score_text": None,
                    },
                )

        class FakeBackend:
            def __init__(self, runtime: TaskRuntime) -> None:
                self.runtime = runtime
                self.received_image_counts: list[int] = []
                self.efforts: list[str] = []

            def set_reasoning_effort(self, effort: str) -> None:
                self.efforts.append(effort)

            def run(self, task_input) -> BackendResult:
                self.received_image_counts.append(len(task_input.observation.observations))
                idx = len(self.received_image_counts)
                self.runtime.begin_turn(task_input)
                self.runtime.execute("tap", {"x": 100, "y": 100}, f"call-{idx}")
                self.runtime.acknowledge(f"call-{idx}")
                return BackendResult(0, "", "sess-1", "decision_complete")

        with tempfile.TemporaryDirectory() as tmp:
            session = CloudPhoneSession(
                TwoStepRuntime(),
                game_id="test",
                goal="test",
                max_decisions=5,
                viewport=(640, 360),
                input_mode="mouse",
            )
            profile = make_profile(goal="test", backend="codex", max_decisions=5)
            experiment = make_experiment(
                profile,
                backend="codex",
                model="agent2api/deepseek-v4.1-flash",
                effort="low",
                url="https://example.test/player",
                game_id="test",
                goal="test",
                viewport_width=640,
                viewport_height=360,
                input_mode="mouse",
                capture_mode="auto",
                capture_selector=None,
                max_decisions=5,
            )
            runtime = TaskRuntime(session, experiment, artifact_dir=Path(tmp) / "art")
            backend = FakeBackend(runtime)
            play_loop(session, runtime, backend)
            # BOTH turn 0 AND turn 1 (after tap) MUST receive the latest screenshot!
            self.assertEqual(backend.received_image_counts, [1, 1])

    def test_checkpoint_saved_triggers_immediate_interrupt(self) -> None:
        from vista.core.dispatcher import execution_from_response

        ok_exec = execution_from_response(
            {"ok": True, "metadata": {"checkpoint_saved": True, "guide_updated": True}}
        )
        self.assertTrue(ok_exec.success)
        self.assertTrue(ok_exec.interrupt_after)
        self.assertEqual(ok_exec.boundary_reason, "compact_checkpoint_saved")

        err_exec = execution_from_response(
            {"ok": False, "metadata": {"error": "Invalid checkpoint"}}
        )
        self.assertFalse(err_exec.success)
        self.assertFalse(err_exec.interrupt_after)
        self.assertIsNone(err_exec.boundary_reason)

    def test_ensure_live_page_reacquires_or_reopens_closed_tab(self) -> None:
        from vista.benchmarks.cloudphone.environment import CloudPhoneBrowser

        class FakePage:
            def __init__(self, url: str, closed: bool = False) -> None:
                self.url = url
                self._closed = closed
                self.gotos: list[str] = []

            def is_closed(self) -> bool:
                return self._closed

            def set_default_timeout(self, _ms: int) -> None:
                pass

            def on(self, _event: str, _fn: object) -> None:
                pass

            def goto(self, url: str, **_kwargs: object) -> None:
                self.url = url
                self.gotos.append(url)

            def wait_for_timeout(self, _ms: int) -> None:
                pass

        class FakeContext:
            def __init__(self, pages: list[FakePage]) -> None:
                self.pages = pages

            def new_page(self) -> FakePage:
                p = FakePage("about:blank")
                self.pages.append(p)
                return p

        env = object.__new__(CloudPhoneBrowser)
        env.url = None
        env.timeout_ms = 5000
        env.settle_ms = 500
        env.errors = []
        env._capture_locator = None
        env._owns_page = False
        env._page_url_match = None
        env._find_capture_target = lambda: None  # type: ignore[method-assign]

        dead = FakePage("https://h5app.gc.com.cn/webapp/player-window?x=1", closed=True)
        env._page = dead
        env._recovery_url = env._compute_recovery_url()
        self.assertEqual(env._recovery_url, "https://h5app.gc.com.cn/webapp/")

        # Case 1: another live tab exists -> reattach to it
        live = FakePage("https://h5app.gc.com.cn/webapp/player-window?x=2", closed=False)
        env._context = FakeContext([dead, live])
        self.assertTrue(env._ensure_live_page())
        self.assertIs(env._page, live)

        # Case 2: all tabs closed -> reopen recovery URL
        live._closed = True
        self.assertTrue(env._ensure_live_page())
        self.assertFalse(env._page.is_closed())
        self.assertEqual(env._page.url, "https://h5app.gc.com.cn/webapp/")

    def test_tap_sequence_executes_bounded_steps_with_delays(self) -> None:
        from vista.benchmarks.cloudphone.environment import CloudPhoneBrowser

        env = object.__new__(CloudPhoneBrowser)
        taps: list[tuple[int, int, int]] = []
        waits: list[int] = []
        env._tap = lambda x, y, dur=0: taps.append((x, y, dur))  # type: ignore[method-assign]
        env._wait = lambda ms: waits.append(ms)  # type: ignore[method-assign]

        env._apply_action(
            "tap_sequence",
            {
                "steps": [
                    {"x": 100, "y": 200, "delay_ms": 250},
                    {"x": 300, "y": 200},
                    {"x": 500, "y": 200, "delay_ms": 9999},
                ]
            },
        )
        self.assertEqual(taps, [(100, 200, 0), (300, 200, 0), (500, 200, 0)])
        self.assertEqual(len(waits), 2)
        self.assertTrue(180 <= waits[0] <= 320, waits)
        self.assertTrue(290 <= waits[1] <= 510, waits)
        env.input_allowed = lambda: not taps
        taps.clear()
        skipped = env._apply_action("tap_sequence", {"steps": [{"x": 1, "y": 1}, {"x": 2, "y": 2}]})
        self.assertEqual(skipped, "control changed during tap sequence")
        self.assertEqual(taps, [(1, 1, 0)])

        with self.assertRaises(ValueError):
            env._apply_action("tap_sequence", {"steps": [{"x": 1, "y": 1}]})

    def test_long_press_and_humanized_swipe_behavior(self) -> None:
        from vista.benchmarks.cloudphone.environment import CloudPhoneBrowser

        session = CloudPhoneSession(
            FakeRuntime(),
            game_id="humanized",
            goal="test",
            max_decisions=0,
        )
        tool_names = [binding.spec.name for binding in session.tools]
        self.assertIn("long_press", tool_names)
        self.assertIn("long_press_drag", tool_names)

        class FakeMouse:
            def __init__(self) -> None:
                self.events: list[tuple[str, float, float]] = []

            def move(self, x: float, y: float) -> None:
                self.events.append(("move", x, y))

            def down(self) -> None:
                self.events.append(("down", 0.0, 0.0))

            def up(self) -> None:
                self.events.append(("up", 0.0, 0.0))

            def click(self, x: float, y: float, delay: int = 0) -> None:
                self.events.append(("click", x, float(delay)))

        class FakePage:
            def __init__(self) -> None:
                self.mouse = FakeMouse()

        env = object.__new__(CloudPhoneBrowser)
        env.input_mode = "mouse"
        env._page = FakePage()
        env._last_capture_size = (640, 360)
        env._last_capture_box = {"x": 0.0, "y": 0.0, "width": 640.0, "height": 360.0}
        waits: list[float] = []
        env._wait = lambda ms: waits.append(float(ms))  # type: ignore[method-assign]

        # Normal tap gets natural human dwell (45..125ms) & bounded jitter
        env._apply_action("tap", {"x": 300, "y": 180})
        self.assertEqual(env._page.mouse.events[0][0], "click")
        self.assertTrue(297.0 <= env._page.mouse.events[0][1] <= 303.0)
        self.assertTrue(45.0 <= env._page.mouse.events[0][2] <= 125.0)

        # long_press holds ~900ms (±15%) with micro-drift moves between down & up
        env._page.mouse.events.clear()
        waits.clear()
        env._apply_action("long_press", {"x": 265, "y": 282, "duration_ms": 900})
        kinds = [ev[0] for ev in env._page.mouse.events]
        self.assertEqual(kinds[0], "move")
        self.assertEqual(kinds[1], "down")
        self.assertEqual(kinds[-1], "up")
        self.assertGreaterEqual(kinds.count("move"), 2)
        total_hold = sum(waits)
        self.assertTrue(750.0 <= total_hold <= 1050.0, total_hold)

        # Swipe follows curved path with non-zero steps and landing dwell
        env._page.mouse.events.clear()
        waits.clear()
        env._apply_action(
            "swipe",
            {"x1": 265, "y1": 282, "x2": 265, "y2": 335, "duration_ms": 320, "steps": 8},
        )
        kinds = [ev[0] for ev in env._page.mouse.events]
        self.assertEqual(kinds[0], "move")
        self.assertEqual(kinds[1], "down")
        self.assertEqual(kinds[-1], "up")
        self.assertGreaterEqual(kinds.count("move"), 7)
        self.assertGreater(sum(waits), 250.0)

        # long_press_drag holds at start before dragging smoothly to end
        env._page.mouse.events.clear()
        waits.clear()
        env._apply_action(
            "long_press_drag",
            {
                "x1": 265,
                "y1": 282,
                "x2": 265,
                "y2": 335,
                "hold_ms": 500,
                "duration_ms": 300,
                "steps": 8,
            },
        )
        kinds = [ev[0] for ev in env._page.mouse.events]
        self.assertEqual(kinds[0], "move")
        self.assertEqual(kinds[1], "down")
        self.assertEqual(kinds[-1], "up")
        self.assertGreaterEqual(kinds.count("move"), 8)
        self.assertGreater(sum(waits), 650.0)

    def test_handoff_discards_old_input_and_review(self) -> None:
        import tempfile
        import threading
        from unittest.mock import Mock
        from vista.benchmarks.cloudphone.liveness import handoff, set_paused
        from vista.benchmarks.cloudphone.auditor import ReviewGuard, ReviewSkipped

        runtime = FakeRuntime()
        session = CloudPhoneSession(runtime, game_id="test", goal="test", max_decisions=0)
        runtime.act = Mock(wraps=runtime.act)
        with tempfile.TemporaryDirectory() as tmp:
            control = Path(tmp) / "control"
            session.control_dir = control
            guard = ReviewGuard(Path(tmp), None, threading.Event(), Path(tmp)/"quota", generation="")
            set_paused(control, True, expected="")
            session._act("tap", {"x": 10, "y": 20})
            runtime.act.assert_not_called()
            set_paused(control, False, expected=handoff(control))
            with self.assertRaisesRegex(ReviewSkipped, "player handoff"):
                guard.check()
            session._act("tap", {"x": 10, "y": 20})
            runtime.act.assert_called_once_with("wait", {"ms": 250})
            set_paused(control, False, expected=handoff(control))
            session._act("tap", {"x": 10, "y": 20})
            runtime.act.assert_called_with("tap", {"x": 10, "y": 20})
            from vista.benchmarks.cloudphone.liveness import manual_handoff, set_manual_paused
            runtime.act.reset_mock()
            set_manual_paused(control, True, expected="")
            session._act("tap", {"x": 10, "y": 20})
            runtime.act.assert_not_called()
            set_manual_paused(control, False, expected=manual_handoff(control))
            session._act("tap", {"x": 10, "y": 20})
            runtime.act.assert_called_once_with("wait", {"ms": 250})

    def test_no_change_streak_emits_universal_highlight_diagnostic(self) -> None:
        class StaticRuntime(FakeRuntime):
            def __init__(self) -> None:
                super().__init__()
                self._action = self._start

        session = CloudPhoneSession(
            StaticRuntime(),
            game_id="stuck-test",
            goal="test",
            max_decisions=0,
        )
        r1 = session._act("tap", {"x": 100, "y": 100})
        r2 = session._act("tap", {"x": 100, "y": 100})
        r3 = session._act("tap", {"x": 100, "y": 100})
        self.assertNotIn("Screen unchanged", r1.event_text or "")
        self.assertNotIn("Screen unchanged", r2.event_text or "")
        self.assertIn("Screen unchanged for 3 consecutive actions", r3.event_text or "")
        self.assertIn("highlighted target", r3.event_text or "")

    def test_seed_guide_path_persists_and_mirrors_updates(self) -> None:
        import os
        import tempfile
        from pathlib import Path
        from vista.core.dispatcher import GameToolDispatcher

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seed = root / "persistent" / "GUIDE.md"
            seed.parent.mkdir(parents=True, exist_ok=True)
            seed.write_text("# Seeded Guide\nCurrency table\n", encoding="utf-8")
            run_guide = root / "run_guide.md"
            run_working = root / "run_working.md"

            prev = os.environ.get("VISTA_SEED_GUIDE_PATH")
            os.environ["VISTA_SEED_GUIDE_PATH"] = str(seed)
            try:
                disp = GameToolDispatcher(
                    controller=object(),
                    guide_path=run_guide,
                    working_path=run_working,
                )
                res = disp._write_guide({"content": "# Updated Guide\nNew town unlocked"})
                self.assertTrue(res.success)
                self.assertIn("New town unlocked", run_guide.read_text(encoding="utf-8"))
                self.assertIn("New town unlocked", seed.read_text(encoding="utf-8"))
            finally:
                if prev is None:
                    os.environ.pop("VISTA_SEED_GUIDE_PATH", None)
                else:
                    os.environ["VISTA_SEED_GUIDE_PATH"] = prev

    def test_adaptive_inspect_cooldown_unlocks_when_stuck(self) -> None:
        from types import SimpleNamespace
        from vista.core.contracts import ObservationBundle, PublicTask
        from vista.core.support import TaskContext

        task = PublicTask(
            task_id="cloudphone/test",
            objective="test",
            observation=ObservationBundle(),
        )
        ctx = TaskContext(task, "codex")
        session = SimpleNamespace(no_change_streak=0)
        ctx.runtime = SimpleNamespace(session=session)  # type: ignore[assignment]
        ctx._records = {0: {}}
        self.assertTrue(ctx.inspection_allowed())

        # Record inspection at event 0 -> blocked for smooth actions 1..4
        ctx.note_inspection()
        for i in range(1, 5):
            ctx._records[i] = {}
            self.assertFalse(ctx.inspection_allowed(), f"should block smooth step {i}")
            self.assertEqual(ctx.inspection_cooldown_remaining(), 5 - i)

        # Stuck (no_change_streak >= 1) unlocks inspect immediately even during cooldown
        session.no_change_streak = 1
        self.assertTrue(ctx.inspection_allowed())
        self.assertEqual(ctx.inspection_cooldown_remaining(), 0)

        # Back to smooth at event 5 -> allowed again
        session.no_change_streak = 0
        ctx._records[5] = {}
        self.assertTrue(ctx.inspection_allowed())

    def test_checkpoint_prompt_nudges_null_guide_and_concise_working(self) -> None:
        from vista.benchmarks.cloudphone.profiles import make_profile

        profile = make_profile(goal="test", backend="codex")
        self.assertIn("guide=null", profile.prompts.checkpoint)
        self.assertIn("working_memory concise", profile.prompts.checkpoint)


if __name__ == "__main__":
    unittest.main()
