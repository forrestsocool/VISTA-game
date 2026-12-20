from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from http import HTTPStatus
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from scripts import live_view
from vista.backends.binding import prepare_player, recovery_prompts, tool_interface
from vista.backends.content import ordered_content
from vista.backends.session import BackendResult, prepare_directory
from vista.benchmarks.cloudphone import auditor
from vista.benchmarks.cloudphone.environment import BrowserStep, Frame
from vista.benchmarks.cloudphone.profiles import make_experiment, make_profile
from vista.benchmarks.cloudphone.run import play_loop
from vista.benchmarks.cloudphone.session import CloudPhoneSession
from vista.core.game_memory import GameMemory, scope
from vista.core.playbook import MAX_PLAYBOOK_CHARS, Playbook
from vista.core.profiles import Phase
from vista.core.runtime import TaskRuntime

GOAL = "Complete the objective. Never spend the protected reserve."
SEED = "Verify the reserve before trading."


class StaticBrowser:
    def __init__(self) -> None:
        with io.BytesIO() as image:
            Image.new("RGB", (16, 16), "white").save(image, format="PNG")
            self.frame = Frame.from_png(image.getvalue())

    def start(self) -> BrowserStep:
        return BrowserStep((self.frame,), {})

    def act(self, name, arguments) -> BrowserStep:
        return self.start()

    def close(self) -> None:
        pass


class PlaybookTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.persistent = self.root / "state/PLAYBOOK.md"
        self.persistent.parent.mkdir()
        self.enterContext(patch.dict("os.environ", {
            "VISTA_PLAYBOOK_PATH": str(self.persistent),
            "VISTA_SEED_GUIDE_PATH": "",
        }))

    def make_runtime(self, name="active", *, backend="codex", turns=1) -> TaskRuntime:
        run_dir = self.root / name / "run"
        session = CloudPhoneSession(
            StaticBrowser(), game_id="test", goal=GOAL, max_decisions=turns
        )
        profile = make_profile(goal=GOAL, backend=backend, max_decisions=turns)
        experiment = make_experiment(
            profile,
            backend=backend,
            model="test",
            effort="low",
            url=None,
            game_id="test",
            goal=GOAL,
            viewport_width=16,
            viewport_height=16,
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

    def run_turns(self, runtime: TaskRuntime, before_action=None) -> list[str]:
        received = []
        test = self

        class Backend:
            def set_reasoning_effort(self, effort):
                pass

            def run(self, task_input):
                test.assertEqual(runtime.session.goal, GOAL)
                turn = len(received)
                received.append("\n".join(
                    block["text"] for block in ordered_content(task_input, "codex")
                    if block["type"] == "text"
                ))
                runtime.begin_turn(task_input)
                if before_action is not None:
                    before_action(turn)
                call_id = f"action-{turn}"
                test.assertTrue(runtime.execute("wait", {}, call_id).success)
                runtime.acknowledge(call_id)
                return BackendResult(0, "", "test-session", "decision_complete")

        play_loop(
            runtime.session, runtime, Backend(), control_dir=self.root / "active/control"
        )
        return received

    def test_periodic_task_survives_restart_and_only_reappears_when_due(self):
        self.enterContext(patch.dict("os.environ", {"VISTA_MEMORY_DIR": str(self.root / "memory")}))
        runtime = self.make_runtime("first")
        plan = dict(action="plan", task="delivery", objective="Check delivery window",
                    priority=2, interval_min=1440)
        result = runtime.execute("schedule_task", plan, "plan")
        self.assertTrue(result.success, result.text)
        runtime.acknowledge()
        restarted = self.make_runtime(turns=3)
        prompts = self.run_turns(restarted)
        self.assertEqual(sum("Check delivery window" in p for p in prompts), 1)
        player = self.make_runtime("third")
        check = dict(action="checked", task="delivery", event=0,
                     evidence="Parcel receipt visible", gain="2 parcels")
        self.assertFalse(player.execute("schedule_task", dict(check, event=42), "bad").success)
        player.acknowledge()
        reply = player.execute("schedule_task", check, "checked")
        self.assertTrue(reply.success, reply.text)
        player.acknowledge()
        self.assertTrue(player.execute("schedule_task", plan, "replan").success)
        memory = player.context.game_memory
        self.assertIn("2 parcels", memory.agenda.summary())
        self.assertEqual(memory.agenda.reminder(), "")
        with patch("time.time", return_value=time.time() + 86401):
            self.assertIn("Check delivery window", memory.agenda.reminder())

    def test_blocked_task_waits_for_evidence_even_across_deadlines(self):
        self.enterContext(patch.dict("os.environ", {"VISTA_MEMORY_DIR": str(self.root / "memory")}))
        runtime = self.make_runtime()
        agenda = runtime.context.game_memory.agenda
        agenda.update(dict(action="plan", task="gate", objective="Open dock", interval_min=60))
        receipt = dict(action="blocked", task="gate", event=0, evidence="Level too low",
                       watch=[{"key": "hero/level", "at_least": 40}, {"key": "asset:pass", "was": "0"}])
        result = runtime.execute("schedule_task", receipt, "block")
        self.assertTrue(result.success, result.text)
        with patch("time.time", return_value=time.time() + 90000):
            second = self.make_runtime("later")
            memory = second.context.game_memory
            self.assertIn("BLOCKED", memory.agenda.summary())
            row = dict(topic="Hero", field="level", value="39", event=0, evidence="Level counter", state="snapshot")
            memory.record_fact(row)
            memory.record_fact(dict(row, state="unknown", value=""))
            memory.observe(dict(item="Pass", binding="bound", amount=0, event=0, facts="Empty"))
            self.assertFalse(memory.agenda.reminder())
            memory.record_fact(dict(row, value="40"))
            self.assertIn("Open dock", memory.agenda.reminder())
            self.assertNotIn("BLOCKED", memory.agenda.summary())

    def test_market_review_requires_listing_sync_and_cannot_close_via_todo(self):
        player = self.make_runtime()
        agenda = player.context.game_memory.agenda
        agenda.update(dict(action="plan", task="prices", objective="Compare current sale prices",
                           interval_min=1440, priority=1, proof="reprice"))
        agenda.reconcile(player.context.audit_todos, promote=True)
        receipt = dict(action="checked", task="prices", event=0,
                       evidence="Personal transaction history empty. Keep all listings.")
        result = player.execute("schedule_task", receipt, "close")
        self.assertFalse(result.success)
        self.assertIn("sync_listings", result.text)
        player.acknowledge()
        result = player.execute("update_audit_todo", dict(todo_id="A0-1", status="verified",
            evidence="event 0: personal history empty"), "bypass")
        self.assertFalse(result.success)
        self.assertIn("DUE", agenda.summary())
        self.assertEqual(player.context.audit_todos.read()[0]["status"], "open")

    def test_listing_snapshots_reconcile_changed_stacks_without_inventing_sales(self):
        player = self.make_runtime(turns=8)
        agenda = player.context.game_memory.agenda
        agenda.update(dict(action="plan", task="offers", objective="Check offers", interval_min=180,
                           proof="listings"))
        stack = dict(lot="old", item="linen", quantity=19, amount=19, currency="coin", status="listed")
        other = dict(stack, item="silk", lot="stable", quantity=1)
        def sync(event, rows, total, market="default"):
            result = player.execute("sync_listings", dict(event=event, rows=rows, total=total,
                market=market, complete=len(rows) == total), str(time.monotonic_ns()))
            player.acknowledge()
            return result
        def advance():
            player.execute("wait", {}, str(time.monotonic_ns()))
            player.acknowledge()
            player.begin_turn(player.prepare_input(Phase.STEP))
        self.assertFalse(sync(2, [stack], 1).success)
        result = sync(0, [stack, other], 2)
        self.assertTrue(result.success, result.text)
        self.assertTrue(sync(0, [stack, other], 2).success)
        self.assertFalse(sync(0, [], 0).success)
        advance()
        self.assertTrue(sync(1, [other], 2).success)
        self.assertNotIn("unseen", agenda.summary())
        check = dict(action="checked", task="offers", evidence="visible seller grid")
        with self.assertRaises(ValueError):
            agenda.update(dict(check, event=1))
        advance()
        pending = dict(stack, lot="new", quantity=20, amount=20, status="pending")
        self.assertFalse(sync(2, [pending, dict(stack, item="silk")], 2).success)
        self.assertNotIn("pending", agenda.summary())
        self.assertTrue(sync(2, [other, pending], 2).success)
        agenda.update(dict(check, event=2))
        self.assertIn("x20 last seen pending", agenda.summary())
        self.assertIn("x19 last seen unseen", agenda.summary())
        self.assertNotIn("sold", agenda.summary())
        self.assertTrue(sync(2, [], 0, market="different").success)
        self.assertIn("x1 last seen listed", agenda.summary())

    def test_repricing_needs_every_active_lots_market_unit_price(self):
        self.enterContext(patch.dict("os.environ", {"VISTA_MEMORY_DIR": str(self.root / "memory")}))
        player = self.make_runtime(turns=8)
        agenda = player.context.game_memory.agenda
        agenda.update(dict(action="plan", task="review", objective="Review offers",
                           interval_min=1440, proof="reprice"))
        def call(tool, **fields):
            result = player.execute(tool, fields, str(time.monotonic_ns()))
            player.acknowledge()
            return result
        def advance():
            self.assertTrue(call("wait").success)
            player.begin_turn(player.prepare_input(Phase.STEP))
        row = dict(lot="one", item="linen +1", quantity=10, amount=25, currency="coin")
        second = dict(row, lot="two", item="linen +2")
        rows = [dict(x, status="listed") for x in (row, second)]
        rows.append(dict(row, lot="waiting", status="pending"))
        self.assertTrue(call("sync_listings", rows=rows, total=3, event=0, complete=True).success)
        receipt = dict(action="checked", task="review", evidence="Read history, no sales")
        self.assertFalse(call("schedule_task", event=0, **receipt).success)
        advance()
        quote = dict(stage="priced", source="market_last_sale", event=1, unit_price="2.50",
                     evidence="Completed sale per unit 2.50", **row)
        for bad in (dict(source="personal_history"), dict(source="asking"), dict(item="linen"),
                    dict(currency="token"), dict(quantity=1), dict(unit_price="0")):
            self.assertFalse(call("record_trade", **{**quote, **bad}).success)
        result = call("record_trade", **quote)
        self.assertTrue(result.success, result.text)
        incomplete = call("schedule_task", event=1, **receipt)
        self.assertFalse(incomplete.success)
        self.assertIn("two", incomplete.text)
        advance()
        self.assertTrue(call("record_trade", **{**quote, **second, "event": 2}).success)
        advance()
        rows[0]["amount"] = 24
        self.assertTrue(call("sync_listings", rows=rows, total=3, event=3, complete=True).success)
        done = call("schedule_task", event=3, **dict(receipt, evidence="Both compared"))
        self.assertTrue(done.success, done.text)
        with patch("time.time", return_value=time.time() + 1801):
            self.assertFalse(call("schedule_task", event=3, **receipt).success)
        self.assertIn("2.50", agenda.summary())
        self.assertEqual(agenda.summary().count("last seen listed"), 2)
        restarted = self.make_runtime("later")
        with self.assertRaises(ValueError):
            restarted.context.game_memory.agenda.update(dict(receipt, event=0))

    def test_upgrade_legacy_price_task_and_retry_without_false_completion(self):
        player = self.make_runtime(turns=3)
        agenda = player.context.game_memory.agenda
        plan = dict(action="plan", task="compare", objective="Review market prices",
                    priority=1, interval_min=1440)
        agenda.update(plan)
        agenda.update(dict(action="checked", task="compare", event=0, evidence="No personal trades"))
        agenda.update(dict(plan, proof="reprice"))
        self.assertIn("proof=reprice", agenda.summary())
        self.assertIn("DUE", agenda.summary())
        agenda.reconcile(player.context.audit_todos, promote=True)
        player.execute("wait", {}, "wait")
        player.acknowledge()
        player.begin_turn(player.prepare_input(Phase.STEP))
        result = player.execute("schedule_task", dict(action="retry", task="compare", event=1,
            evidence="Market detail is offline"), "retry")
        self.assertTrue(result.success, result.text)
        self.assertIn("INCOMPLETE", agenda.summary())
        self.assertEqual(player.context.audit_todos.read()[0]["status"], "blocked")
        with patch("time.time", return_value=time.time() + 1801):
            self.assertIn("DUE", agenda.summary())

    def test_reprice_preflight_keeps_working_order_when_target_cannot_be_listed(self):
        player = self.make_runtime(turns=5)
        def call(tool, **fields):
            result = player.execute(tool, fields, str(time.monotonic_ns()))
            player.acknowledge()
            return result
        row = dict(lot="active", item="cloth", quantity=2, amount=25, currency="coin")
        self.assertTrue(call("sync_listings", rows=[dict(row, status="listed")], event=0,
                             complete=True, total=1).success)
        self.assertTrue(call("wait").success)
        player.begin_turn(player.prepare_input(Phase.STEP))
        plan = dict(lot="active", target_total=18, minimum_total=20, currency="coin",
                    quantity=2, basis="Seller minimum total 20 and confirmed fees", event=1)
        def attempt(**changes):
            return call("tap", x=2, y=2, intent="reprice", reprice={**plan, **changes})
        self.assertFalse(attempt(target_total=21).success)
        self.assertTrue(call("record_trade", **row, event=1, stage="priced", unit_price="10",
                             source="market_last_sale", evidence="Latest price per unit").success)
        self.assertIn("minimum", attempt().text)
        self.assertFalse(call("tap", x=2, y=2, intent="ui").success)
        self.assertFalse(attempt(target_total=21, quantity=1).success)
        self.assertFalse(attempt(target_total=21, event=0).success)
        self.assertEqual(player.session.decisions, 1)
        result = attempt(target_total=21)
        self.assertTrue(result.success, result.text)
        player.begin_turn(player.prepare_input(Phase.STEP))
        self.assertFalse(call("tap", x=4, y=4, intent="spend").success)
        self.assertFalse(attempt(target_total=21, event=2).success)
        self.assertTrue(call("record_trade", **dict(row, amount=18), stage="cancelled", event=2,
                             evidence="Cancelled original order").success)
        self.assertIn("cancelled 25 coin", player.context.game_memory.agenda.summary())

    def test_complete_snapshot_recovers_only_unique_exact_lot_keys(self):
        player = self.make_runtime(turns=4)
        row = dict(item="cloth", lot="old", quantity=2, amount=25, currency="coin", status="listed")
        def sync(event, rows):
            result = player.execute("sync_listings", dict(event=event, complete=True, rows=rows,
                total=len(rows)), str(time.monotonic_ns()))
            player.acknowledge()
            return result
        self.assertTrue(sync(0, [row]).success)
        player.execute("wait", {}, "advance")
        player.acknowledge()
        player.begin_turn(player.prepare_input(Phase.STEP))
        result = sync(1, [dict(row, lot="invented")])
        self.assertFalse(result.success)
        self.assertIn("old", result.text)
        self.assertTrue(sync(1, [row]).success)
        self.assertNotIn("unseen", player.context.game_memory.agenda.summary())

    def test_trade_needs_ordered_evidence_and_a_matching_settlement_delta(self):
        self.enterContext(patch.dict("os.environ", {"VISTA_MEMORY_DIR": str(self.root / "memory")}))
        player = self.make_runtime(turns=6)
        lot = dict(lot="pier-47", item="linen", quantity=2, event=0, evidence="Linen stack visible")
        def call(tool, **kw):
            result = player.execute(tool, kw, str(time.monotonic_ns()))
            player.acknowledge()
            return result
        def trade(stage, **kw):
            return call("record_trade", **{**lot, "stage": stage, **kw})
        self.assertFalse(trade("sold").success)
        self.assertTrue(trade("acquired").success)
        self.assertTrue(trade("tradable", evidence="Eligible for sale").success)
        self.assertFalse(trade("listed").success)
        price = dict(currency="coin", amount=30, evidence="Recent sale confirmed")
        self.assertFalse(trade("priced", **price).success)
        self.assertTrue(trade("priced", source="market_last_sale", unit_price="15", **price).success)
        self.assertFalse(trade("listed", **price).success)
        def advance():
            self.assertTrue(call("wait").success)
            player.begin_turn(player.prepare_input(Phase.STEP))
            lot["event"] += 1
        advance()
        self.assertTrue(trade("listed", **price).success)
        self.assertFalse(trade("sold", **price).success)
        advance()
        self.assertFalse(trade("income_verified", **price).success)
        self.assertTrue(trade("sold", **price).success)
        stack = dict(item="coin", kind="currency", binding="ordinary", facts="Wallet visible")
        self.assertTrue(call("record_asset", event=2, amount=20, **stack).success)
        advance()
        payout = dict(currency="coin", amount=27, event=3, evidence="Payout receipt 27 net")
        self.assertFalse(trade("settled", **dict(payout, amount=50)).success)
        self.assertTrue(trade("settled", **payout).success)
        self.assertFalse(trade("income_verified", before_event=2, **payout).success)
        self.assertTrue(call("record_asset", event=3, amount=47, **stack).success)
        verified = trade("income_verified", before_event=2, **payout)
        self.assertTrue(verified.success, verified.text)
        restarted = self.make_runtime("later")
        self.assertIn("income_verified", restarted.context.game_memory.agenda.summary())

    def test_visible_reset_and_early_unlock_can_both_trigger_recheck(self):
        runtime = self.make_runtime()
        memory = runtime.context.game_memory
        agenda = memory.agenda
        agenda.update(dict(action="plan", task="window", objective="Review remaining uses", interval_min=1440))
        agenda.update(dict(action="plan", task="access", objective="Check license", interval_min=10080))
        agenda.update(dict(action="checked", task="window", event=0,
                           evidence="Resets in 42 minutes", next_in_min=42))
        agenda.update(dict(action="checked", task="access", event=0,
                           evidence="Rank badge currently 3", watch=[dict(key="hero/rank", was="3")]))
        self.assertFalse(agenda.reminder())
        memory.record_fact(dict(topic="Hero", field="rank", state="snapshot", value="4",
                                event=1, evidence="Rank badge 4"))
        self.assertIn("Check license", agenda.reminder())
        with patch("time.time", return_value=time.time() + 43 * 60):
            self.assertIn("Review remaining uses", agenda.reminder())

    def test_auditor_and_player_share_schedule_and_late_plans_cannot_unblock(self):
        self.enterContext(patch.dict("os.environ", {"VISTA_MEMORY_DIR": str(self.root / "memory")}))
        self.persistent.write_text("Check harbor daily.")
        runtime = self.make_runtime()
        agenda = runtime.context.game_memory.agenda
        plan = dict(task="harbor", objective="Check harbor", interval_min=1440, priority=1)
        review = {"schedules": [plan, {}], "directives": [
            {"objective": "Visit dock", "task": "harbor"}, {"objective": "Finish route"}]}
        with (
            patch.object(auditor, "load_provider_env", return_value=("https://example.invalid", "test")),
            patch.object(auditor, "capture_audit_images", return_value=[("full_screen", b"test")]),
            patch.object(auditor, "call_dsh_headless", return_value=(json.dumps(review), {})) as dsh,
        ):
            auditor.run_audit_once(self.root / "active", goal_text=GOAL, dry_run=True)
            self.assertEqual(agenda.summary(), "")
            auditor.run_audit_once(self.root / "active", goal_text=GOAL)
            self.assertIn("Check harbor", agenda.summary())
            agenda.update(dict(action="blocked", task="harbor", event=0, evidence="No license",
                               watch=[dict(key="dock/permit", was="none")]))
            review["directives"][0]["objective"] = "Retry dock"
            dsh.return_value = (json.dumps(review), {})
            applied = auditor.run_audit_once(self.root / "active", goal_text=GOAL)
            self.assertIn("BLOCKED", dsh.call_args.args[4])
            self.assertNotIn("Retry dock", applied["instruction"])
            self.assertNotIn("Visit dock", applied["instruction"])
            self.assertIn("BLOCKED", agenda.summary())

    def test_checked_receipt_closes_only_linked_observation(self):
        runtime = self.make_runtime()
        ledger = runtime.context.audit_todos
        agenda = runtime.context.game_memory.agenda
        for key in ("dock", "route"):
            agenda.update(dict(action="plan", task=key, objective="Check " + key, interval_min=60))
        ledger.publish("review", ["Inspect dock", "Acquire pass"], kinds=["observation", "outcome"],
                       tasks=["dock", "route"], snapshot=[])
        for key in ("dock", "route"):
            result = runtime.execute("schedule_task", dict(action="checked", task=key,
                event=0, evidence="Harbor access confirmed"), key)
            self.assertTrue(result.success, result.text)
            runtime.acknowledge()
        self.assertEqual([row["status"] for row in ledger.read()], ["verified", "open"])

    def test_due_top_priority_keeps_a_slot_if_review_omits_it(self):
        self.enterContext(patch.dict("os.environ", {"VISTA_MEMORY_DIR": str(self.root / "memory")}))
        runtime = self.make_runtime()
        agenda = runtime.context.game_memory.agenda
        agenda.update(dict(action="plan", task="license", objective="Inspect remaining licenses",
                           priority=1, interval_min=60))
        ledger = runtime.context.audit_todos
        for _ in range(2):
            auditor.apply_audit_result(self.root / "active", {"directives": ["Other work"],
                                        "audit_todo_receipts": ledger.read()})
        self.assertEqual([t.get("task") for t in ledger.read()].count("license"), 1)
        self.assertEqual(ledger.read()[0]["task"], "license")
        reply = runtime.execute("schedule_task", dict(action="blocked", task="License (locked)",
            objective="Inspect remaining licenses", event=0, evidence="No permit active",
            watch=[dict(key="hero/permit", was="none")]), "locked")
        self.assertTrue(reply.success, reply.text)
        self.assertIn("[license BLOCKED]", agenda.summary())
        self.assertEqual(ledger.read()[0]["status"], "blocked")

    def test_startup_seeds_both_copies_and_delivers_initial_prompt(self) -> None:
        self.persistent.write_text(SEED + "\n", encoding="utf-8")
        runtime = self.make_runtime()
        self.assertEqual(len(runtime.context.playbook.copies), 2)
        for copy in runtime.context.playbook.copies:
            self.assertEqual(copy.read_text(encoding="utf-8"), SEED)
        [prompt] = self.run_turns(runtime)
        self.assertIn(SEED, prompt)
        self.assertIn("top-level goal and all its safety rules first", prompt)
        self.assertIn(GOAL, runtime.experiment.profile.prompts.system)

    def test_inbox_append_dedup_replace_clear_and_restart_preserve_goal(self) -> None:
        self.persistent.write_text(SEED, encoding="utf-8")
        runtime = self.make_runtime(turns=5)
        controls = live_view.ControlStore(self.root / "active/control")
        block = "Check eligibility.\n\nRecord visible confirmation."
        replacement = "/goal This line is playbook content.\nReview the current state."
        commands = [
            f"/playbook {block}",
            f"/playbook  {block}  ",
            f"/playbook --replace\n{replacement}",
            "/playbook --clear",
        ]
        controls.append("playbook", commands[0])

        def before_action(turn):
            expected = [f"{SEED}\n\n{block}"] * 2 + [replacement, "", ""]
            for path in runtime.context.playbook.paths:
                self.assertEqual(path.read_text(encoding="utf-8"), expected[turn])
            if turn == 2:
                restarted = self.make_runtime("replacement-restart")
                for copy in restarted.context.playbook.copies:
                    self.assertEqual(copy.read_text(encoding="utf-8"), replacement)
            if turn < 3:
                controls.append("playbook", commands[turn + 1])

        prompts = self.run_turns(runtime, before_action)
        self.assertEqual(prompts[1].count(block), 1)
        self.assertIn(replacement, prompts[2])
        self.assertNotIn(SEED, prompts[2])
        self.assertIn("The human cleared PLAYBOOK.md", prompts[3])
        self.assertNotIn(replacement, prompts[3])
        self.assertEqual(runtime.session.goal, GOAL)
        events = (runtime.artifacts.root / "events.jsonl").read_text(encoding="utf-8")
        updates = [event for event in map(json.loads, events.splitlines())
                   if event["event"] == "playbook_updated"]
        self.assertEqual([event["operation"] for event in updates], ["append", "append", "replace", "clear"])
        self.assertEqual(self.make_runtime("clear-restart").context.playbook.read(), "")

    def test_append_limit_and_exact_block_matching_without_persistent_path(self) -> None:
        playbook = Playbook(None, (self.root / "visible/PLAYBOOK.md", self.root / "context/PLAYBOOK.md"))
        self.assertEqual(playbook.update("append", "Use a checklist."), "Use a checklist.")
        self.assertEqual(playbook.update("append", "checklist."), "Use a checklist.\n\nchecklist.")
        limit = "册" * MAX_PLAYBOOK_CHARS
        self.assertEqual(playbook.update("replace", limit), limit)
        with self.assertRaisesRegex(ValueError, str(MAX_PLAYBOOK_CHARS)):
            playbook.update("append", "Another block")
        for path in playbook.copies:
            self.assertEqual(path.read_text(encoding="utf-8"), limit)
        self.assertEqual(playbook.update("clear", ""), "")

    def test_staging_failure_leaves_existing_playbook_unchanged(self) -> None:
        self.persistent.write_text(SEED, encoding="utf-8")
        invalid = self.root / "invalid/PLAYBOOK.md"
        invalid.mkdir(parents=True)
        mirror = self.root / "mirror/PLAYBOOK.md"
        mirror.parent.mkdir()
        mirror.write_text(SEED, encoding="utf-8")
        playbook = Playbook(self.persistent, (invalid, mirror))
        with self.assertRaises(IsADirectoryError):
            playbook.update("replace", "New SOP.")
        self.assertEqual(self.persistent.read_text(encoding="utf-8"), SEED)
        self.assertEqual(mirror.read_text(encoding="utf-8"), SEED)

    def test_read_tool_and_guide_writes_cannot_change_playbook(self) -> None:
        self.persistent.write_text(SEED, encoding="utf-8")
        with patch.dict("os.environ", {"VISTA_SEED_GUIDE_PATH": str(self.persistent)}):
            runtime = self.make_runtime()
            interface = tool_interface(runtime, "codex")
            definitions = [item for item in interface.definitions if "playbook" in item["name"]]
            self.assertEqual([item["name"] for item in definitions], ["read_playbook"])
            self.assertTrue(definitions[0]["annotations"]["readOnlyHint"])
            executor = interface.executor
            self.assertEqual(executor.execute("read_playbook", {}, "read").text, SEED)
            self.assertFalse(executor.execute("read_playbook", {"content": "edit"}, "invalid").success)
            self.assertFalse(executor.execute("write_playbook", {"content": "edit"}, "write").success)
            self.assertTrue(executor.execute("write_guide", {"content": "New notes."}, "guide").success)
            runtime.acknowledge("guide")
            runtime.context.request_compact_checkpoint(reason="test handoff")
            checkpoint = {"guide": "Checkpoint notes.", "working_memory": "Continue observing."}
            self.assertTrue(executor.execute("save_compact_checkpoint", checkpoint, "checkpoint").success)
        for path in runtime.context.playbook.paths:
            self.assertEqual(path.read_text(encoding="utf-8"), SEED)

    def test_recall_after_repeated_checkpoint_and_restart(self):
        seed = self.root / "state/GUIDE.md"
        seed.write_text("## Equipment\nRing risk 40%\n" + "long note " * 3000)
        self.enterContext(patch.dict("os.environ", {
            "VISTA_SEED_GUIDE_PATH": str(seed),
            "VISTA_MEMORY_DIR": str(self.root / "memory"),
        }))
        runtime = self.make_runtime()
        for i in range(3):
            runtime.context.request_compact_checkpoint(reason="handoff")
            runtime.begin_turn(runtime.prepare_input(Phase.CHECKPOINT))
            args = {"guide": f"Status {i}", "working_memory": "Inspect ring"}
            self.assertTrue(runtime.execute("save_compact_checkpoint", args, str(i)).success)
            runtime.acknowledge(str(i))
            recovery = runtime.context.begin_compact_recovery()
            prompt = recovery_prompts(runtime).compact(recovery)
            self.assertIn("Equipment", prompt)
            self.assertNotIn("long note " * 800, prompt)
            runtime.context.complete_compact_recovery(recovery)
        restarted = self.make_runtime("second")
        result = restarted.execute("read_guide", {"query": "ring"}, "r")
        self.assertTrue(result.success, result.text)
        self.assertEqual(result.text.count("Ring risk 40%"), 1)
        self.assertLessEqual(len(result.text.encode()), 4096)
        self.assertIn("Status 2", seed.read_text())

    def test_feature_entry_and_confirmation_recall_without_manual_query(self):
        self.enterContext(patch.dict("os.environ", {"VISTA_MEMORY_DIR": str(self.root / "memory")}))
        runtime = self.make_runtime(turns=8)
        memory = runtime.context.game_memory
        memory.archive("## Harbor\nPier gate needs ticket A.\n## Elsewhere\nIgnore me.")
        memory.archive("## Token\nToken has separate locked stacks.")
        entered = runtime.execute("tap", dict(x=2, y=3, intent="ui", topic="Harbor"), "enter")
        self.assertTrue(entered.success, entered.text)
        self.assertIn("ticket A", entered.text)
        self.assertNotIn("Ignore me", entered.text)
        runtime.acknowledge()
        runtime.begin_turn(runtime.prepare_input(Phase.STEP))
        cost = dict(item="Token", binding="ordinary", balance=90, cost=10, reserve=80)
        spend = dict(rule="", event=1, basis="10 on preview", risk="safe", costs=[cost])
        attempt = runtime.execute("tap", dict(x=2, y=3, intent="spend", spend=spend), "buy")
        self.assertFalse(attempt.success)
        self.assertIn("separate locked stacks", attempt.text)
        self.assertEqual(runtime.session.decisions, 1)

    def test_fact_history_survives_unknown_conflict_and_rewrite(self):
        self.enterContext(patch.dict("os.environ", {"VISTA_MEMORY_DIR": str(self.root / "memory")}))
        runtime = self.make_runtime()
        row = dict(topic="Harbor", field="entry", value="visited", state="verified",
                   event=0, evidence="Pier title visible")
        def record(**changes):
            result = runtime.execute("record_fact", {**row, **changes}, str(changes))
            runtime.acknowledge()
            return result
        self.assertFalse(record(event=999).success)
        self.assertTrue(record().success)
        self.assertTrue(record(field="boats", value="3 ships", state="snapshot").success)
        runtime = self.make_runtime("second")
        self.assertTrue(record(state="unknown", value="", evidence="not checked").success)
        memory = runtime.context.game_memory
        hot = memory.hot("Harbor unchecked" + "?" * 9000)
        self.assertIn("visited", hot)
        self.assertIn("3 ships", hot)
        self.assertIn("active", hot)
        self.assertIn("pending", hot)
        self.assertTrue(record(value="closed", evidence="Locked overlay").success)
        lookup = runtime.execute("read_guide", {"query": "Harbor"}, "query").text
        for key in ("conflict", "visited", "closed", "Pier title visible", "Locked overlay"):
            self.assertIn(key, lookup)

    def test_assets_require_current_evidence_and_keep_binding_separate(self):
        self.enterContext(patch.dict("os.environ", {"VISTA_MEMORY_DIR": str(self.root / "memory")}))
        runtime = self.make_runtime()
        row = {"item": "violet ring", "kind": "equipment", "binding": "bound",
               "event": 0, "amount": 1, "facts": "+5 E, destruction risk 40%"}
        self.assertFalse(runtime.execute("record_asset", dict(row, event=42), "x").success)
        runtime.acknowledge("x")
        for i, binding in enumerate(("bound", "unknown")):
            result = runtime.execute("record_asset", dict(row, binding=binding), f"a{i}")
            self.assertTrue(result.success, result.text)
            runtime.acknowledge()
        restarted = self.make_runtime("second")
        text = restarted.execute("read_guide", {"query": "violet"}, "lookup").text
        self.assertIn("40%", text)
        self.assertIn("bound", text)
        self.assertIn("unknown", text)
        self.assertIn("active", text)

    def test_live_spend_checks_reserve_policy_and_current_event_before_input(self):
        self.enterContext(patch.dict("os.environ", {"VISTA_MEMORY_DIR": str(self.root / "memory")}))
        self.persistent.write_text("Reserve enough for the next item.")
        runtime = self.make_runtime(turns=10)
        cost = dict(item="coin", binding="ordinary", balance=440, cost=400, reserve=100)
        plan = dict(event=0, rule="Reserve enough", basis="Recipe 100, first slot",
                    risk="safe", costs=[cost])
        def attempt(key, **changes):
            return runtime.execute("tap", {"x": 1, "y": 2, "intent": "spend",
                                           "spend": {**plan, **changes}}, key)
        self.assertIn("reserve", attempt("low").text.lower())
        for name in ("tap", "long_press"):
            retry = runtime.execute(name, {"x": 3, "y": 4, "intent": "ui"}, name)
            self.assertFalse(retry.success)
        double = runtime.execute("tap_sequence", {"steps": [{"x": 3, "y": 4}] * 2}, "sequence")
        self.assertFalse(double.success)
        cost["cost"] = 200
        self.assertFalse(attempt("other", rule="imagined policy").success)
        self.assertFalse(attempt("duplicate", costs=[cost, cost]).success)
        self.assertFalse(attempt("risk", risk="unknown").success)
        self.assertFalse(attempt("stale", event=1).success)
        self.assertFalse(attempt("protected", costs=[dict(cost, binding="tradable")]).success)
        self.assertFalse(runtime.execute("tap", {"x": 1, "y": 2}, "missing").success)
        self.assertEqual(runtime.session.decisions, 0)
        record = runtime.execute("record_asset", dict(event=0, item="coin", amount=440,
            kind="currency", binding="ordinary", facts="440 coins in inventory"), "balance")
        self.assertTrue(record.success, record.text)
        runtime.acknowledge()
        runtime.context.game_memory.archive("## Workshop\nCheck item tier on preview.")
        args = dict(x=1, y=2, intent="spend", spend=plan, topic="Workshop")
        preflight = runtime.execute("tap", args, "review")
        self.assertFalse(preflight.success)
        self.assertIn("Check item tier", preflight.text)
        self.assertEqual(runtime.session.decisions, 0)
        success = runtime.execute("tap", args, "ok")
        self.assertTrue(success.success, success.text)
        self.assertEqual(runtime.session.decisions, 1)

    def test_sparse_review_preserves_specific_goals_and_counts_only_accepted_work(self):
        self.enterContext(patch.dict("os.environ", {"VISTA_MEMORY_DIR": str(self.root / "memory")}))
        self.persistent.write_text("No spending.")
        runtime = self.make_runtime()
        ledger = runtime.context.audit_todos
        ledger.publish("old", ["Finish route"])
        review = auditor.parse_audit_response(json.dumps({"directives": [
            "打开升级小助手，不购买强化石", "[A99-1] stale reference",
            {"objective": "Check recipe", "kind": "observation", "next": "Read tooltip",
             "verify": "Recipe name visible"},
        ]}))
        review["audit_todo_receipts"] = ledger.read()
        applied = auditor.apply_audit_result(self.root / "active", review)
        saved = json.loads(Path(applied["audit_path"]).read_text())
        self.assertEqual(len(saved["published_directives"]), 2)
        self.assertEqual(len(ledger.read()), 3)
        self.assertIn("不购买强化石", applied["instruction"])
        self.assertNotIn("Inspect the current objective", applied["instruction"])
        self.assertNotIn("stale reference", applied["instruction"])
        self.assertIn("No spending authority", applied["instruction"])
        self.assertEqual(saved["audit_status"], "success")

    def test_policy_blocks_conflicting_audit_without_overwriting_current_guide(self):
        self.enterContext(patch.dict("os.environ", {"VISTA_MEMORY_DIR": str(self.root / "memory")}))
        self.persistent.write_text("Reserve materials until recipe confirmed.")
        runtime = self.make_runtime()
        runtime.context.guide_path.write_text("Current observations")
        checks = [dict(rule="Reserve materials", decision="conflict", spends=True,
                       evidence="unknown"), dict(rule="Reserve materials", decision="aligned",
                       spends=False, evidence="inspect recipe panel first")]
        response = {"diagnosis": "Spend all coins.", "stale_or_wrong_guide_claims": [],
                    "updated_guide": "Obsolete", "policy_checks": checks,
                    "directives": ["Spend all coins.", "Inspect recipe."]}
        result = auditor.parse_audit_response(json.dumps(response))
        applied = auditor.apply_audit_result(self.root / "active", result, playbook_path=self.persistent)
        self.assertNotIn("Spend all", applied["instruction"])
        self.assertIn("Inspect recipe", applied["instruction"])
        self.assertEqual(runtime.context.guide_path.read_text(), "Current observations")
        self.assertEqual(len(runtime.context.audit_todos.read()), 1)

    def test_recovered_observations_survive_direct_and_checkpoint_replacements(self):
        folder = self.root / "memory"
        folder.mkdir()
        self.enterContext(patch.dict("os.environ", {"VISTA_MEMORY_DIR": str(folder)}))
        (folder / "recovered.txt").write_text("## Historical observations\nVerified old threshold.")
        runtime = self.make_runtime()
        for i in range(2):
            text = "New local state" if i == 0 else runtime.context.guide_path.read_text()
            result = runtime.execute("write_guide", {"content": text}, f"write-{i}")
            self.assertTrue(result.success)
            runtime.acknowledge()
            self.assertEqual(runtime.context.guide_path.read_text().count("Verified old threshold."), 1)
        runtime.context.request_compact_checkpoint(reason="test")
        result = runtime.execute("save_compact_checkpoint", {"guide": "Latest", "working_memory": "Now"}, "checkpoint")
        self.assertTrue(result.success)
        self.assertIn("Verified old threshold.", runtime.context.guide_path.read_text())

    def test_game_scope_is_stable_for_edits_and_separate_for_new_heading(self):
        state = self.persistent.parent
        self.persistent.write_text("# Blue\nAvoid spending.")
        memory = GameMemory(state / scope(state), "first")
        memory.archive("## Equipment\nBlue only")
        self.persistent.write_text("# Blue\nNew target.")
        self.assertIn("Blue only", GameMemory(state / scope(state), "next").search("Blue"))
        self.persistent.write_text("# Red\nNew target.")
        self.assertNotIn("Blue only", GameMemory(state / scope(state), "next").search("Blue"))

    def test_audit_spend_requires_a_complete_feasible_budget(self):
        check = dict(rule="Keep enough", decision="aligned", spends=True,
                     evidence="current inventory, recipe cost 80")
        cost = dict(item="coins", binding="ordinary", balance=90, cost=10, reserve=80)
        for budget in (None, [], [dict(cost, reserve=81)], [dict(cost, reserve=None)], [cost]):
            payload = {"directives": ["1. Upgrade."], "policy_checks": [dict(check, budget=budget)]}
            safe = auditor.checked_directives(payload, "Keep enough for crafting.")
            self.assertEqual("1. Upgrade." in safe, budget == [cost])

    def test_free_classification_in_review_cannot_authorize_a_live_purchase(self):
        self.enterContext(patch.dict("os.environ", {"VISTA_MEMORY_DIR": str(self.root / "memory")}))
        self.persistent.write_text("Verify binding.")
        runtime = self.make_runtime()
        check = dict(rule="Verify binding", decision="aligned", spends=False,
                     evidence="Visible icon and inventory count")
        applied = auditor.apply_audit_result(self.root / "active", {
            "directives": ["Claim rewards then spend coins."], "policy_checks": [check]})
        self.assertIn("No spending authority", applied["instruction"])
        self.assertIn("Free steps only", runtime.context.active_audit_todos())
        cost = dict(item="coins", binding="ordinary", balance=90, cost=10, reserve=80)
        spend = dict(rule="Verify binding", event=0, basis=check["evidence"], risk="safe", costs=[cost])
        attempt = runtime.execute("tap", dict(x=1, y=2, intent="spend", spend=spend), "unsafe")
        self.assertFalse(attempt.success)
        self.assertIn("record_asset", attempt.text)
        self.assertEqual(runtime.session.decisions, 0)

    def test_review_reports_checks_separately_and_preserves_actionable_alternative(self):
        runtime = self.make_runtime()
        result = auditor.apply_audit_result(self.root / "active", {"directives": [
            {"objective": "Buy blindly", "spends": True, "observe": "Check recipe slot 2"},
            {"objective": "Complete route", "kind": "outcome"}]})
        self.assertNotIn("Buy blindly", result["instruction"])
        ledger = runtime.context.audit_todos
        for todo in ledger.read():
            ledger.update(dict(todo_id=todo["id"], status="verified", evidence="event 3 shows result"))
        report = auditor.apply_audit_result(self.root / "active", {
            "audit_todo_receipts": ledger.read(),
            "directives": [{"objective": "Repeat", "decision": "conflict"}]})
        self.assertEqual(report["published_directives"], [])
        self.assertEqual(report["verified_receipts"]["observation"], ["A1-1"])
        self.assertEqual(report["verified_receipts"]["outcome"], ["A1-2"])
        self.assertNotIn("Inspect the current objective", report["instruction"])

    def test_uncertain_observation_does_not_replace_an_outcome(self):
        runtime = self.make_runtime()
        ledger = runtime.context.audit_todos
        ledger.publish("old", ["Complete route"], kinds=["outcome"])
        result = auditor.apply_audit_result(self.root / "active", {
            "audit_todo_receipts": ledger.read(), "directives": [
                {"objective": "[A1-1] Read distance", "kind": "observation"},
                {"objective": "Read station name", "kind": "observation", "decision": "uncertain"},
                {"objective": "Consume", "spends": True, "budget": []}]})
        self.assertEqual(result["published_directives"], ["Read station name"])
        self.assertIn("Complete route", result["instruction"])
        self.assertNotIn("Consume", result["instruction"])

    def test_inline_partial_check_keeps_specific_read_only_step(self):
        runtime = self.make_runtime()
        applied = auditor.apply_audit_result(self.root / "active", {
            "directives": [None, {"observe": "Inspect exchange eligibility"},
                           {"objective": "Discard stock", "decision": "conflict"}]})
        self.assertEqual(applied["published_directives"], ["Inspect exchange eligibility"])
        self.assertIn("Read only", runtime.context.active_audit_todos())

    def test_every_compact_recovery_restores_current_playbook(self) -> None:
        for backend in ("codex", "claude"):
            with self.subTest(backend=backend):
                self.persistent.write_text(SEED, encoding="utf-8")
                runtime = self.make_runtime(backend, backend=backend)
                context = runtime.context
                prompts = recovery_prompts(runtime)
                executor = tool_interface(runtime, backend).executor
                for index, content in enumerate((SEED, "Use the confirmed route.", "")):
                    context.request_compact_checkpoint(reason="test handoff")
                    runtime.begin_turn(runtime.prepare_input(Phase.CHECKPOINT))
                    if backend == "codex":
                        tool = "save_compact_checkpoint"
                        args = {"guide": None, "working_memory": "Working notes."}
                    else:
                        tool = "write_working"
                        args = {"content": "Working notes."}
                    call_id = f"checkpoint-{index}"
                    self.assertTrue(executor.execute(tool, args, call_id).success)
                    runtime.acknowledge(call_id)
                    recovery = context.begin_compact_recovery()
                    self.persistent.write_text(content, encoding="utf-8")
                    prompt = prompts.compact(recovery)
                    self.assertIn("Working notes.", prompt)
                    if content:
                        self.assertIn(content, prompt)
                        self.assertIn("optional, read-only external reference tips", prompt)
                        self.assertIn("Always trust live screen observations", prompt)
                    else:
                        self.assertNotIn("<PLAYBOOK.md>", prompt)
                    self.assertEqual(self.persistent.read_text(encoding="utf-8"), content)
                    context.complete_compact_recovery(recovery)

    def test_auditor_rereads_preferred_playbook_and_protects_it_from_guide_updates(self) -> None:
        self.persistent.write_text(SEED, encoding="utf-8")
        runtime = self.make_runtime()
        run_dir = self.root / "active"
        explicit = self.root / "review/PLAYBOOK.md"
        explicit.parent.mkdir()
        explicit.write_text("Wait for visible confirmation.", encoding="utf-8")
        response = {
            "diagnosis": "The current state needs confirmation.",
            "stale_or_wrong_guide_claims": [],
            "updated_guide": "Reviewed notes.",
            "directives": ["1. Observe the current state.", "2. Confirm the result."],
        }
        with (
            patch.object(auditor, "load_provider_env", return_value=("https://example.invalid", "test")),
            patch.object(auditor, "capture_audit_images", return_value=[("full_screen", b"test")]),
            patch.object(auditor, "call_dsh_headless", return_value=(json.dumps(response), {})) as dsh,
        ):
            for path, expected in ((explicit, "Wait for visible confirmation."), (None, SEED), (explicit, "")):
                with self.subTest(path=path, expected=expected):
                    if not expected:
                        explicit.write_text("", encoding="utf-8")
                    result = auditor.run_audit_once(
                        run_dir, goal_text=GOAL, playbook_path=path, seed_guide_path=path or self.persistent
                    )
                    prompt = dsh.call_args.args[4]
                    evidence = json.loads(prompt[prompt.index("\n{\n") + 1:])
                    self.assertEqual(evidence.get("PLAYBOOK.md", ""), expected)
                    self.assertEqual("PLAYBOOK.md" in evidence, bool(expected))
                    self.assertEqual(evidence["goal"], GOAL)
                    self.assertIn("optional, read-only external reference tips", prompt)
                    self.assertIn("never mark a verified GUIDE.md observation as wrong merely because", prompt)
                    self.assertTrue(result["guide_updated"])
                    self.assertEqual((path or self.persistent).read_text(encoding="utf-8"), expected)
        self.persistent.unlink()
        self.assertEqual(Playbook.for_run(run_dir).read(), SEED)
        for copy in runtime.context.playbook.copies:
            self.assertEqual(copy.read_text(encoding="utf-8"), SEED)

    def test_auditor_harness_runs_with_write_permissions_disabled(self) -> None:
        completed = auditor.subprocess.CompletedProcess(["dsh"], 0, stdout="{}", stderr="")
        with (
            patch.object(auditor, "resolve_dsh_command", return_value=(["dsh"], False)),
            patch.object(auditor.subprocess, "run", return_value=completed) as process,
        ):
            auditor.call_dsh_headless(
                "https://example.invalid", "test", "test", "low", "Review", [],
                work_root=self.root,
            )
        command = process.call_args.args[0]
        self.assertEqual(command[command.index("--permission-mode") + 1], "read-only")
        self.assertEqual(command[command.index("--approval-policy") + 1], "never")

    def test_web_validates_command_and_accepts_multiline_unicode(self) -> None:
        state = live_view.RunState(self.root / "active", self.root / "active/control")

        def post(text):
            body = json.dumps({"text": text}).encode("utf-8")
            handler = live_view.Handler.__new__(live_view.Handler)
            handler.path = "/api/command"
            handler.headers = {"Content-Length": str(len(body))}
            handler.rfile = io.BytesIO(body)
            handler.state = state
            handler._send_json = Mock()
            handler.do_POST()
            return handler._send_json.call_args.args

        for command in ("/playbook", "/playbook --replace ", "/playbook --clear extra"):
            response, status = post(command)
            self.assertEqual(status, HTTPStatus.BAD_REQUEST)
            self.assertFalse(response["ok"])
            self.assertIn(live_view.PLAYBOOK_USAGE, response["message"])
        self.assertEqual(state.controls.list(), [])
        for command in ("/Playbook\n步骤一\n步骤二", "/playbook --replace " + "册" * MAX_PLAYBOOK_CHARS, "/playbook --clear"):
            [response] = post(command)
            self.assertTrue(response["ok"])
            self.assertEqual(response["record"]["kind"], "playbook")
            self.assertEqual(response["record"]["text"], command)
        response, status = post("/playbook " + "册" * (MAX_PLAYBOOK_CHARS + 1))
        self.assertFalse(response["ok"])
        self.assertEqual(status, HTTPStatus.BAD_REQUEST)
        self.assertEqual(len(state.controls.list()), 3)
        self.assertIn("PLAYBOOK.md", live_view.INDEX_HTML)

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "Linux launcher")
    def test_multi_launcher_gives_each_dashboard_its_own_playbook(self) -> None:
        launcher = Path(live_view.__file__).with_name("vista_multi.sh").resolve()
        # Exercise the real two-instance startup order without starting game services.
        script = r"""
        ss() { printf 'LISTEN 0 0 127.0.0.1:9222 0.0.0.0:*\n'; }
        sleep() { :; }
        pkill() { :; }
        docker() { :; }
        .() { :; }
        setsid() {
            case "$*" in
                *scripts/live_view.py*)
                    printf '%s\n' "${VISTA_PLAYBOOK_PATH:-}" >"$VISTA_ROOT/playbook-${!#}"
                    ;;
            esac
        }
        builtin source "$1" codex all
        wait
        """
        result = subprocess.run(
            ["bash", "-c", script, "test-launcher", str(launcher)],
            env={
                **os.environ,
                "VISTA_ROOT": str(self.root),
                "VISTA_PYTHON": "true",
                "VISTA_BIN": "true",
                "VISTA_AUDITOR_ENABLED": "0",
                "VISTA_INSTANCES": "m2:test-m2:8765,m3:test-m3:8766",
                "VISTA_PLAYBOOK_PATH": str(self.persistent),
                "ARC3_CODEX_BASE_URL": "https://example.invalid",
                "ARC3_CODEX_BEARER_TOKEN": "unused",
            },
            timeout=10,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for name, port in (("m2", 8765), ("m3", 8766)):
            with self.subTest(instance=name):
                self.assertEqual(
                    (self.root / f"playbook-{port}").read_text().strip(),
                    str(self.root / "runs" / f"vista-watchdog-{name}" / "PLAYBOOK.md"),
                )

    def test_pure_ui_actions_preserve_base_goal_and_expose_docs_and_analytics(self) -> None:
        runtime = self.make_runtime(turns=3)
        run_dir = self.root / "active"
        (run_dir / "run/manifest.json").write_text(json.dumps({"goal": GOAL, "model": "test-m"}), encoding="utf-8")
        (run_dir / "run/transport/visible/GUIDE.md").write_text("# 实机经验\n- 已验证坐标", encoding="utf-8")
        (run_dir / "run/transport/visible/WORKING.md").write_text("当前计划：清日常", encoding="utf-8")
        state = live_view.RunState(run_dir, run_dir / "control")

        def post_payload(payload: dict):
            body = json.dumps(payload).encode("utf-8")
            handler = live_view.Handler.__new__(live_view.Handler)
            handler.path = "/api/command"
            handler.headers = {"Content-Length": str(len(body))}
            handler.rfile = io.BytesIO(body)
            handler.state = state
            handler._send_json = Mock()
            handler.do_POST()
            return handler._send_json.call_args.args

        # 1. Pure-UI Playbook replace immediately updates disk and snapshot
        [resp] = post_payload({"action": "playbook_replace", "content": "# 参考资料\n- 宝图任务"})
        self.assertTrue(resp["ok"])
        self.assertEqual(self.persistent.read_text(encoding="utf-8"), "# 参考资料\n- 宝图任务")

        # 2. Pure-UI stage focus never overwrites base_goal, and focus_clear restores base_goal
        [resp] = post_payload({"action": "focus_set", "text": "优先清临时栏"})
        self.assertTrue(resp["ok"])
        snap1 = state.snapshot()
        self.assertEqual(snap1["charter"]["base_goal"], GOAL)
        self.assertEqual(snap1["charter"]["focus_goal"], "优先清临时栏")
        self.assertIn(GOAL, snap1["goal"])
        self.assertIn("优先清临时栏", snap1["goal"])
        self.assertIn(GOAL, auditor._read_goal(run_dir))

        [resp] = post_payload({"action": "focus_clear"})
        self.assertTrue(resp["ok"])
        snap2 = state.snapshot()
        self.assertEqual(snap2["charter"]["base_goal"], GOAL)
        self.assertEqual(snap2["charter"]["focus_goal"], "")
        self.assertEqual(snap2["goal"], GOAL)
        self.assertEqual(auditor._read_goal(run_dir), GOAL)

        # 3. Verify play_loop also preserves base_goal on transient focus & nudge
        post_payload({"action": "focus_set", "text": "测试阶段侧重"})
        post_payload({"action": "nudge", "text": "先关弹窗"})
        goals_seen = []

        def inspect_turn(_turn):
            goals_seen.append(runtime.session.goal)
            if _turn == 0:
                post_payload({"action": "focus_clear"})

        class GoalAwareBackend:
            def set_reasoning_effort(self, effort):
                pass

            def run(self, task_input):
                runtime.begin_turn(task_input)
                inspect_turn(len(goals_seen))
                cid = f"act-{len(goals_seen)}"
                runtime.execute("wait", {}, cid)
                runtime.acknowledge(cid)
                return BackendResult(0, "", "test-session", "decision_complete")

        play_loop(runtime.session, runtime, GoalAwareBackend(), control_dir=run_dir / "control")
        self.assertIn(GOAL, goals_seen[0])
        self.assertNotIn("测试阶段侧重", goals_seen[0])
        self.assertEqual([d["text"] for d in live_view.UserDirectiveLedger(run_dir / "control").active()],
                         ["先关弹窗"])
        self.assertEqual(goals_seen[1], GOAL)

        # 4. Verify documents & time-series evolution analytics populate in snapshot
        final_snap = state.snapshot()
        self.assertIn("已验证坐标", final_snap["documents"]["guide"]["content"])
        self.assertIn("清日常", final_snap["documents"]["working"]["content"])
        self.assertIn("宝图任务", final_snap["documents"]["playbook"]["content"])
        self.assertGreaterEqual(final_snap["analytics"]["overall"]["steps"], 3)
        self.assertTrue(len(final_snap["analytics"]["series"]) >= 1)
        self.assertIn("level", final_snap["analytics"]["verdict"])
