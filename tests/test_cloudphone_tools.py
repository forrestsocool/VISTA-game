"""Exercise cloud-phone tools through their model-facing dispatcher."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from jsonschema import Draft202012Validator
from PIL import Image, ImageDraw

from tests.test_cloudphone_capture_geometry import FakeRuntime, make_frame
from vista.backends.binding import tool_interface
from vista.benchmarks.cloudphone.environment import BrowserStep, CloudPhoneBrowser, Frame
from vista.benchmarks.cloudphone.layouts import LAYOUTS, HudLayout
from vista.benchmarks.cloudphone.profiles import make_profile
from vista.benchmarks.cloudphone.session import CloudPhoneSession
from vista.core.contracts import EvidenceKind, Observation, ObservationBundle, Visual
from vista.core.dispatcher import GameToolDispatcher
from vista.core.profiles import Experiment, Phase
from vista.core.runtime import TaskRuntime


M2_CALLS = (
    '{"views":[{"event":61,"label":"cost","region":{"x":1080,"y":430,"width":180,"height":40},"question":"What does 需消耗 171 refer to?"}],"question":"What is the currency icon next to 需消耗 171?"}',
    '{"question":"Is there a thumbs-up button anywhere?","views":[{"event":73,"label":"page","question":"Locate button"}]}',
    '{"question":"What is the activity progress bar fill?","views":[{"event":249,"label":"activity_bar","region":{"x":360,"y":550,"width":650,"height":110}}]}',
    '{"question":"Activity bar fill and chest claim states?","views":[{"event":249,"moment":0,"label":"bar","region":{"x":360,"y":550,"height":110,"width":650}}]}',
    '{"question":"Is there an interaction icon near the tree?","views":[{"event":270,"label":"tree area","region":{"x":560,"y":280,"width":300,"height":260}}]}',
    '{"question":"What UI icons/text are visible?","views":[{"event":309,"label":"bottom-left","region":{"x":0,"y":540,"width":400,"height":180}},{"event":309,"label":"center","region":{"x":500,"y":300,"width":400,"height":200}}]}',
)


class CloudPhoneToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, {"VISTA_INSPECTION_COOLDOWN": "5"}))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.browser = FakeRuntime()
        small = make_frame(512, 288)
        self.browser._start = BrowserStep((small,), self.browser._start.state)
        self.browser._action = self.browser._start
        self.session = CloudPhoneSession(self.browser, game_id="test", goal="test")
        experiment = Experiment(
            "Cloud phone", "test", "test", make_profile(goal="test"),
            "codex", "test", "low", {}, {}, "test",
        )
        self.runtime = TaskRuntime(
            self.session, experiment, artifact_dir=self.root / "artifacts"
        )
        self.addCleanup(self.runtime.close)
        self.dispatcher = tool_interface(self.runtime, "codex").executor
        self.call_number = 0

    def execute(self, tool: str, args: object):
        self.call_number += 1
        self.runtime.acknowledge()
        if self.runtime.boundary:
            self.runtime.begin_turn(self.runtime.prepare_input(Phase.STEP))
        return self.dispatcher.execute(tool, args, str(self.call_number))

    @patch.dict(os.environ, {"VISTA_RECHECK_TARGET": "1"})
    def test_unseen_game_rechecks_unchanged_control_and_resets_after_inspection(self):
        self.session.game_id = "unknown"
        self.assertTrue(self.tap(100).success)
        self.assertTrue(self.tap(100).success)
        self.assertFalse(self.tap(100).success)
        self.assertTrue(self.tap(220).success)
        self.assertTrue(self.tap(220).success)
        self.session.before_tool("inspect")
        self.assertTrue(self.tap(220).success)

    def test_panel_flipping_warns_without_blocking_at_multiple_sizes(self):
        for w, h in ((512, 288), (1280, 720), (360, 640)):
            closed = BrowserStep((make_frame(w, h),), {})
            opened = BrowserStep((make_frame(w, h, color="white"),), {})
            self.browser._start = closed
            session = CloudPhoneSession(self.browser, game_id="unseen", goal="Gather ore")
            for n, frame in enumerate([opened, closed, opened, closed]):
                self.browser._action = frame
                result = session._act("tap", {"x": w-25+n, "y": 20})
                self.assertTrue(result.success)
                self.assertEqual("alternating" in result.text, n == 3)

    def test_sensors_are_optional_and_never_selected_by_game_id(self):
        bare = CloudPhoneSession(self.browser, game_id="redfinger-m2", goal="test")
        self.assertEqual(bare.hud, {})
        self.assertFalse(bare._guard("key", {"key": "Back"}))
        custom = HudLayout(reader=lambda frame: {"ore": 10})
        sensor = CloudPhoneSession(self.browser, game_id="other", goal="test", layout=custom)
        self.assertEqual(sensor.hud, {"ore": 10})
        self.assertTrue(sensor._act("wait", {"ms": 100}).success)
        self.assertEqual(sensor.private[-1]["state"]["hud"], {"ore": 10})

    @patch.dict(os.environ, {"VISTA_RECHECK_TARGET": "1"})
    def test_m2_blocks_exit_and_repeated_blind_tap_but_allows_new_target(self):
        self.session.layout = LAYOUTS["legacy-m2"]
        with patch.object(self.browser, "act", wraps=self.browser.act) as act:
            self.assertFalse(self.execute("key", {"key": "Escape"}).success)
            for _ in range(2):
                self.assertTrue(self.execute("tap", {"x": 42, "y": 208}).success)
            self.assertFalse(self.execute("tap", {"x": 44, "y": 210}).success)
            self.assertTrue(self.execute("tap", {"x": 151, "y": 200}).success)
            self.assertEqual([c.args[0] for c in act.call_args_list], ["wait", "tap", "tap", "wait", "tap"])

    def test_paid_roll_requires_matching_screen_and_price_and_only_blocks_purchase(self):
        # Synthetic binary grids replace live frames. Replay both actual tap locations.
        for game, x, y, title, price in (
            ("redfinger-m2", 905, 578, ((594, 104, 683, 139), 0xffffc3e7c3c383d7c3d781d1ffffffff),
             ((838, 558, 995, 595), 0x0000200070fef0887028600060011f0f)),
            ("redfinger-m3", 1140, 681, ((1124, 21, 1190, 61), 0x000002043e741e342e7c1a041e040000),
             ((882, 665, 985, 694), 0x000038003aac7bbe7bbe7bbe70400000)),
        ):
            image = Image.new("L", (1280, 720))
            point = {"x": x, "y": y}
            close = {"x": 1066, "y": 97}
            self.session.layout = LAYOUTS[game.replace("redfinger", "legacy")]
            for box, bits in (price, title):
                tile = Image.frombytes("1", (16, 8), bits.to_bytes(16, "big"))
                image.paste(tile.resize((box[2]-box[0], box[3]-box[1])), box)
                buf = io.BytesIO()
                image.save(buf, format="PNG")
                self.session._last_frame_png = buf.getvalue()
                if box == price[0]:
                    self.assertFalse(self.session._guard("tap", point))
            self.assertFalse(self.session._guard("tap", close))
            self.assertTrue(self.session._guard("tap_sequence", {"steps": [close, point]}))
            self.assertTrue(self.session._guard("long_press", point))
            with patch.object(self.browser, "act", wraps=self.browser.act) as act:
                self.assertFalse(self.execute("tap", point).success)
                act.assert_called_once_with("wait", {"ms": 250})
            self.assertTrue(self.execute("tap", point).success)

    def test_m2_back_only_once_for_persistent_input_bar_with_fresh_confirmation(self):
        image = Image.new("RGB", (1280, 720))
        ImageDraw.Draw(image).rectangle((101, 626, 1178, 708), "white", "#f39a23", 4)
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        bar = BrowserStep((Frame.from_png(buf.getvalue()),), {})
        plain = BrowserStep((make_frame(1280, 720),), {})
        self.session.layout = LAYOUTS["legacy-m2"]
        with patch.object(self.browser, "act", side_effect=[
            bar, bar, plain, bar, bar, bar, bar, bar, bar,
        ]) as act:
            self.execute("wait", {})
            self.execute("wait", {})
            self.assertFalse(self.execute("key", {"key": "Back"}).success)  # gone at recheck
            for _ in range(3):
                self.execute("wait", {})
            self.assertTrue(self.execute("key", {"key": "Escape"}).success)
            self.assertFalse(self.execute("key", {"key": "Back"}).success)
            self.assertEqual([c.args for c in act.call_args_list if c.args[0] == "key"],
                             [("key", {"key": "Escape"})])

    def test_m2_inspect_calls_validate_and_render_archived_frames(self) -> None:
        frame = make_frame(1280, 720)
        archived_events = {61, 73, 249, 270, 309}
        for event in range(1, max(archived_events) + 1):
            bundle = ObservationBundle()
            if event in archived_events:
                observations = []
                for index in range(2 if event == 249 else 1):
                    moment = f"m2-{event}-{index}"
                    visual = Visual("screen", moment, frame.png, frame.width, frame.height)
                    observations.append(
                        Observation(moment, (visual,), EvidenceKind.HISTORICAL)
                    )
                bundle = ObservationBundle(tuple(observations))
            self.assertEqual(self.runtime.context.record_event(bundle), event)
        self.runtime.context._inspection_cooldown = 0
        schema = next(
            tool["inputSchema"] for tool in self.runtime.tools() if tool["name"] == "inspect"
        )
        validator = Draft202012Validator(schema)
        for call in M2_CALLS:
            payload = json.loads(call)
            with self.subTest(payload=payload):
                self.assertEqual(
                    [error.json_path for error in validator.iter_errors(payload)], []
                )
                result = self.execute("inspect", payload)
                self.assertTrue(result.success, result.text)
                self.assertEqual(len(result.images), len(payload["views"]))
                for request, rendered in zip(
                    payload["views"], json.loads(result.text)["views"], strict=True
                ):
                    self.assertEqual(rendered["event"], request["event"])
                    self.assertEqual(rendered["label"], request["label"])
                    expected_moment = request.get("moment", int(request["event"] == 249))
                    self.assertEqual(rendered["moment"], expected_moment)
                    self.assertEqual(
                        rendered["region"],
                        request.get("region", {"x": 0, "y": 0, "width": 1280, "height": 720}),
                    )

    def test_schema_error_identifies_field_without_echoing_values_or_keys(self) -> None:
        view = {"event": 0, "label": "test"}
        region = {"x": 0, "y": 0, "width": 0, "height": 1}
        cases = (
            ([], "arguments: must be an object"),
            ({"question": "test"}, "views: is required"),
            ({"question": "test", "views": [view | {"region": region}]},
             "views[0].region.width: must be at least 1"),
            ({"question": "test", "views": [view | {"event": "private-token"}]},
             "views[0].event: must be an integer"),
            ({"question": "test", "views": [view | {"private-token": True}]},
             "views[0]: contains unexpected fields"),
        )
        for payload, expected in cases:
            with self.subTest(expected=expected):
                result = self.execute("inspect", payload)
                self.assertFalse(result.success)
                self.assertEqual(result.text, f"Invalid tool arguments ({expected}).")
        self.assertEqual(self.runtime.context.inspection_count, 0)

    def test_inspect_cooldown_still_allows_validation_feedback(self) -> None:
        request = {"question": "test", "views": [{"event": 0, "label": "test"}]}
        self.assertTrue(self.execute("inspect", request).success)
        self.assertIn("cooldown", self.execute("inspect", request).text)
        invalid = self.execute("inspect", {"question": "test"})
        self.assertEqual(invalid.text, "Invalid tool arguments (views: is required).")
        self.assertEqual(self.runtime.context.inspection_count, 1)
        self.assertTrue(self.tap(100).success)
        self.assertTrue(self.execute("inspect", request).success)

    def test_crop_bounds_use_the_selected_frame(self) -> None:
        result = self.execute("inspect", {
            "question": "test",
            "views": [{"event": 0, "label": "test",
                       "region": {"x": 500, "y": 0, "width": 13, "height": 1}}],
        })
        self.assertFalse(result.success)
        self.assertIn("views[0].region", result.text)
        self.assertIn("512x288", result.text)
        self.assertEqual(result.images, ())

    def test_thin_crop_on_a_larger_frame_keeps_a_nonzero_height(self) -> None:
        self.browser._action = BrowserStep(
            (make_frame(1280, 720),), self.browser._start.state
        )
        self.assertTrue(self.tap(100).success)
        event = self.runtime.context.public_events[-1]["event"]
        result = self.execute("inspect", {
            "question": "test",
            "views": [{"event": event, "label": "test",
                       "region": {"x": 0, "y": 719, "width": 1280, "height": 1}}],
        })
        self.assertTrue(result.success, result.text)
        [view] = json.loads(result.text)["views"]
        self.assertEqual(view["image_size"], {"width": 512, "height": 1})

    def test_legacy_dispatcher_reports_inspect_schema_error(self) -> None:
        controller = Mock(
            compact_checkpoint_marker=None, compact_restore_marker=None,
            retry_boundary_pending=False, display_size=512,
        )
        dispatcher = GameToolDispatcher(
            controller=controller, guide_path=self.root / "GUIDE.md",
            working_path=self.root / "WORKING.md",
        )
        result = dispatcher.execute("inspect", {
            "question": "test", "views": [{"turn": 0, "label": "test", "frame": -1}],
        }, "legacy")
        self.assertFalse(result.success)
        self.assertEqual(
            result.text, "Invalid tool arguments (views[0].frame: must be at least 0)."
        )
        controller.handle.assert_not_called()

    def tap(self, x: int, y: int = 100):
        return self.execute("tap", {"x": x, "y": y})

    def test_changed_target_is_refreshed_before_input_and_retry_uses_new_frame(self):
        env = object.__new__(CloudPhoneBrowser)
        env._ensure_live_page = Mock(return_value=False)
        env._state = Mock(return_value={})
        env._apply_action = Mock()
        env._wait = Mock()
        env.settle_ms = 0
        env.frame_count = 1
        black, white = make_frame(512, 288), make_frame(512, 288, color="white")
        env._capture_one = Mock(side_effect=[black, white, white, white])
        with patch.dict(os.environ, {"VISTA_RECHECK_TARGET": "1"}):
            env._start()
            args = {"x": 274, "y": 242}
            refreshed = env._act("tap", args)
            env._apply_action.assert_not_called()
            self.assertEqual(refreshed.frames, (white,))
            self.browser._action = refreshed
            result = self.tap(274, 242)
            self.assertFalse(result.success)
            self.assertIn("NOT executed", result.text)
            self.assertTrue(result.images)
            self.assertEqual(self.session.no_change_streak, 0)
            env._act("tap", args)
            env._apply_action.assert_called_once_with("tap", args)

    def test_repeat_warning_survives_animation_and_intervening_actions(self):
        for x, color in [(480, "white"), (230, "black"), (475, "white"), (485, "black")]:
            self.browser._action = BrowserStep((make_frame(512, 288, color=color),), {})
            result = self.tap(x)
        self.assertIn("Repeated target", result.text)

    def test_tap_after_swipe_checks_the_row_even_when_the_button_is_identical(self):
        def row_frame(color):
            image = Image.new("RGB", (1280, 720), "white")
            draw = ImageDraw.Draw(image)
            draw.rectangle((750, 425, 965, 545), fill=color)
            draw.rectangle((1000, 465, 1090, 510), fill="green")
            stream = io.BytesIO()
            image.save(stream, format="PNG")
            return Frame.from_png(stream.getvalue())

        first, second = row_frame("gray"), row_frame("black")
        env = object.__new__(CloudPhoneBrowser)
        env._ensure_live_page = Mock(return_value=False)
        env._state = Mock(return_value={})
        env._apply_action = Mock()
        env._wait = Mock()
        env.settle_ms = 500
        env.frame_count = 1
        env._capture_one = Mock(side_effect=[first, first, first, second, second, second])
        with patch.dict(os.environ, {"VISTA_RECHECK_TARGET": "1"}):
            env._start()
            env._act("swipe", {"x1": 600, "x2": 600, "y1": 480, "y2": 280})
            result = env._act("tap", {"x": 1050, "y": 490})
            self.assertEqual(env._apply_action.call_count, 1)
            self.assertEqual(result.frames, (second,))
            env._act("tap", {"x": 1050, "y": 490})
            self.assertEqual(env._apply_action.call_count, 2)

    def test_reconnect_is_never_reported_as_successful_input(self):
        env = object.__new__(CloudPhoneBrowser)
        env._ensure_live_page = Mock(return_value=True)
        env._state = Mock(return_value={})
        env._apply_action = Mock()
        env._capture_frames = Mock(return_value=self.browser._start.frames)
        self.browser._action = env._act("tap", {"x": 100, "y": 100})
        result = self.tap(100)
        env._apply_action.assert_not_called()
        self.assertFalse(result.success)
        self.assertIn("stream recovered", result.text)

    def test_guarded_sequence_cannot_click_across_panels_blindly(self):
        env = object.__new__(CloudPhoneBrowser)
        env._ensure_live_page = Mock(return_value=False)
        env._state = Mock(return_value={})
        env._apply_action = Mock()
        env._capture_frames = Mock(return_value=self.browser._start.frames)
        env._shown_frame = self.browser._start.frames[0]
        env._after_swipe = False
        env._capture_one = Mock(return_value=env._shown_frame)
        env._wait = Mock()
        env.settle_ms = 0
        with patch.dict(os.environ, {"VISTA_RECHECK_TARGET": "1"}):
            first = {"x": 440, "y": 31, "delay_ms": 180}
            step = env._act("tap_sequence", {"steps": [first, {"x": 280, "y": 220}]})
            env._apply_action.assert_not_called()
            self.assertIn("separate taps", step.state["skipped"])
            env._act("tap_sequence", {"steps": [first, first]})
            env._apply_action.assert_called_once()

    def test_tool_starts_have_a_wall_clock_for_the_auditor(self):
        self.tap(100)
        events = (self.root / "artifacts/events.jsonl").read_text().splitlines()
        [start] = [json.loads(line) for line in events if '"tool_started"' in line]
        self.assertGreater(start["ts"], 0)

    def test_nearby_no_change_taps_warn_starting_at_three(self) -> None:
        self.assertNotIn("consecutive taps", self.tap(100).text)
        self.assertNotIn("consecutive taps", self.tap(120).text)
        third = self.tap(140)
        self.assertIn("3 consecutive taps near (140, 100)", third.text)
        self.assertIn("`inspect`", third.text)
        self.assertIn("different target or action", third.text)
        self.assertIn("4 consecutive taps near (140, 100)", self.tap(140).text)

    def test_distant_tap_resets_the_streak(self) -> None:
        self.tap(100)
        self.tap(100)
        self.assertNotIn("consecutive taps", self.tap(121).text)
        self.assertNotIn("consecutive taps", self.tap(121).text)
        self.assertIn("3 consecutive taps", self.tap(121).text)

    def test_changed_tap_resets_the_streak(self) -> None:
        self.tap(100)
        self.tap(100)
        frame = make_frame(512, 288, color="white")
        self.browser._action = BrowserStep((frame,), self.browser._start.state)
        self.assertNotIn("consecutive taps", self.tap(100).text)
        self.assertTrue(self.session.last_action_changed)
        for _ in range(2):
            self.assertNotIn("consecutive taps", self.tap(100).text)
        self.assertIn("3 consecutive taps", self.tap(100).text)

    def test_environment_and_support_tools_reset_the_streak(self) -> None:
        for name, args in (
            ("wait", {"ms": 0}),
            ("inspect", {"question": "test", "views": [{"event": 0, "label": "test"}]}),
        ):
            with self.subTest(name=name):
                self.tap(100)
                self.tap(100)
                reply = self.execute(name, args)
                self.assertTrue(reply.success, reply.text)
                for _ in range(2):
                    self.assertNotIn("consecutive taps", self.tap(100).text)
                self.assertIn("3 consecutive taps", self.tap(100).text)
