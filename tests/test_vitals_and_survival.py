from __future__ import annotations

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from vista.backends.binding import prepare_player
from vista.backends.session import prepare_directory
from vista.benchmarks.cloudphone import auditor
from vista.benchmarks.cloudphone.environment import BrowserStep, Frame
from vista.benchmarks.cloudphone.profiles import make_experiment, make_profile
from vista.benchmarks.cloudphone.session import CloudPhoneSession
from vista.core.game_memory import GameMemory
from vista.core.hud_anchor import HudAnchorMonitor
from vista.core.runtime import TaskRuntime

GOAL = "Progress efficiently while protecting survival and tradable assets."


def _make_hud_png(
    *,
    width: int = 320,
    height: int = 180,
    hp_ratio: float = 1.0,
    bar_color: tuple[int, int, int] = (210, 35, 35),
    occluded: bool = False,
    overlay_text: bool = True,
) -> bytes:
    bg = (240, 240, 240) if occluded else (25, 28, 35)
    img = Image.new("RGB", (width, height), bg)
    if not occluded:
        draw = ImageDraw.Draw(img)
        sx = width / 320.0
        sy = height / 180.0
        x0, y0, bw, bh = int(20 * sx), int(12 * sy), int(120 * sx), int(14 * sy)
        # Empty dark track
        draw.rectangle([x0, y0, x0 + bw - 1, y0 + bh - 1], fill=(45, 45, 50))
        fill_w = int(round(bw * max(0.0, min(1.0, hp_ratio))))
        if fill_w > 0:
            draw.rectangle([x0, y0, x0 + fill_w - 1, y0 + bh - 1], fill=bar_color)
        if overlay_text and fill_w > 20:
            # Simulate white digits overlaid in the middle of the HP bar
            mid = x0 + bw // 2
            draw.rectangle([mid - 4, y0 + 4, mid + 4, y0 + bh - 5], fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class ScriptedHpBrowser:
    def __init__(self, frame_sequence: list[bytes]) -> None:
        self.frames = [Frame.from_png(data) for data in frame_sequence]
        self.index = 0
        self.wait_calls: list[int] = []

    def start(self) -> BrowserStep:
        return BrowserStep((self.frames[0],), {})

    def act(self, name: str, arguments: dict) -> BrowserStep:
        if name == "wait":
            self.wait_calls.append(int(arguments.get("ms", 0)))
        if self.index + 1 < len(self.frames):
            self.index += 1
        return BrowserStep((self.frames[self.index],), {})

    def close(self) -> None:
        pass


class VitalsAndSurvivalTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.playbook_path = self.root / "state/PLAYBOOK.md"
        self.playbook_path.parent.mkdir(parents=True, exist_ok=True)
        self.playbook_path.write_text("Protect tradable items and paid currency.\n", encoding="utf-8")
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "VISTA_PLAYBOOK_PATH": str(self.playbook_path),
                    "VISTA_MEMORY_DIR": str(self.root / "memory"),
                    "VISTA_SEED_GUIDE_PATH": "",
                },
            )
        )

    def test_long_term_vitals_power_trend_supply_burn_and_fatal_zone_lock(self) -> None:
        mem1 = GameMemory(self.root / "memory", "run-day1")
        mem1.record_vitals(
            {"event": 1, "zone": "Town", "in_safe_zone": True, "power": 32000, "hp_pct": 100, "supply": 100},
            now=1000.0,
        )
        mem1.record_vitals(
            {"event": 2, "zone": "Wheat Field", "in_safe_zone": False, "power": 34000, "hp_pct": 90, "supply": 100, "auto_recovery": True},
            now=1060.0,
        )
        mem1.record_vitals(
            {"event": 3, "zone": "Wheat Field", "in_safe_zone": False, "power": 34000, "hp_pct": 75, "supply": 90, "auto_recovery": True},
            now=1120.0,
        )
        mem1.record_vitals(
            {"event": 4, "zone": "Temple Room 1", "in_safe_zone": False, "power": 34000, "hp_pct": 0, "supply": 52, "status": "died", "note": "Killed by crossbowman"},
            now=1180.0,
        )

        # Across a restart (new run name), fatal lock persists until power >= +10%
        mem2 = GameMemory(self.root / "memory", "run-day2")
        mem2.record_vitals(
            {"event": 1, "zone": "Town", "in_safe_zone": True, "power": 35000, "hp_pct": 100, "supply": 80},
            now=2000.0,
        )
        summary = mem2.vitals_summary()
        self.assertEqual(summary["power_trend"]["first"], 32000.0)
        self.assertEqual(summary["power_trend"]["latest"], 35000.0)
        self.assertEqual(summary["power_trend"]["delta"], 3000.0)
        self.assertAlmostEqual(summary["supply_burn_per_min"], 10.0, places=1)
        self.assertAlmostEqual(summary["est_supply_minutes"], 8.0, places=1)
        self.assertEqual(len(summary["fatal_zones"]), 1)
        fz = summary["fatal_zones"][0]
        self.assertEqual(fz["zone"], "Temple Room 1")
        self.assertEqual(fz["deaths"], 1)
        self.assertTrue(fz["locked"])

        # After power increases >= +10% (34000 -> 38000 = +11.76%), fatal lock clears
        mem2.record_vitals(
            {"event": 2, "zone": "Town", "in_safe_zone": True, "power": 38000, "hp_pct": 100, "supply": 120},
            now=2100.0,
        )
        unlocked = mem2.vitals_summary()["fatal_zones"][0]
        self.assertFalse(unlocked["locked"])
        self.assertGreaterEqual(unlocked["power_gain_pct"], 10.0)

    def test_hud_anchor_color_agnostic_cross_resolution_and_occlusion(self) -> None:
        monitor = HudAnchorMonitor(self.root / "memory/hud_anchors.json")
        # Works with a green HP bar (not hardcoded to red!) and overlaid white digits
        full_green = _make_hud_png(hp_ratio=1.0, bar_color=(40, 200, 70), overlay_text=True)
        reg = monitor.register(
            full_green,
            {"x": 20, "y": 12, "width": 120, "height": 14},
            kind="hp_bar",
            current_hp_pct=100.0,
        )
        self.assertGreaterEqual(reg["initial_measure"]["hp_ratio"], 0.95)
        self.assertFalse(reg["initial_measure"]["occluded"])

        # Measure at 2x resolution with 45% HP
        half_scaled = _make_hud_png(width=640, height=360, hp_ratio=0.45, bar_color=(40, 200, 70))
        m_half = monitor.measure(half_scaled)
        self.assertIsNotNone(m_half)
        self.assertFalse(m_half["occluded"])
        self.assertTrue(m_half["bleeding"])
        self.assertGreater(m_half["hp_ratio"], 0.35)
        self.assertLess(m_half["hp_ratio"], 0.55)

        # Measure with white full-screen menu occlusion -> occluded=True, bleeding=False
        occ_png = _make_hud_png(occluded=True)
        m_occ = monitor.measure(occ_png)
        self.assertTrue(m_occ["occluded"])
        self.assertFalse(m_occ["bleeding"])
        self.assertIsNone(m_occ["hp_ratio"])

        # Multi-position anchor: register a second HP bar at bottom-left for a sub-screen
        img2 = Image.new("RGB", (320, 180), (240, 240, 240))
        draw2 = ImageDraw.Draw(img2)
        draw2.rectangle([20, 150, 139, 163], fill=(45, 45, 50))
        draw2.rectangle([20, 150, 139, 163], fill=(210, 35, 35))
        b2 = io.BytesIO()
        img2.save(b2, format="PNG")
        reg2 = monitor.register(
            b2.getvalue(),
            {"x": 20, "y": 150, "width": 120, "height": 14},
            kind="hp_bar",
            current_hp_pct=100.0,
        )
        self.assertEqual(reg2["anchor_count"], 2)

        # Sub-screen where top-left is occluded (white) but bottom-left shows 30% HP -> detected!
        img3 = Image.new("RGB", (320, 180), (240, 240, 240))
        draw3 = ImageDraw.Draw(img3)
        draw3.rectangle([20, 150, 139, 163], fill=(45, 45, 50))
        draw3.rectangle([20, 150, 20 + 36 - 1, 163], fill=(210, 35, 35))
        b3 = io.BytesIO()
        img3.save(b3, format="PNG")
        m_alt = monitor.measure(b3.getvalue())
        self.assertFalse(m_alt["occluded"])
        self.assertTrue(m_alt["bleeding"])
        self.assertGreater(m_alt["hp_ratio"], 0.20)
        self.assertLess(m_alt["hp_ratio"], 0.40)

    def test_blank_and_disagreeing_anchors_are_unverified(self):
        monitor = HudAnchorMonitor(self.root / "hud_anchors.json")
        region = dict(x=20, y=12, width=120, height=14)
        monitor.register(_make_hud_png(), region)
        with self.assertRaises(ValueError):
            monitor.register(_make_hud_png(hp_ratio=.25), region, current_hp_pct=100)
        self.assertIsNone(monitor.measure(_make_hud_png(hp_ratio=0))["hp_ratio"])
        second = dict(region, y=32)
        def two_bars(width):
            im = Image.open(io.BytesIO(_make_hud_png()))
            draw = ImageDraw.Draw(im)
            draw.rectangle((20, 32, 139, 45), fill=(40,40,40))
            draw.rectangle((20, 32, 19+width, 45), fill=(40,200,70))
            buf = io.BytesIO()
            im.save(buf, "PNG")
            return buf.getvalue()
        monitor.register(two_bars(120), second)
        self.assertTrue(monitor.measure(two_bars(20))["conflict"])

    def test_dynamic_wait_cap_and_chunked_interruptible_wait_on_hp_drop(self) -> None:
        # Sequence: start=100%, chunk1=92%, chunk2=35% (bleeding drop -> interrupt!)
        frames = [
            _make_hud_png(hp_ratio=1.0),
            _make_hud_png(hp_ratio=0.92),
            _make_hud_png(hp_ratio=0.35),
            _make_hud_png(hp_ratio=0.35),
        ]
        browser = ScriptedHpBrowser(frames)
        session = CloudPhoneSession(browser, game_id="cloudphone/test", goal=GOAL, max_decisions=10)
        profile = make_profile(goal=GOAL, backend="codex", max_decisions=10)
        experiment = make_experiment(
            profile,
            backend="codex",
            model="test",
            effort="low",
            url=None,
            game_id="cloudphone/test",
            goal=GOAL,
            viewport_width=320,
            viewport_height=180,
            input_mode="touch",
            capture_mode="auto",
            capture_selector=None,
            max_decisions=10,
        )
        run_dir = self.root / "interrupt-run/run"
        runtime = TaskRuntime(session, experiment, artifact_dir=run_dir / "artifacts")
        self.addCleanup(runtime.close)
        visible, _, io_dir = prepare_directory(run_dir / "transport")
        prepare_player(runtime, visible, io_dir)
        ctx = runtime.context

        # Register HP anchor via tool & mark non-safe combat zone via record_vitals
        r_anchor = ctx._memory_reply(
            "register_hud_anchor",
            {"event": 0, "kind": "hp_bar", "region": {"x": 20, "y": 12, "width": 120, "height": 14}},
        )
        self.assertTrue(r_anchor.success)
        r_vitals = ctx._memory_reply(
            "record_vitals",
            {"event": 0, "zone": "Field 45", "in_safe_zone": False, "power": 34000, "hp_pct": 100, "supply": 80},
        )
        self.assertTrue(r_vitals.success)

        # Request 30s wait in non-safe zone -> capped to 10s AND interrupted at 4.0s when HP hits 35%!
        reply = session._act("wait", {"ms": 30000})
        self.assertTrue(reply.success)
        self.assertEqual(browser.wait_calls, [2000, 2000])
        self.assertIn("WAIT INTERRUPTED at 4.0s", reply.text)
        self.assertIn("EMERGENCY RETREAT OVERRIDE", reply.text)
        self.assertIn("Wait shortened to 4000 ms", reply.text)

        # Next wait while bleeding is hard-capped to 3000ms
        browser.wait_calls.clear()
        reply2 = session._act("wait", {"ms": 20000})
        self.assertTrue(reply2.success)
        self.assertEqual(sum(browser.wait_calls), 2000)  # chunk 1 already at 35% < 55%, interrupts at 2s

    def test_non_safe_zone_occluded_hud_triggers_warning_and_auditor_enrichment(self) -> None:
        frames = [
            _make_hud_png(hp_ratio=1.0),
            _make_hud_png(occluded=True),
            _make_hud_png(occluded=True),
            _make_hud_png(occluded=True),
        ]
        browser = ScriptedHpBrowser(frames)
        session = CloudPhoneSession(browser, game_id="cloudphone/test", goal=GOAL, max_decisions=10)
        monitor = HudAnchorMonitor(self.root / "memory/hud_anchors.json")
        monitor.register(frames[0], {"x": 20, "y": 12, "width": 120, "height": 14}, kind="hp_bar")
        session.attach_hud_anchors(monitor)
        session.update_vitals_state({"zone": "Field", "in_safe_zone": False, "hp_pct": 90, "supply": 60})

        session._act("tap", {"x": 50, "y": 50})
        session._act("tap", {"x": 50, "y": 50})
        reply3 = session._act("tap", {"x": 50, "y": 50})
        self.assertIn("occluded by a full-screen panel while in a non-safe zone", reply3.text)

        # Verify auditor enrichment & prompt rules
        mem = GameMemory(self.root / "memory", "audit-vitals")
        mem.record_vitals(
            {"event": 1, "zone": "Boss Room", "in_safe_zone": False, "power": 34000, "hp_pct": 0, "status": "died"},
            now=1000.0,
        )
        run_dir = self.root / "audit-vitals"
        (run_dir / "run/artifacts/context").mkdir(parents=True, exist_ok=True)
        enriched = auditor.enrich_behavior_with_memory({"total_actions": 5}, run_dir, memory=mem)
        self.assertIn("vitals_summary", enriched)
        self.assertTrue(enriched["hp_bar_anchored"])
        self.assertTrue(enriched["vitals_summary"]["fatal_zones"][0]["locked"])

        prompt = auditor.build_audit_prompt("GUIDE", "WORKING", enriched, goal_text=GOAL)
        self.assertIn("Cross-session fatal-zone power lock", prompt)
        self.assertIn("Safe-zone menu hygiene & market lookup cap", prompt)
        self.assertIn("Pre-combat 3-point gate & supply-burn retreat", prompt)
        self.assertIn("Non-custom HP anchor, emergency retreat & safe waits", prompt)


if __name__ == "__main__":
    unittest.main()
