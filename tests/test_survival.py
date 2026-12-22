import os
import unittest

from PIL import Image, ImageDraw

from vista.benchmarks.cloudphone.survival_vision import Gauge, read_hp


def frame(hp, color="lime", y=10):
    im = Image.new("RGB", (320, 100), "#252232")
    draw = ImageDraw.Draw(im)
    draw.rectangle((15, y - 2, 224, y + 13), fill="#718090")
    draw.rectangle((20, y, 219, y + 11), fill="#080809")
    if hp:
        draw.rectangle((20, y, 19 + 2 * hp, y + 11), fill=color)
    draw.rectangle((101, y, 117, y + 11), fill="#cecece")
    return im


class GaugeTests(unittest.TestCase):
    def test_consensus_requires_two_sources_on_same_side(self):
        from vista.benchmarks.cloudphone.survival_vision import vote_hp

        self.assertIsNone(vote_hp(44, 46, None))
        self.assertIsNone(vote_hp(None, None, 2))
        self.assertEqual(vote_hp(100, 12, 11), 11)
        self.assertEqual(vote_hp(15, 14, 90), 14)
        self.assertIsNone(vote_hp(18, 31, 50))

    def test_ocr_retries_truncated_leading_digit_within_budget(self):
        from unittest.mock import patch

        from vista.benchmarks.cloudphone import survival_vision as vision

        with (
            patch.object(vision.shutil, "which", return_value="tesseract"),
            patch.object(vision, "_read_digits", side_effect=[1.8, 11.14]) as recognize,
        ):
            self.assertEqual(
                vision.ocr_hp(frame(12), [80, 10, 90, 12, 5348], bar=12), 11.14
            )
            self.assertEqual(recognize.call_count, 2)

    def test_adjacent_full_resource_never_replaces_low_player_health(self):
        from vista.benchmarks.cloudphone.survival_vision import hp_tracks

        def hud(hp):
            image = frame(hp, "orange")
            image.paste(frame(100, "blue", 27).crop((0, 25, 320, 41)), (0, 25))
            return image

        hp = Gauge.learn(hud(100), (20, 10, 200, 12), 100)
        mana = Gauge.learn(hud(100), (20, 27, 200, 12), 100)
        for gauges in ([hp, mana], [mana, hp]):
            tracks = hp_tracks(gauges, [90, 10, 60, 12, 5348])
            self.assertEqual(tracks, [hp])
            for value in [11, 19, 80]:
                self.assertAlmostEqual(read_hp(hud(value), tracks).pct, value, delta=2)
            self.assertIsNone(read_hp(frame(100, "blue", 27), tracks).pct)

    def test_ocr_missing_digit_cannot_override_visible_half_bar(self):
        from unittest.mock import patch

        from vista.benchmarks.cloudphone.survival_vision import decision_hp

        g = Gauge.learn(frame(100), (20, 10, 200, 12), 100)
        panel = frame(52)
        ImageDraw.Draw(panel).rectangle((0, 0, 319, 9), fill="white")
        ImageDraw.Draw(panel).rectangle((0, 22, 319, 99), fill="white")
        self.assertEqual(read_hp(panel, [g], digits=5.24).source, "conflict")
        with patch(
            "vista.benchmarks.cloudphone.survival_vision.ocr_hp", return_value=5.24
        ):
            self.assertEqual(decision_hp(panel, [g], None, recent=51.44).pct, 51.44)
            self.assertEqual(decision_hp(frame(5), [g], None, recent=51.44).pct, 5.24)

    def test_fraction_follows_small_vertical_hud_shift_only_with_two_edges(self):
        from vista.benchmarks.cloudphone.survival_vision import digit_box

        region = [10, 20, 80, 11, 6466]
        img = Image.new("L", (160, 80), 100)
        draw = ImageDraw.Draw(img)
        draw.line((10, 24, 89, 24), fill=10)
        self.assertEqual(digit_box(img, region), (10, 20, 90, 31))
        draw.line((10, 34, 89, 34), fill=10)
        self.assertEqual(digit_box(img, region), (10, 24, 90, 35))
        # A replacement calibration with excess padding around the fraction.
        self.assertEqual(digit_box(img, [0, 22, 100, 14, 6466]), (10, 24, 90, 35))

    def test_dimmed_bar_on_changed_panel_can_disprove_low_hp_only(self):
        from vista.benchmarks.cloudphone.survival_vision import decision_hp

        gauge = Gauge.learn(frame(100), (20, 10, 200, 12), 100)
        for hp in (24, 75):
            panel = Image.eval(frame(hp), lambda v: v // 3)
            self.assertIsNone(gauge.measure(panel))
            reading = decision_hp(panel, [gauge], None)
            if hp < 45:
                self.assertIsNone(reading.pct)
            else:
                self.assertAlmostEqual(reading.pct, hp, delta=2)
        flat = Image.new("RGB", panel.size, "#005500")
        self.assertIsNone(decision_hp(flat, [gauge], None).pct)

    def test_changed_max_needs_repeated_independent_agreement(self):
        from vista.benchmarks.cloudphone.survival_vision import MaximumCheck

        check = MaximumCheck()
        for t in (1, 6, 11):
            self.assertIsNone(check.verify(6238, [(15, 6466)], 100, t))
        for t in (16, 21):
            self.assertIsNone(check.verify(6238, [(6466, 6466)], 100, t))
        self.assertEqual(check.verify(6238, [(6400, 6466)], 99, 26), 6466)
        self.assertIsNone(check.verify(6466, [(231, 4293)], None, 31))

    def test_only_hidden_extent_would_cross_threshold(self):
        full = frame(100)
        ImageDraw.Draw(full).rectangle((87, 10, 137, 21), fill="#dddddd")
        ImageDraw.Draw(full).rectangle((99, 10, 103, 21), fill="lime")
        gauge = Gauge.learn(full, (20, 10, 200, 12), 100)
        panel = full.copy()
        ImageDraw.Draw(panel).rectangle((99, 10, 219, 21), fill="#080809")
        self.assertIsNone(gauge.measure(panel))
        self.assertEqual(read_hp(panel, [gauge], digits=51).pct, 51)

    def test_empty_track_supports_obscured_edge_but_faint_fill_does_not(self):
        full = frame(100)
        ImageDraw.Draw(full).rectangle((87, 10, 137, 21), fill="#dddddd")
        ImageDraw.Draw(full).rectangle((99, 10, 104, 21), fill="lime")
        gauge = Gauge.learn(full, (20, 10, 200, 12), 100)
        panel = frame(33)
        self.assertAlmostEqual(gauge.measure(panel), 33, delta=1)
        ImageDraw.Draw(panel).rectangle((99, 10, 104, 21), fill="#084009")
        self.assertIsNone(gauge.measure(panel))

    def test_faint_fill_beyond_obscured_endpoint_needs_review(self):
        g = Gauge.learn(frame(100), (20, 10, 200, 12), 100)
        panel = frame(25)
        ImageDraw.Draw(panel).rectangle((142, 10, 144, 21), fill="lime")
        self.assertIsNone(g.measure(panel))

    def test_three_way_conflicts(self):
        g = Gauge.learn(frame(100), (20, 10, 200, 12), 100)
        reading = read_hp(frame(20), [g], digits=21, reported=80)
        self.assertEqual(reading.source, "conflict")
        self.assertIsNone(reading.pct)
        self.assertEqual(read_hp(frame(20), [g], 21, reported=19).pct, 21)

    def test_warm_track_is_not_red_fill(self):
        red = (250, 91, 91)
        g = Gauge.learn(frame(100, red), (20, 10, 200, 12), 100)
        low = frame(7, red)
        ImageDraw.Draw(low).rectangle((34, 10, 219, 21), fill=(233, 186, 123))
        self.assertAlmostEqual(g.measure(low), 7, delta=2)

    @unittest.skipUnless(os.getenv("VISTA_TEST_CHROME"), "requires local Chromium")
    def test_monitor_uses_playing_video_without_mutating_normal_captures(self):
        from playwright.sync_api import sync_playwright

        from vista.benchmarks.cloudphone.environment import (
            capture_native_video,
            normalize_capture_frame,
        )

        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                executable_path=os.environ["VISTA_TEST_CHROME"]
            )
            page = browser.new_page()
            page.set_content('<video autoplay muted width="320" height="180"></video>')
            page.evaluate("""() => {
                const canvas = document.createElement("canvas");
                canvas.width = 640; canvas.height = 360;
                const ctx = canvas.getContext('2d');
                document.querySelector("video").srcObject = canvas.captureStream(20);
                setInterval(() => {
                    ctx.fillStyle = "#234567"; ctx.fillRect(0,0,640,360);
                    ctx.fillStyle = "#cd1922"; ctx.fillRect(30,20,164,11);
                    ctx.fillStyle = "white"; ctx.fillText("581/6238",60,30);
                }, 50);
            }""")
            page.wait_for_function(
                "document.querySelector('video').currentTime > .1", timeout=5000
            )
            locator = page.locator("video")
            sample = capture_native_video(locator, monitor=True)
            self.assertEqual((sample.width, sample.height), (640, 360))
            locator.evaluate("v => v.pause()")
            self.assertIsNone(capture_native_video(locator, monitor=True))
            original = capture_native_video(locator)
            transfer = capture_native_video(locator, png_transfer=True)
            self.assertEqual(original.mime_type, "image/webp")
            self.assertEqual(transfer.mime_type, "image/png")
            self.assertEqual(
                normalize_capture_frame(original, image_format="webp", jpeg_quality=65),
                normalize_capture_frame(transfer, image_format="webp", jpeg_quality=65),
            )
            browser.close()

    def test_text_crossing_threshold_cannot_trigger_retreat(self):
        known = Gauge.learn(frame(100), (20, 10, 200, 12), 100)
        # 48% is above the emergency threshold but the tip hides behind text.
        self.assertIsNone(read_hp(frame(48), [known]).pct)
        self.assertEqual(read_hp(frame(48), [known], digits=48).pct, 48)

    def test_learns_from_visible_fill_and_rejects_occlusion(self):
        gauge = Gauge.learn(frame(100), (20, 10, 200, 12), 100)
        for hp in (100, 28, 9):
            self.assertAlmostEqual(read_hp(frame(hp), [gauge]).pct, hp, delta=3)
        self.assertIsNone(read_hp(Image.new("RGB", (320, 100), "lime"), [gauge]).pct)

    def test_other_layout_and_conflicting_digits(self):
        a = Gauge.learn(frame(100), (20, 10, 200, 12), 100)
        b = Gauge.learn(frame(100, "orange", 55), (20, 55, 200, 12), 100)
        low = frame(20, "orange", 55).resize((640, 200))
        self.assertAlmostEqual(read_hp(low, [a, b]).pct, 20, delta=2)
        self.assertEqual(read_hp(low, [a, b], digits=94).source, "conflict")
        from vista.benchmarks.cloudphone.survival_vision import parse_fraction

        self.assertAlmostEqual(parse_fraction(" 581 / 6,238\n", 6238), 9.31, places=1)
        for invalid in ("581", "581/628", "6721/6238", "581/6238 100/100"):
            self.assertIsNone(parse_fraction(invalid, 6238))


