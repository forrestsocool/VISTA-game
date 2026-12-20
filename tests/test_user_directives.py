from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from scripts import live_view
from vista.backends.binding import prepare_player, recovery_prompts
from vista.backends.content import ordered_content
from vista.backends.session import BackendResult, prepare_directory
from vista.benchmarks.cloudphone import auditor
from vista.benchmarks.cloudphone.environment import BrowserStep, Frame
from vista.benchmarks.cloudphone.profiles import make_experiment, make_profile
from vista.benchmarks.cloudphone.run import play_loop
from vista.benchmarks.cloudphone.session import CloudPhoneSession
from vista.core.audit_todos import measurements
from vista.core.profiles import Phase
from vista.core.runtime import TaskRuntime
from vista.core.user_directives import UserDirectiveLedger, format_user_directives

GOAL = "Progress efficiently while protecting real money and tradable assets."


class StaticBrowser:
    def __init__(self) -> None:
        with io.BytesIO() as buf:
            Image.new("RGB", (32, 32), "white").save(buf, format="PNG")
            self.frame = Frame.from_png(buf.getvalue())

    def start(self) -> BrowserStep:
        return BrowserStep((self.frame,), {})

    def act(self, name, arguments) -> BrowserStep:
        return self.start()

    def close(self) -> None:
        pass