class RiskTests(unittest.TestCase):
    def test_fast_interleaved_observations_cannot_postpone_confirmation(self):
        from vista.benchmarks.cloudphone.survival import Risk
        from vista.benchmarks.cloudphone.survival_vision import Reading

        risk = Risk()
        for now in [0, 0.15, 0.3]:
            self.assertFalse(risk.observe(Reading(22, "gauge"), now).confirmed)
        self.assertTrue(risk.observe(Reading(19, "gauge"), 0.5).confirmed)
        self.assertFalse(risk.observe(Reading(), 0.6).confirmed)

    def test_boss_retry_conditions(self):
        import tempfile
        from pathlib import Path

        from vista.benchmarks.cloudphone.survival import Ledger

        ledger = Ledger(Path(self.enterContext(tempfile.TemporaryDirectory())), "one")
        row = dict(zone="Gate", status="died", encounter="boss", power=100)
        ledger.add(1, row, 0)
        self.assertFalse(ledger.summary()["avoid"]["gate"]["hold"])
        ledger.add(2, row, 10)
        ledger.add(3, dict(zone="Town", safe=True, power=120, buffed=True), 20)
        self.assertTrue(ledger.summary()["avoid"]["gate"]["hold"])
        ledger.add(
            4,
            dict(
                zone="Town",
                safe=True,
                power=104,
                upgrade="new armor equipped",
                retry_zone="Gate",
            ),
            30,
        )
        self.assertNotIn("gate", ledger.summary()["avoid"])

    def test_danger_overrides_stale_safe_zone_and_blind_wait(self):
        from vista.benchmarks.cloudphone.survival import Risk
        from vista.benchmarks.cloudphone.survival_vision import Reading

        risk = Risk()
        risk.report(dict(safe=False, supply=100, auto=True), 0)
        self.assertEqual(risk.observe(Reading(100, "gauge"), 0).wait_ms, 10000)
        self.assertEqual(risk.observe(Reading(84, "gauge"), 1).wait_ms, 3000)
        self.assertTrue(risk.observe(Reading(68, "gauge"), 2).urgent)
        self.assertFalse(risk.observe(Reading(), 3).confirmed)
        self.assertEqual(risk.observe(Reading(), 4).wait_ms, 3000)
        risk.report(dict(safe=True), 5)
        self.assertFalse(risk.observe(Reading(30, "gauge"), 6).urgent)
        self.assertTrue(risk.observe(Reading(29, "gauge"), 60).urgent)
        self.assertTrue(risk.observe(Reading(24, "gauge"), 61).confirmed)


class LedgerTests(unittest.TestCase):
    def test_retry_carries_across_runs_until_conditions_change(self):
        import tempfile
        from pathlib import Path

        from vista.benchmarks.cloudphone.survival import Ledger

        with tempfile.TemporaryDirectory() as directory:
            first = Ledger(Path(directory), "one")
            first.add(1, dict(zone="Forest", safe=False, power=100, supply=80), 0)
            first.add(2, dict(zone="Forest", safe=False, supply=20), 60)
            self.assertEqual(first.summary()["burn_per_min"], 60)
            first.add(
                3,
                dict(
                    zone="Forest (mission)",
                    safe=False,
                    status="died",
                    encounter="paid",
                    power=100,
                ),
                65,
            )
            second = Ledger(Path(directory), "two")
            self.assertIn("forest", second.summary()["avoid"])
            second.add(4, dict(zone="Forest", power=109, safe=False), 100)
            self.assertIn("forest", second.summary()["avoid"])
            second.add(5, dict(zone="Forest", power=110, safe=False), 120)
            self.assertNotIn("forest", second.summary()["avoid"])


def browser_step(hp):
    import io

    from vista.benchmarks.cloudphone.environment import BrowserStep, Frame

    buf = io.BytesIO()
    frame(hp).save(buf, "PNG")
    return BrowserStep((Frame.from_png(buf.getvalue()),), {})