class GenericOptimizationTests(unittest.TestCase):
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

    def make_runtime(self, name: str = "active", *, turns: int = 4) -> TaskRuntime:
        run_dir = self.root / name / "run"
        session = CloudPhoneSession(
            StaticBrowser(), game_id="cloudphone/test", goal=GOAL, max_decisions=turns
        )
        profile = make_profile(goal=GOAL, backend="codex", max_decisions=turns)
        experiment = make_experiment(
            profile,
            backend="codex",
            model="test",
            effort="low",
            url=None,
            game_id="cloudphone/test",
            goal=GOAL,
            viewport_width=32,
            viewport_height=32,
            input_mode="touch",
            capture_mode="auto",
            capture_selector=None,
            max_decisions=turns,
        )
        runtime = TaskRuntime(session, experiment, artifact_dir=run_dir / "artifacts")
        self.addCleanup(runtime.close)
        visible, _, io_dir = prepare_directory(run_dir / "transport")
        prepare_player(runtime, visible, io_dir)
        return runtime

    def test_directive_ledger_lifecycle_and_carry_over(self) -> None:
        ctrl = self.root / "run1/control"
        ledger = UserDirectiveLedger(ctrl)
        d1 = ledger.add("Upgrade core gear using bound boxes", directive_id="cmd-1")
        self.assertEqual(d1["status"], "active")
        # Idempotent add by ID and text deduplication
        self.assertEqual(ledger.add("Upgrade core gear using bound boxes", directive_id="cmd-1")["id"], "cmd-1")
        self.assertEqual(len(ledger.active()), 1)

        ledger.mark_injected(["cmd-1"])
        self.assertEqual(ledger.active()[0]["injected_count"], 1)

        # Carry over active directives to next run
        ctrl2 = self.root / "run2/control"
        ledger2 = UserDirectiveLedger(ctrl2)
        carried = ledger2.carry_over_from(ctrl)
        self.assertEqual(len(carried), 1)
        self.assertEqual(carried[0]["id"], "cmd-1")
        self.assertEqual(carried[0]["carried_from"], "run1")

        # Update requires non-trivial evidence for verified/blocked
        with self.assertRaises(ValueError):
            ledger2.update("cmd-1", "verified", evidence="ok")
        updated = ledger2.update("cmd-1", "verified", evidence="event 5 craft completed and power increased")
        self.assertEqual(updated["status"], "verified")
        self.assertEqual(ledger2.active(), [])

        # Cancel works for single and all
        d2 = ledger2.add("Clear surplus normal items", directive_id="cmd-2")
        cancelled = ledger2.cancel(d2["id"], reason="No longer needed")
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(ledger2.active(), [])

    def test_play_loop_persists_directive_skips_recall_and_attaches_screenshot(self) -> None:
        runtime = self.make_runtime(turns=3)
        control_dir = self.root / "active/control"
        control_dir.mkdir(parents=True, exist_ok=True)
        # Seed a stale negative note with matching keywords that previously sabotaged user directives.
        runtime.context.game_memory.archive("## Upgrade\nDestruction risk 40% - NEVER tap upgrade button.")
        (control_dir / "inbox.jsonl").write_text(
            json.dumps({"id": "cmd-up", "kind": "instruction", "text": "Craft and upgrade gear safely"}) + "\n",
            encoding="utf-8",
        )

        seen_texts: list[str] = []
        seen_images: list[int] = []

        class StubBackend:
            def set_reasoning_effort(self, effort):
                pass

            def run(self, task_input):
                turn = len(seen_texts)
                blocks = ordered_content(task_input, "codex")
                seen_texts.append("\n".join(b["text"] for b in blocks if b["type"] == "text"))
                seen_images.append(sum(1 for b in blocks if b["type"] == "image"))
                runtime.begin_turn(task_input)
                if turn == 0:
                    # Simulate a no-action turn: directive MUST survive and be retried with a screenshot.
                    return BackendResult(0, "Thinking without acting", "sess", "turn_complete")
                if turn == 1:
                    # Complete directive via update_user_directive tool + execute an action.
                    reply = runtime.execute(
                        "update_user_directive",
                        {
                            "directive_id": "cmd-up",
                            "status": "verified",
                            "evidence": "event 0 crafted and equipped safe upgrade",
                        },
                        "ud-1",
                    )
                    assert reply.success, reply.text
                    runtime.acknowledge("ud-1")
                cid = f"act-{turn}"
                assert runtime.execute("wait", {}, cid).success
                runtime.acknowledge(cid)
                return BackendResult(0, "", "sess", "decision_complete")

        play_loop(runtime.session, runtime, StubBackend(), control_dir=control_dir)
        # Turn 0 received the directive WITHOUT stale recall sabotage and WITHOUT weakening prefix.
        self.assertIn("ACTIVE_USER_DIRECTIVES", seen_texts[0])
        self.assertIn("Craft and upgrade gear safely", seen_texts[0])
        self.assertNotIn("NEVER tap upgrade button", seen_texts[0])
        self.assertNotIn("一次性暂态参考", seen_texts[0])
        self.assertGreaterEqual(seen_images[0], 1)

        # Turn 1 retried the directive because Turn 0 took no action, AND still included a screenshot.
        self.assertIn("Craft and upgrade gear safely", seen_texts[1])
        self.assertGreaterEqual(seen_images[1], 1)

        # Turn 2 no longer injects the closed directive.
        self.assertNotIn("ACTIVE_USER_DIRECTIVES", seen_texts[2])
        self.assertEqual(UserDirectiveLedger(control_dir).active(), [])

    def test_only_latest_order_reaches_both_systems_after_legacy_and_trimmed_history(self):
        runtime = self.make_runtime(turns=2)
        run = self.root / "active"
        state = live_view.RunState(run, run / "control")
        state.controls.append("focus_goal", "old focus", focus="old focus")
        for i in range(52):
            state.submit_order("nudge", f"superseded task {i}", {})
        latest = state.submit_order("focus_set", "current request", {})["directive"]
        texts = []

        class Backend:
            def set_reasoning_effort(self, effort):
                pass

            def run(self, task_input):
                blocks = ordered_content(task_input, "codex")
                texts.append("\n".join(b["text"] for b in blocks if b["type"] == "text"))
                texts.append(auditor._read_goal(run))
                runtime.begin_turn(task_input)
                if len(texts) == 2:
                    runtime.context.user_directives.update(
                        latest["id"], "verified", evidence="Observed the requested result on screen"
                    )
                cid = f"act-{len(texts)}"
                runtime.execute("wait", {}, cid)
                runtime.acknowledge(cid)
                return BackendResult(0, "", "sess", "decision_complete")

        play_loop(runtime.session, runtime, Backend(), control_dir=run / "control")
        self.assertEqual(len(texts), 4)
        for index, text in enumerate(texts):
            self.assertNotIn("old focus", text)
            self.assertNotIn("superseded task", text)
            self.assertEqual("current request" in text, index < 2)
        self.assertEqual(state.charter()["focus_goal"], "")

    def test_compaction_recovery_preserves_active_user_directives(self) -> None:
        runtime = self.make_runtime(turns=2)
        control_dir = self.root / "active/control"
        ledger = UserDirectiveLedger(control_dir)
        ledger.add("Focus on crafting epic equipment", directive_id="cmd-compact")
        runtime.context.user_directives = ledger
        prompts = recovery_prompts(runtime)
        runtime.context.request_compact_checkpoint(reason="test")
        runtime.begin_turn(runtime.prepare_input(Phase.CHECKPOINT))
        reply = runtime.execute(
            "save_compact_checkpoint",
            {"guide": None, "working_memory": "Mid-way through crafting."},
            "cp-1",
        )
        self.assertTrue(reply.success)
        runtime.acknowledge("cp-1")
        recovery = runtime.context.begin_compact_recovery()
        prompt = prompts.compact(recovery)
        self.assertIn("ACTIVE_USER_DIRECTIVES", prompt)
        self.assertIn("Focus on crafting epic equipment", prompt)

    def test_spend_guard_allows_pure_bound_and_user_directive_while_enforcing_redlines(self) -> None:
        runtime = self.make_runtime(turns=3)
        control_dir = self.root / "active/control"
        ledger = UserDirectiveLedger(control_dir)
        d = ledger.add("Spend ordinary gold to craft gear", directive_id="cmd-gold")
        runtime.context.user_directives = ledger

        # 1. Record bound box on current event -> pure bound zero-risk spend passes WITHOUT verbatim PLAYBOOK quote.
        ev0 = runtime.context._current_ref[0]
        rec_bound = runtime.execute(
            "record_asset",
            {"event": ev0, "item": "bound_recipe_box", "amount": 40, "kind": "item", "binding": "bound", "facts": "40 bound boxes"},
            "ra-1",
        )
        self.assertTrue(rec_bound.success, rec_bound.text)
        runtime.acknowledge("ra-1")

        bound_plan = {
            "event": ev0,
            "rule": "",
            "basis": "Open 1 verified bound recipe box with zero risk",
            "risk": "safe",
            "costs": [{"item": "bound_recipe_box", "binding": "bound", "balance": 40, "cost": 1, "reserve": 0}],
        }
        res_bound = runtime.execute("tap", {"x": 5, "y": 5, "intent": "spend", "spend": bound_plan}, "sp-bound")
        self.assertTrue(res_bound.success, res_bound.text)
        runtime.acknowledge("sp-bound")
        runtime.begin_turn(runtime.prepare_input(Phase.STEP, observation=runtime.session.current))

        # 2. Destructive risk is STILL strictly blocked even for bound items!
        ev1 = runtime.context._current_ref[0]
        rec_bound_1 = runtime.execute(
            "record_asset",
            {"event": ev1, "item": "bound_stone", "amount": 10, "kind": "item", "binding": "bound", "facts": "10 bound stones"},
            "ra-2",
        )
        self.assertTrue(rec_bound_1.success, rec_bound_1.text)
        runtime.acknowledge("ra-2")
        bad_risk = {
            "event": ev1,
            "rule": "",
            "basis": "Try risky +6 enhance with 40% destroy",
            "risk": "destruction",
            "costs": [{"item": "bound_stone", "binding": "bound", "balance": 10, "cost": 1, "reserve": 0}],
        }
        self.assertFalse(runtime.execute("tap", {"x": 8, "y": 8, "intent": "spend", "spend": bad_risk}, "sp-risk").success)

        # 3. Ordinary currency authorized by active user directive_id passes WITHOUT verbatim PLAYBOOK quote.
        rec_gold = runtime.execute(
            "record_asset",
            {"event": ev1, "item": "gold", "amount": 500000, "kind": "currency", "binding": "ordinary", "facts": "500k gold"},
            "ra-3",
        )
        self.assertTrue(rec_gold.success, rec_gold.text)
        runtime.acknowledge("ra-3")
        dir_plan = {
            "event": ev1,
            "rule": "Spend ordinary gold",
            "directive_id": d["id"],
            "basis": "Crafting gear per active human directive, large gold reserve remains",
            "risk": "safe",
            "costs": [{"item": "gold", "binding": "ordinary", "balance": 500000, "cost": 30000, "reserve": 100000}],
        }
        res_dir = runtime.execute("tap", {"x": 12, "y": 12, "intent": "spend", "spend": dir_plan}, "sp-dir")
        self.assertTrue(res_dir.success, res_dir.text)
        runtime.acknowledge("sp-dir")
        runtime.begin_turn(runtime.prepare_input(Phase.STEP, observation=runtime.session.current))

        # 4. Tradable asset is STILL strictly blocked even with directive_id!
        ev2 = runtime.context._current_ref[0]
        rec_tradable = runtime.execute(
            "record_asset",
            {"event": ev2, "item": "gem", "amount": 20, "kind": "currency", "binding": "tradable", "facts": "20 gems"},
            "ra-4",
        )
        self.assertTrue(rec_tradable.success, rec_tradable.text)
        runtime.acknowledge("ra-4")
        tradable_plan = {
            "event": ev2,
            "rule": "Spend ordinary gold",
            "directive_id": d["id"],
            "basis": "Attempt spending tradable currency",
            "risk": "safe",
            "costs": [{"item": "gem", "binding": "tradable", "balance": 20, "cost": 5, "reserve": 0}],
        }
        self.assertFalse(runtime.execute("tap", {"x": 14, "y": 14, "intent": "spend", "spend": tradable_plan}, "sp-trad").success)

    def test_auditor_sees_user_directives_and_preserves_diagnosis_on_aligned_safe_spend(self) -> None:
        run_dir = self.root / "active"
        (run_dir / "run").mkdir(parents=True, exist_ok=True)
        (run_dir / "run/manifest.json").write_text(json.dumps({"goal": GOAL}), encoding="utf-8")
        ledger = UserDirectiveLedger(run_dir / "control")
        ledger.add("Craft higher tier equipment", directive_id="cmd-craft")

        effective_goal = auditor._read_goal(run_dir)
        self.assertIn("Craft higher tier equipment", effective_goal)
        self.assertIn("cmd-craft", effective_goal)

        # Aligned bound spend proposal preserves diagnosis and passes _proposals without verbatim PLAYBOOK quote.
        payload = {
            "diagnosis": "Combat stalled; opening 1 bound box to unlock crafting.",
            "stale_or_wrong_guide_claims": [],
            "updated_guide": None,
            "directives": ["Open 1 bound recipe box and check available gear."],
            "policy_checks": [
                {
                    "kind": "outcome",
                    "decision": "aligned",
                    "spends": True,
                    "rule": "",
                    "directive_id": "cmd-craft",
                    "evidence": "event 10 shows 40 bound recipe boxes in bag",
                    "budget": [{"item": "bound_recipe_box", "binding": "bound", "balance": 40, "cost": 1, "reserve": 0}],
                }
            ],
        }
        applied = auditor.apply_audit_result(run_dir, payload, playbook_path=self.playbook_path)
        self.assertEqual(len(applied["published_directives"]), 1)
        self.assertIn("Combat stalled; opening 1 bound box", applied["instruction"])
        self.assertNotIn("Follow only applicable objectives below.", applied["instruction"])

    def test_live_view_nudge_persists_and_directive_cancel_clears(self) -> None:
        run_dir = self.root / "active"
        (run_dir / "run").mkdir(parents=True, exist_ok=True)
        (run_dir / "run/manifest.json").write_text(json.dumps({"goal": GOAL}), encoding="utf-8")
        state = live_view.RunState(run_dir, run_dir / "control")

        def post(payload: dict):
            body = json.dumps(payload).encode("utf-8")
            handler = live_view.Handler.__new__(live_view.Handler)
            handler.path = "/api/command"
            handler.headers = {"Content-Length": str(len(body))}
            handler.rfile = io.BytesIO(body)
            handler.state = state
            handler._send_json = Mock()
            handler.do_POST()
            return handler._send_json.call_args.args

        [resp] = post({"action": "nudge", "text": "Craft stronger armor"})
        self.assertTrue(resp["ok"])
        did = resp["directive"]["id"]
        snap = state.snapshot()
        self.assertEqual(len(snap["user_directives"]), 1)
        self.assertEqual(snap["user_directives"][0]["status"], "active")
        self.assertIn("Craft stronger armor", snap["charter"]["effective_goal"])

        [cancel_resp] = post({"action": "directive_cancel", "directive_id": did})
        self.assertTrue(cancel_resp["ok"])
        snap2 = state.snapshot()
        self.assertEqual(snap2["user_directives"][0]["status"], "cancelled")
        self.assertNotIn("Craft stronger armor", snap2["charter"]["effective_goal"])
        [first] = post({"action": "focus_set", "text": "先去交易所"})
        [second] = post({"action": "nudge", "text": "先清背包"})
        ledger = UserDirectiveLedger(run_dir / "control")
        self.assertEqual([d["text"] for d in ledger.active()], ["先清背包"])
        self.assertEqual(state.charter()["focus_goal"], "")
        ledger.update(first["directive"]["id"], "verified", evidence="late confirmation from previous action")
        self.assertEqual(ledger.read()[-2]["status"], "cancelled")
        [third] = post({"text": "/goal 领取每日奖励"})
        self.assertEqual(state.charter()["focus_goal"], "领取每日奖励")
        post({"action": "directive_cancel", "directive_id": second["directive"]["id"]})
        self.assertEqual([d["id"] for d in ledger.active()], [third["directive"]["id"]])
        ledger.update(third["directive"]["id"], "verified", evidence="reward confirmation was visible")
        self.assertFalse(ledger.active())
        self.assertEqual(state.charter()["focus_goal"], "")
        post({"action": "focus_set", "text": "整理材料"})
        post({"action": "focus_clear"})
        self.assertFalse(UserDirectiveLedger(run_dir / "control").active())

    def test_decimal_measurements_supported_while_rejecting_grouped_commas(self) -> None:
        parsed = measurements("event 3383 -> event 3387 exp_percent=2.9290->3.1354 source=farm")
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["metric"], "exp_percent")
        self.assertAlmostEqual(parsed[0]["before"], 2.9290)
        self.assertAlmostEqual(parsed[0]["after"], 3.1354)
        self.assertAlmostEqual(parsed[0]["delta"], 0.2064)

        int_parsed = measurements("event 1 -> event 5 gold=100->250 source=quest")
        self.assertIs(type(int_parsed[0]["before"]), int)
        self.assertEqual(int_parsed[0]["delta"], 150)

        # Thousands-grouped numbers must still be rejected.
        self.assertEqual(measurements("event 1 -> event 5 gold=1,000->2,000 source=quest"), [])
        self.assertEqual(measurements("event 1 -> event 5 gold=100->2,000 source=quest"), [])

    def test_bound_material_plus_small_ordinary_fee_passes_without_playbook_quote(self) -> None:
        runtime = self.make_runtime(turns=3)
        ev0 = runtime.context._current_ref[0]
        # Record bound upgrade stone + ordinary currency on current event
        self.assertTrue(
            runtime.execute(
                "record_asset",
                {"event": ev0, "item": "upgrade_stone", "amount": 50, "kind": "item", "binding": "bound", "facts": "50 bound stones"},
                "ra-s",
            ).success
        )
        runtime.acknowledge("ra-s")
        self.assertTrue(
            runtime.execute(
                "record_asset",
                {"event": ev0, "item": "gold", "amount": 100000, "kind": "currency", "binding": "ordinary", "facts": "100k gold"},
                "ra-g",
            ).success
        )
        runtime.acknowledge("ra-g")

        # 1. Bound stone + small (2%) ordinary gold fee -> allowed without verbatim PLAYBOOK quote (e.g. upgrading unequipped item safely)
        combo_ok = {
            "event": ev0,
            "rule": "",
            "basis": "Safely upgrade unequipped item (+0->+1, 100% safe, stays tradable) using idle bound stone + 2k fee",
            "risk": "safe",
            "costs": [
                {"item": "upgrade_stone", "binding": "bound", "balance": 50, "cost": 1, "reserve": 0},
                {"item": "gold", "binding": "ordinary", "balance": 100000, "cost": 2000, "reserve": 50000},
            ],
        }
        res = runtime.execute("tap", {"x": 6, "y": 6, "intent": "spend", "spend": combo_ok}, "sp-combo-ok")
        self.assertTrue(res.success, res.text)
        runtime.acknowledge("sp-combo-ok")
        runtime.begin_turn(runtime.prepare_input(Phase.STEP, observation=runtime.session.current))

        # 2. Bound stone + LARGE (>10%) ordinary gold fee WITHOUT playbook quote -> STILL blocked!
        ev1 = runtime.context._current_ref[0]
        self.assertTrue(
            runtime.execute(
                "record_asset",
                {"event": ev1, "item": "upgrade_stone", "amount": 49, "kind": "item", "binding": "bound", "facts": "49 bound stones"},
                "ra-s2",
            ).success
        )
        runtime.acknowledge("ra-s2")
        self.assertTrue(
            runtime.execute(
                "record_asset",
                {"event": ev1, "item": "gold", "amount": 98000, "kind": "currency", "binding": "ordinary", "facts": "98k gold"},
                "ra-g2",
            ).success
        )
        runtime.acknowledge("ra-g2")
        combo_too_big = {
            "event": ev1,
            "rule": "",
            "basis": "Attempt large 20% gold spend paired with 1 bound stone",
            "risk": "safe",
            "costs": [
                {"item": "upgrade_stone", "binding": "bound", "balance": 49, "cost": 1, "reserve": 0},
                {"item": "gold", "binding": "ordinary", "balance": 98000, "cost": 20000, "reserve": 50000},
            ],
        }
        self.assertFalse(
            runtime.execute("tap", {"x": 10, "y": 10, "intent": "spend", "spend": combo_too_big}, "sp-combo-big").success
        )

        # 3. Auditor _proposals accepts bound+small-ordinary unequipped value-add upgrade without verbatim PLAYBOOK quote
        payload = {
            "diagnosis": "Equipped items are at safe cap; upgrading unequipped item for higher trade/collection yield.",
            "directives": ["Safely upgrade unequipped item to safe cap using idle bound stone and small fee."],
            "policy_checks": [
                {
                    "kind": "outcome",
                    "decision": "aligned",
                    "spends": True,
                    "rule": "",
                    "evidence": "event 12 shows 50 idle bound stones and 100k gold; preview 100% safe and stays tradable",
                    "budget": [
                        {"item": "upgrade_stone", "binding": "bound", "balance": 50, "cost": 1, "reserve": 0},
                        {"item": "gold", "binding": "ordinary", "balance": 100000, "cost": 2000, "reserve": 50000},
                    ],
                }
            ],
        }
        accepted = auditor.checked_directives(payload, "Protect tradable items and paid currency.")
        self.assertEqual(len(accepted), 1)
        prompt = auditor.build_audit_prompt("", "", {})
        self.assertIn("unequipped/inventory items", prompt)
        self.assertIn("Trade value-add", prompt)


if __name__ == "__main__":
    unittest.main()