class Browser:
    def __init__(self):
        self.calls = []
        self.hp = 100

    def start(self):
        return browser_step(self.hp)

    def act(self, name, arguments):
        self.calls.append((name, arguments))
        return self.start()

    def close(self):
        pass


class SessionTests(unittest.TestCase):
    def test_temporary_probe_links_actions_and_death_without_text(self):
        import json
        import os
        from unittest.mock import patch

        from vista.benchmarks.cloudphone.survival_probe import Probe

        self.create("guard")
        run = self.root / "cloudphone-m3-test"
        run.mkdir()
        with patch.dict(os.environ, VISTA_REDFINGER_PAD_NAME="m3"):
            self.assertFalse(Probe(run).enabled)
            (self.root / ".hp-trace-m3").touch()
            self.monitor.probe = Probe(run)
        self.monitor.gauges = [Gauge.learn(frame(100), (20, 10, 200, 12), 100)]
        tap = next(t.handler for t in self.session.tools if t.spec.name == "tap")
        tap(dict(x=33, y=42, hp=[80, 100], rescue="escape", text="private"))
        self.session.update_vitals_state(dict(status="died", zone="woods"))
        self.monitor.probe.close()
        raw = (run / "hp-trace.jsonl").read_text()
        self.assertNotIn("private", raw)
        rows = {r["kind"]: r for r in map(json.loads, raw.splitlines())}
        self.assertEqual(rows["request"]["args"]["x"], 33)
        self.assertEqual(rows["request"]["sha256"], rows["evidence"]["sha256"])
        self.assertEqual(rows["vitals"]["status"], "died")
        self.assertIn("result", rows)

    def test_detail_only_for_latest_frame_and_optional(self):
        import os
        from unittest.mock import patch

        self.create("guard")
        frames = browser_step(60).frames + browser_step(20).frames
        self.assertEqual(len(self.session._bundle(frames, 1).observations[-1].views), 1)
        self.monitor.gauges = [Gauge.learn(frame(100), (20, 10, 200, 12), 100)]
        with patch.dict(os.environ, VISTA_HP_DETAIL="1"):
            first, last = self.session._bundle(frames, 2).observations
            self.assertEqual(len(first.views), 1)
            self.assertEqual([v.view for v in last.views], ["screen", "hp_detail"])
            self.assertEqual(last.views[0].data, frames[-1].png)
            self.assertEqual(last.views[1].transform["source"], last.moment)
        with patch.dict(os.environ, VISTA_HP_DETAIL="0"):
            self.assertEqual(
                len(self.session._bundle(frames, 3).observations[-1].views), 1
            )

    def test_low_fraction_after_level_change_does_not_rewrite_maximum(self):
        from unittest.mock import patch

        self.create("guard")
        m = self.monitor
        m.gauges = [Gauge.learn(frame(100), (20, 10, 200, 12), 100)]
        m.digits = [90, 10, 50, 12, 7111]
        with patch(
            "vista.benchmarks.cloudphone.survival_monitor.ocr_hp", return_value=11.14
        ) as ocr:
            m.before_action(1, [596, 5348], "tap", None, browser_step(82).frames[0].png)
            self.assertEqual(ocr.call_args.args[1][-1], 5348)
        self.assertTrue(m.danger)
        self.assertEqual(m.digits[-1], 7111)
        self.assertFalse(self.browser.calls)

    def create(self, mode):
        import tempfile
        from pathlib import Path

        from vista.benchmarks.cloudphone.session import CloudPhoneSession
        from vista.benchmarks.cloudphone.survival_monitor import Monitor

        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory)
        self.browser = Browser()
        self.monitor = Monitor(mode, self.root, self.root)
        self.session = CloudPhoneSession(
            self.browser, game_id="unknown", goal="play", survival=self.monitor
        )
        self.addCleanup(self.session.close)

    def test_retreat_requires_confirmed_treatment_and_local_loss(self):
        self.create("guard")
        m = self.monitor
        m.track_health(43, 1)
        m.track_health(35, 5)
        self.assertFalse(m.retreat)
        m.heal_until = 40
        m.track_health(35, 12)
        m.track_health(30, 13)
        self.assertFalse(m.retreat)
        m.track_health(29, 14)
        self.assertTrue(m.retreat)
        self.assertIn("Escape NOW", m.before_action(2, None, "tap", "heal"))
        for rescue in ("escape", "close", "revive"):
            self.assertFalse(m.before_action(3, None, "tap", rescue))
        m.track_health(None, 15)
        m.track_health(60, 16)
        self.assertTrue(m.retreat)
        m.track_health(62, 18)
        self.assertFalse(m.retreat)

    def test_revive_allows_healing_without_a_zero_hp_frame(self):
        self.create("guard")
        m = self.monitor
        tap = next(t.handler for t in self.session.tools if t.spec.name == "tap")
        self.browser.hp = 30
        self.assertTrue(tap(dict(x=10, y=10, hp=[40, 100], rescue="heal")).success)
        m.track_health(40, m.heal_until - 29)
        m.track_health(30, m.heal_until - 25)
        self.assertFalse(tap(dict(x=10, y=10, hp=None, rescue="heal")).success)
        self.assertEqual(self.browser.calls[-1][0], "wait")
        self.assertTrue(tap(dict(x=20, y=20, hp=None, rescue="revive")).success)
        self.assertFalse(m.retreat)
        self.assertTrue(tap(dict(x=10, y=10, hp=None, rescue="heal")).success)

    def test_retreat_auto_and_reset(self):
        self.create("guard")
        m = self.monitor
        m.auto_until = 10
        m.track_health(50, 1)
        m.track_health(20, 1.5, local=False)
        self.assertFalse(m.retreat)
        m.track_health(45, 2)
        self.assertFalse(m.retreat)
        m.track_health(44, 3)
        self.assertTrue(m.retreat)
        m.reset()
        self.assertFalse(m.retreat)
        m.track_health(40, 4)
        m.track_health(20, 5)
        self.assertFalse(m.retreat)

    def test_interrupt_one_decision_no_extra_model_turn(self):
        self.create("guard")
        from vista.backends.binding import tool_interface
        from vista.benchmarks.cloudphone.profiles import make_profile
        from vista.core.profiles import Experiment
        from vista.core.runtime import TaskRuntime

        profile = make_profile(goal="play", survival=True)
        runtime = TaskRuntime(
            self.session,
            Experiment(
                "Cloud phone",
                "test",
                "test",
                profile,
                "codex",
                "test",
                "low",
                {},
                {},
                "test",
            ),
            artifact_dir=self.root / "artifacts",
        )
        self.addCleanup(runtime.close)
        self.monitor.current_event = lambda: runtime.context.current_event
        executor = tool_interface(runtime, "codex").executor
        report = dict(
            zone="woods",
            safe=False,
            hp=100,
            supply=100,
            auto=True,
            bar=[20, 10, 200, 12],
        )
        self.assertFalse(
            executor.execute("report_survival", dict(report, event=1), "a").success
        )
        runtime.acknowledge()
        self.assertTrue(
            executor.execute("report_survival", dict(report, event=0), "b").success
        )
        runtime.acknowledge()
        self.browser.hp = 26
        self.assertFalse(executor.execute("wait", {"ms": 30000}, "missing").success)
        self.assertFalse(self.browser.calls)
        result = executor.execute("wait", {"ms": 30000, "hp": [100, 100]}, "c")
        self.assertTrue(result.success, result.text)
        self.assertIn("Disengage", result.text)
        self.assertEqual(len(result.images), 2)
        self.assertEqual(self.session.decisions, 1)
        self.assertEqual(self.browser.calls, [("wait", {"ms": 2000})])

    def test_hp_contract_and_danger_before_action(self):
        self.create("guard")
        tools = {t.spec.name: t for t in self.session.tools}
        for name, binding in tools.items():
            if name != "report_survival":
                self.assertIn("hp", binding.spec.input_schema["required"])
        tap = tools["tap"].handler
        for pair in ([1, 0], [12, 10], [-1, 2], [False, 1], [1], "1/2"):
            self.assertFalse(tap(dict(x=10, y=10, hp=pair)).success)
        self.assertFalse(self.browser.calls)
        self.browser.hp = 30
        for pair in ([1716, 4293], None, [886, 4293]):
            self.assertFalse(tap(dict(x=10, y=10, hp=pair)).success)
        self.monitor.reset(stream_lost=True)
        self.assertFalse(tap(dict(x=10, y=10, hp=None)).success)
        self.assertTrue(all(t == "wait" for t, _ in self.browser.calls))
        self.assertTrue(tap(dict(x=10, y=10, hp=None, rescue="heal")).success)
        self.assertEqual(self.browser.calls[-1], ("tap", {"x": 10, "y": 10}))
        tools["wait"].handler(dict(ms=60000, hp=None))
        self.assertLessEqual(self.browser.calls[-1][1]["ms"], 2000)
        self.browser.hp = 100
        self.monitor.gauges = [Gauge.learn(frame(100), (20, 10, 200, 12), 100)]
        self.monitor.observe(self.browser.start().frames[0].png, origin="video")
        self.monitor.observe(self.browser.start().frames[0].png, origin="video")
        self.assertTrue(tap(dict(x=10, y=10, hp=[100, 100])).success)

    def test_same_frame_fraction_can_resolve_a_false_high_veto(self):
        from unittest.mock import patch

        self.create("guard")
        m = self.monitor
        m.gauges = [Gauge.learn(frame(100), (20, 10, 200, 12), 100)]
        m.digits = [90, 10, 50, 12, 5348]
        png = browser_step(82).frames[0].png
        with patch(
            "vista.benchmarks.cloudphone.survival_monitor.ocr_hp", return_value=11.14
        ):
            self.assertTrue(m.before_action(1, [596, 5348], "tap", None, png))
            self.assertTrue(m.danger)
            self.assertFalse(m.before_action(2, [596, 5348], "tap", "escape", png))
        self.assertFalse(self.browser.calls)

    def test_anchor_without_digit_calibration_interrupts_guard_wait(self):
        from vista.core.hud_anchor import HudAnchorMonitor

        self.create("guard")
        anchor = HudAnchorMonitor(self.root / "anchors.json")
        anchor.register(
            browser_step(100).frames[0].png, dict(x=20, y=10, width=200, height=12)
        )
        self.session.attach_hud_anchors(anchor)
        self.browser.hp = 19
        wait = next(t.handler for t in self.session.tools if t.spec.name == "wait")
        result = wait(dict(ms=30000, hp=[100, 100]))
        self.assertIn("Disengage", result.text)
        self.assertEqual(self.browser.calls, [("wait", {"ms": 2000})])
        self.assertEqual(self.monitor.screen[1].source, "anchor")
        self.assertFalse(
            self.monitor.before_action(
                2, [10, 100], "tap", "escape", browser_step(100).frames[0].png
            )
        )

    def test_repeated_false_low_cannot_authorize_escape(self):
        self.create("guard")
        self.monitor.gauges = [Gauge.learn(frame(100), (20, 10, 200, 12), 100)]
        self.browser.hp = 75
        tap = next(t.handler for t in self.session.tools if t.spec.name == "tap")
        for hp, rescue in [(2075, "heal"), (2131, "escape"), (2043, "escape")]:
            reply = tap(dict(x=230, y=55, hp=[hp, 6466], rescue=rescue))
            self.assertFalse(reply.success)
            self.assertIn("conflict", reply.text)
            self.assertFalse(self.monitor.danger)
        self.assertFalse(tap(dict(x=230, y=55, hp=None, rescue="escape")).success)
        self.assertEqual([name for name, _ in self.browser.calls], ["wait"] * 4)
        self.assertTrue(tap(dict(x=150, y=55, hp=[2075, 6466])).success)

    def test_mana_misread_corrected_in_same_tool_reply(self):
        self.create("guard")
        m = self.monitor
        m.gauges = [Gauge.learn(frame(100), (20, 10, 200, 12), 100)]
        wait = next(t.handler for t in self.session.tools if t.spec.name == "wait")
        reply = wait(dict(ms=500, hp=[1028, 4128]))
        self.assertTrue(reply.success)
        self.assertIn("HP conflict", reply.text)
        self.assertFalse(m.danger)
        self.assertIsNone(m.model_max)
        self.assertNotIn("HP conflict", wait(dict(ms=500, hp=[6250, 6466])).text)

    def test_overlapping_model_boxes_cannot_replace_working_calibration(self):
        from unittest.mock import patch

        self.create("guard")
        m = self.monitor
        m.current_event = lambda: 1
        m.gauges = [Gauge.learn(frame(100), (20, 10, 200, 12), 100)]
        m.digits = [90, 10, 50, 12, 6466]
        png = browser_step(100).frames[0].png
        args = dict(
            event=1,
            safe=True,
            zone="town",
            hp=100,
            bar=[19, 10, 200, 12],
            digits=[78, 8, 80, 16, 6466],
        )
        with patch(
            "vista.benchmarks.cloudphone.survival_monitor.ocr_hp", return_value=100
        ):
            m.observe(png, origin="video")
            self.assertTrue(m.report(args, png).success)
        self.assertEqual(m.digits, [90, 10, 50, 12, 6466])
        self.assertEqual([g.box for g in m.gauges], [(20, 10, 200, 12)])
        m.current_event = lambda: 2
        with patch(
            "vista.benchmarks.cloudphone.survival_monitor.ocr_hp", return_value=None
        ):
            self.assertTrue(
                m.report(
                    dict(args, event=2, digits=[40, 10, 50, 12, 6466]), png
                ).success
            )
        self.assertEqual(m.digits, [90, 10, 50, 12, 6466])

    def test_single_disputed_bar_at_text_edge_does_not_latch(self):
        self.create("guard")
        m = self.monitor
        m.gauges = [Gauge.learn(frame(100), (20, 10, 200, 12), 100)]
        m.before_action(1, [55, 100], "tap", None, browser_step(35).frames[0].png)
        self.assertFalse(m.danger)
        self.assertIn("conflict", m.correction)
        m.before_action(2, [55, 100], "tap", None, browser_step(15).frames[0].png)
        self.assertTrue(m.danger)

    def test_recent_ocr_needs_visible_support_on_this_frame(self):
        import io
        from unittest.mock import patch

        self.create("guard")
        m = self.monitor
        m.gauges = [Gauge.learn(frame(100), (20, 10, 200, 12), 100)]
        m.digits = [1, 1, 30, 10, 6466]
        with patch(
            "vista.benchmarks.cloudphone.survival_monitor.ocr_hp", return_value=52
        ):
            m.observe(browser_step(48).frames[0].png, origin="video")
        with patch(
            "vista.benchmarks.cloudphone.survival_vision.ocr_hp", return_value=None
        ):
            for hp in (52, 22):
                panel = frame(hp)
                ImageDraw.Draw(panel).rectangle((0, 0, 319, 9), fill="white")
                ImageDraw.Draw(panel).rectangle((0, 22, 319, 99), fill="white")
                buf = io.BytesIO()
                panel.save(buf, "PNG")
                m.before_action(1, [2400, 6466], "tap", None, buf.getvalue())
                self.assertEqual(m.danger, hp < 45)

    def test_low_hp_allows_only_an_isolated_x_as_unmarked_ui_tap(self):
        import io

        from vista.benchmarks.cloudphone.environment import BrowserStep, Frame

        self.create("guard")
        panel = frame(30)
        draw = ImageDraw.Draw(panel)
        draw.line((144, 54, 156, 66), fill="white", width=2)
        draw.line((144, 66, 156, 54), fill="white", width=2)
        draw.line((74, 60, 86, 60), fill="white", width=2)
        draw.line((80, 54, 80, 66), fill="white", width=2)
        buf = io.BytesIO()
        panel.save(buf, "PNG")
        self.browser.start = lambda: BrowserStep((Frame.from_png(buf.getvalue()),), {})
        tap = next(t.handler for t in self.session.tools if t.spec.name == "tap")
        for x, intent in [(20, "ui"), (80, "ui"), (150, "world")]:
            self.assertFalse(
                tap(dict(x=x, y=60, hp=[2758, 6466], intent=intent)).success
            )
        # A video warning with no automated input must not cost a rescue turn.
        self.monitor.pending = "survival alert: HP 43%"
        self.assertTrue(tap(dict(x=150, y=60, hp=[2758, 6466], intent="ui")).success)
        self.assertFalse(self.monitor.pending)
        self.assertTrue(self.monitor.danger)
        self.assertEqual(self.browser.calls[-1][0], "tap")

    def test_decline_survives_occlusion_and_one_incorrect_model_read(self):
        self.create("guard")
        m = self.monitor
        m.track_health(47.73, 0)
        m.track_health(None, 3)
        m.track_health(43.05, 6)
        m.track_health(None, 7)
        self.assertTrue(m.before_action(234, [3116, 4293], "tap", None))
        self.assertTrue(m.before_action(235, None, "swipe", None))
        m.reset()
        for t in range(0, 20, 6):
            m.track_health(7.21, t)
        self.assertFalse(m.before_action(1, None, "tap", None))

    def test_stable_video_preserves_long_wait_but_damage_or_stalls_wake_it(self):
        from unittest.mock import patch

        self.create("guard")
        m = self.monitor
        m.gauges = [Gauge.learn(frame(100), (20, 10, 200, 12), 100)]
        self.browser.survival_wait = lambda ms: self.browser.act("wait", {"ms": ms})
        for stop_at in (None, "damage", "stall"):
            now = 100.0
            m.reset()

            def tick(seconds):
                nonlocal now
                now += min(1, seconds)
                if stop_at != "stall":
                    self.browser.hp = 20 if stop_at == "damage" and now >= 104 else 100
                    m.observe(self.browser.start().frames[0].png, origin="video")
                return m.wake.is_set()

            with patch("time.monotonic", side_effect=lambda: now):
                self.browser.hp = 100
                for _ in range(2):
                    now += 1
                    m.observe(self.browser.start().frames[0].png, origin="video")
                self.browser.calls.clear()
                with patch.object(m.wake, "wait", side_effect=tick):
                    _, actual = m.wait(self.browser, {"ms": 60000})
            self.assertEqual(self.browser.calls, [("wait", {"ms": 0})])
            if stop_at:
                self.assertLessEqual(actual["ms"], 3500)
            else:
                self.assertEqual(actual["ms"], 60000)

    def test_shadow_observes_without_changing_tools_waits_or_handoff(self):
        import threading

        self.create("shadow")
        self.monitor.gauges = [Gauge.learn(frame(100), (20, 10, 200, 12), 100)]
        self.assertNotIn("report_survival", [t.spec.name for t in self.session.tools])
        self.session.control_dir = self.root
        gate = threading.Event()
        self.browser.survival_frame = lambda: (gate.set(), browser_step(15).frames[0])[
            -1
        ]
        pause = self.root / "handoff"
        pause.write_text("paused:test")
        self.session.start_survival()
        self.assertFalse(gate.wait(0.15))
        pause.write_text("running:test")
        self.assertTrue(gate.wait(2.5))
        self.assertFalse(self.browser.calls)
        wait = next(t.handler for t in self.session.tools if t.spec.name == "wait")
        self.assertFalse(wait({"ms": 30000}).success)  # handoff refresh
        self.assertTrue(wait({"ms": 30000}).success)
        self.assertEqual(self.browser.calls[-1], ("wait", {"ms": 30000}))
        self.session.close()
        self.assertIn('"origin": "video"', self.monitor.trace.read_text())

    def test_only_approved_verified_escape_can_preempt_and_invalidate_input(self):
        self.create("guard")
        from vista.benchmarks.cloudphone.escape import Escape, Target

        self.session.control_dir = self.root
        self.browser.hp = 15
        self.monitor.gauges = [Gauge.learn(frame(100), (20, 10, 200, 12), 100)]
        before = frame(15)
        target = Target(before, (9, 3, 30, 26))
        self.monitor.escape = Escape([target], Target(frame(100), (165, 3, 30, 26)))
        self.monitor.risk.report(dict(safe=False), 0)
        self.monitor.observe(self.browser.start().frames[0].png)
        import time

        time.sleep(0.45)
        self.monitor.observe(self.browser.start().frames[0].png)
        self.assertTrue(self.monitor.last.confirmed)
        pause = self.root / "handoff"
        pause.write_text("paused:manual")
        self.monitor.intervene(self.session, "")
        self.assertFalse(self.browser.calls)
        pause.write_text("")
        original = self.browser.act

        def act(name, arguments):
            if name == "tap":
                self.browser.hp = 100
            return original(name, arguments)

        self.browser.act = act
        self.monitor.risk.checked_until = time.monotonic() + 60
        from types import SimpleNamespace
        from unittest.mock import patch

        missing = SimpleNamespace(ended=False, state={}, frames=())
        with patch.object(self.browser, "act", return_value=missing) as probe:
            self.monitor.intervene(self.session, "")
            self.assertFalse(self.monitor.handled)
            probe.assert_called_once_with("wait", {"ms": 0})
        with patch.object(Target, "matches", return_value=False):
            with patch.object(
                self.browser, "act", return_value=browser_step(15)
            ) as probe:
                self.monitor.intervene(self.session, "")
                self.assertTrue(self.monitor.wait_for_target)
                self.assertFalse(self.monitor.handled)
                probe.assert_called_once_with("wait", {"ms": 0})
        time.sleep(0.45)
        self.monitor.observe(self.browser.start().frames[0].png, origin="video")
        self.monitor.intervene(self.session, "")
        self.assertFalse(self.monitor.wait_for_target)
        self.assertEqual([x[0] for x in self.browser.calls], ["wait", "tap"])
        tap = next(t.handler for t in self.session.tools if t.spec.name == "tap")
        result = tap(dict(x=100, y=20, hp=None))
        self.assertFalse(result.success)
        self.assertIn("escape verified", result.text)
        self.assertEqual(self.browser.calls[-1][0], "wait")
        self.assertFalse(target.matches(Image.new("RGB", before.size, "white")))


class ReviewTests(unittest.TestCase):
    def test_only_guard_adds_bounded_review_without_player_instructions(self):
        import tempfile
        from pathlib import Path

        from vista.benchmarks.cloudphone.survival import Ledger, review

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ledger = Ledger(root, "new")
        for i in range(10):
            ledger.add(i, dict(zone=f"Z{i}", safe=False, power=200, status="died"), i)
        self.assertEqual(review(root, "new", "off"), {})
        self.assertEqual(review(root, "new", "shadow"), {})
        report = review(root, "new", "guard")["survival"]
        self.assertEqual(report["deaths"], 10)
        self.assertLessEqual(len(report["avoid"]), 4)
        self.assertEqual(report["latest"]["event"], 9)


class ReplayTests(unittest.TestCase):
    def test_replay_persists_calibration_only_and_reuses_in_shadow(self):
        import tempfile
        from pathlib import Path

        from vista.benchmarks.cloudphone.survival_monitor import Monitor
        from vista.benchmarks.cloudphone.survival_replay import replay

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        frame(100).save(root / "full.png")
        frame(18).save(root / "low.png")
        records = list(
            replay(
                root / "full.png",
                [20, 10, 200, 12],
                100,
                [root / "low.png"],
                output=root / "gauges.json",
            )
        )
        self.assertTrue(records[0]["urgent"])
        self.assertFalse((root / "survival.sqlite3").exists())
        monitor = Monitor("shadow", root, root)
        self.assertTrue(monitor.observe((root / "low.png").read_bytes()).urgent)
