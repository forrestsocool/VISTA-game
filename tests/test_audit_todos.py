from __future__ import annotations

import io
import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from vista.backends.binding import recovery_prompts, tool_interface
from vista.backends.session import BackendResult
from vista.benchmarks.cloudphone import auditor
from vista.benchmarks.cloudphone.environment import BrowserStep, Frame
from vista.benchmarks.cloudphone.profiles import make_experiment, make_profile
from vista.benchmarks.cloudphone.run import play_loop
from vista.benchmarks.cloudphone.session import CloudPhoneSession
from vista.core.audit_todos import AuditTodoLedger, focus_todo, measurements
from vista.core.profiles import Phase
from vista.core.runtime import TaskRuntime


class Browser:
    def __init__(self) -> None:
        image = io.BytesIO()
        Image.new("RGB", (16, 16), "white").save(image, format="PNG")
        self.frame = Frame.from_png(image.getvalue())

    def start(self) -> BrowserStep:
        return BrowserStep((self.frame,), {})

    def act(self, name, arguments) -> BrowserStep:
        return self.start()

    def close(self) -> None:
        pass


class AuditTodoTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.artifact_dir = self.root / "run/artifacts"
        self.ledger = AuditTodoLedger(self.artifact_dir)
        self.control_dir = self.root / "control"

    def make_runtime(self, *, max_decisions=12, backend="codex") -> TaskRuntime:
        session = CloudPhoneSession(
            Browser(), game_id="test", goal="Complete the objective", max_decisions=max_decisions
        )
        profile = make_profile(goal=session.goal, backend=backend, max_decisions=max_decisions)
        experiment = make_experiment(
            profile,
            backend=backend,
            model="test",
            effort="low",
            url=None,
            game_id="test",
            goal=session.goal,
            viewport_width=16,
            viewport_height=16,
            input_mode="touch",
            capture_mode="auto",
            capture_selector=None,
            max_decisions=max_decisions,
        )
        runtime = TaskRuntime(session, experiment, artifact_dir=self.artifact_dir)
        self.addCleanup(runtime.close)
        return runtime

    def write_control(self, **control) -> None:
        self.control_dir.mkdir(exist_ok=True)
        with (self.control_dir / "inbox.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(control) + "\n")

    @staticmethod
    def result(*directives) -> dict:
        return {
            "diagnosis": "Review the current objective.",
            "directives": list(directives) or ["1. Inspect the current state.", "2. Confirm the result."],
            "updated_guide": None,
            "stale_or_wrong_guide_claims": [],
        }

    def test_publish_persists_ids_supersedes_unfinished_and_bounds_history(self) -> None:
        first = auditor.apply_audit_result(
            self.root, self.result("Inspect the current state.", "Record progress.", "Confirm the result.", "Observe the change.")
        )
        reopened = AuditTodoLedger(self.artifact_dir)
        todos = reopened.read()
        self.assertEqual(todos, json.loads(self.ledger.path.read_text(encoding="utf-8")))
        self.assertEqual([item["priority"] for item in todos], [1, 2, 3, 4])
        for item in todos:
            self.assertEqual(item["audit_id"], first["control"]["id"])
            self.assertEqual(item["status"], "open")
            self.assertEqual(item["defer_count"], 0)
            self.assertEqual(item["max_defers"], 3)
            self.assertIsInstance(item["created_at"], float)
            self.assertEqual(item["created_at"], item["updated_at"])
            self.assertIn(f'[{item["id"]}] {item["text"]}', first["instruction"])
        self.assertIn("observable evidence", first["control"]["text"])
        for item, status in zip(todos[1:], ("in_progress", "verified", "deferred"), strict=True):
            self.assertTrue(reopened.update({"todo_id": item["id"], "status": status, "evidence": "Observed confirmation."})["ok"])
        before_second = reopened.read()
        second = auditor.apply_audit_result(self.root, self.result())
        history = reopened.read()
        self.assertEqual([item["status"] for item in history], ["superseded", "superseded", "verified", "superseded", "open", "open"])
        self.assertEqual(history[2], before_second[2])
        self.assertEqual(history[3]["defer_count"], 1)
        self.assertEqual(history[3]["evidence"], "Observed confirmation.")
        self.assertGreaterEqual(history[3]["updated_at"], before_second[3]["updated_at"])
        self.assertEqual(history[-1]["audit_id"], second["control"]["id"])
        self.assertEqual(history[-1]["id"], "A2-2")
        for seq in range(3, 20):
            reopened.publish(f"audit-test-{seq}", ["Observe the current state.", "Confirm the result."])
        self.assertEqual(len(reopened.read()), 30)
        self.assertEqual(reopened.read()[-1]["id"], "A19-2")

    def test_live_review_reconciles_late_receipt_and_preserves_active_identity(self):
        snapshot = self.ledger.publish("first", ["Treasure", "200 rings", "Skill"])
        self.ledger.update({"todo_id": "A1-1", "status": "verified", "evidence": "event 188 15/15"})
        self.ledger.update({"todo_id": "A1-2", "status": "in_progress", "evidence": "NPC needs 4"})
        result = self.result("[A1-1] Repeat treasure", "[A1-2] Check NPC again", "Claim mail")
        result["audit_todo_receipts"] = snapshot
        applied = auditor.apply_audit_result(self.root, result)
        self.assertNotIn("Repeat treasure", applied["instruction"])
        self.assertIn("FOCUS [A1-2]", applied["instruction"])
        self.assertIn("NPC needs 4", applied["instruction"])
        self.assertTrue(self.ledger.update({"todo_id": "A1-3", "status": "verified",
                                           "evidence": "event 200 skill +1"})["ok"])

    def test_resume_after_prerequisite_and_reject_unproven_economic_gain(self):
        snapshot = self.ledger.publish("first", ["Increase activity", "Mail"])
        queue = self.ledger.publish("second", ["[after A1-1] Recheck 200 rings",
                                              "[gain:silver] Earn silver"], snapshot=snapshot)
        ring, gain = sorted((t for t in queue if t["id"].startswith("A2-")), key=lambda t: t["id"])
        self.assertFalse(self.ledger.update({"todo_id": ring["id"], "status": "verified",
                                            "evidence": "event 1 ring"})["ok"])
        reply = self.ledger.update({"todo_id": "A1-1", "status": "verified",
                                    "evidence": "event 188 activity up"})
        self.assertEqual(reply["next_focus"]["id"], ring["id"])
        for value, ok in ((104987, False), (105012, True)):
            reply = self.ledger.update({"todo_id": gain["id"], "status": "verified",
                                        "evidence": f"event 9 -> event 188 silver=104987->{value}"})
            self.assertEqual(reply["ok"], ok)

    def test_activity_checkpoint_survives_next_review_without_duplication(self):
        snapshot = self.ledger.publish("first", ["Collect a reward"])
        self.ledger.ensure_checkpoint("Check 200环 gate", "200环")
        self.ledger.publish("second", ["Claim mail"], snapshot=snapshot)
        self.ledger.ensure_checkpoint("Check 200环 gate", "200环")
        pending = [t for t in self.ledger.read() if "200环" in t["text"]]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["priority"], 1)

    def test_adjacent_gain_tag_resumes_same_workshop_objective(self):
        snapshot = self.ledger.publish("first", ["[gain:silver] 工坊"], snapshot=[])
        resumed = self.ledger.publish("second", ["[A1-1][gain:silver] 工坊采集变现"],
                                      snapshot=snapshot)
        self.assertEqual([t["id"] for t in resumed], ["A1-1"])
        self.assertEqual(resumed[0]["text"], "[gain:silver] 工坊采集变现")
        self.assertEqual(resumed[0]["gain"], "silver")

    def test_gain_uses_explicit_pair_instead_of_unrelated_context_refs(self):
        values = measurements("event 3 prep. event 10 -> event 18 ore=2->4 source=quest "
                              "(event 14 victory). event 20 → event 30 xp=7->9 source=farm")
        self.assertEqual([(v["metric"], v["frames"], v["source"]) for v in values],
                         [("ore", [10, 18], "quest"), ("xp", [20, 30], "farm")])
        self.assertFalse(measurements("event 9 -> event 1 ore=2->4 (event 12 context)"))

    def test_routine_reminders_keep_the_exact_objective_and_metric(self):
        runtime = self.make_runtime(max_decisions=3)
        self.ledger.publish("test", ["[gain:ore] Gather only free ore"], snapshot=[])
        with patch.dict(os.environ, {"VISTA_TODO_REMIND_INTERVAL": "2"}):
            received = self.run_turns(runtime, ["text", "text", "text"])
        self.assertIn("Gather only free ore", received[2])
        self.assertIn("ore=", received[2])
        self.assertNotIn("Use update_audit_todo for one objective", received[2])

    def test_dependency_plus_existing_id_does_not_clone_or_weaken_gain(self):
        old = self.ledger.publish("one", ["Gate", "[gain:ore] Mine"], snapshot=[])
        items = self.ledger.publish("two", ["[after A1-1] [A1-2] Mine in zone 2"], snapshot=old)
        self.assertEqual(len(items), 2)
        child = next(t for t in items if t["id"] == "A1-2")
        self.assertEqual(child["after"], "A1-1")
        self.assertEqual(child["text"], "[gain:ore] Mine in zone 2")
        self.assertEqual(child["gain"], "ore")
        cycle = self.ledger.publish("three", ["[after A1-2][A1-1] Loop"], snapshot=items)
        self.assertEqual(focus_todo(cycle)["id"], "A1-1")
        self.assertFalse(self.ledger.update(dict(todo_id="A1-2", status="verified",
            evidence="event 3 -> event 5 ore=1->2"))["ok"])
        self.ledger.update(dict(todo_id="A1-1", status="verified", evidence="event 2 opened"))
        for note, ok in (("event 3 -> event 5 ore=2->2", False),
                         ("event 3 -> event 5 gold=2->4", False),
                         ("event 3 -> event 5 ore=2->4", True)):
            self.assertEqual(self.ledger.update(dict(todo_id="A1-2", status="verified", evidence=note))["ok"], ok)

    def test_late_progress_wins_over_new_dependency_and_gain_tag(self):
        old = self.ledger.publish("first", ["Gate", "Mine"], snapshot=[])
        self.ledger.update(dict(todo_id="A1-2", status="in_progress", evidence="Already inside"))
        items = self.ledger.publish("second", ["[after A1-1][A1-2] [gain:ore] New"], snapshot=old)
        self.assertEqual(len(items), 2)
        self.assertEqual(focus_todo(items)["id"], "A1-2")
        self.assertNotIn("after", focus_todo(items))
        self.assertNotIn("gain", focus_todo(items))

    def test_rejected_prose_gain_offers_cited_hud_pair_but_never_auto_verifies(self):
        runtime = self.make_runtime()
        executor = tool_interface(runtime, "codex").executor
        self.ledger.publish("first", ["[gain:ore] Mine"], snapshot=[])
        for idx, hud in enumerate(({"ore": 55}, {}, {"ore": 75}), 1):
            executor.execute("wait", {}, str(idx))
            runtime.acknowledge(str(idx))
            runtime.session.private[-1]["state"]["hud"] = hud
            runtime.begin_turn(runtime.prepare_input(Phase.STEP))
        def report(note, call):
            result = executor.execute("update_audit_todo", dict(todo_id="A1-1",
                status="verified", evidence=note), call)
            runtime.acknowledge(call)
            return result
        result = report("event 2 panel, baseline 55 at event 1, event 3 now 75", "prose")
        self.assertFalse(result.success)
        self.assertIn("event 1 -> event 3 ore=55->75", result.text)
        self.assertEqual(self.ledger.read()[0]["status"], "open")
        self.assertFalse(report("event 1 -> event 3 ore=55->80", "false").success)
        self.assertTrue(report("event 1 -> event 3 ore=55->75 source=quest", "fixed").success)

    def test_review_redirects_parked_work_to_replanned_prerequisite(self):
        first = self.ledger.publish("first", ["Dungeon", "Timed event"], snapshot=[])
        self.ledger.publish("second", ["[after A1-1] Reach 100 activity"], snapshot=first)
        self.ledger.update({"todo_id": "A1-1", "status": "blocked", "evidence": "Dungeon failed"})
        self.ledger.update({"todo_id": "A1-2", "status": "in_progress", "evidence": "Next at 01:30"})
        snapshot = self.ledger.read()
        self.ledger.publish("third", ["[A2-1] Try another activity", "Guild"], snapshot=snapshot)
        self.assertEqual(focus_todo(self.ledger.read())["id"], "A2-1")
        reply = self.ledger.update({"todo_id": "A2-1", "status": "deferred", "evidence": "Not open"})
        self.assertEqual(reply["next_focus"]["id"], "A1-2")
        self.assertEqual(focus_todo(self.ledger.read())["evidence"], "Next at 01:30")
        queue = self.ledger.publish("fourth", ["[A2-1] Try again"], snapshot=self.ledger.read())
        self.assertEqual(focus_todo(queue)["id"], "A1-2")

    def test_review_does_not_interrupt_progress_since_snapshot(self):
        snapshot = self.ledger.publish("first", ["In team", "Activity"], snapshot=[])
        self.ledger.update({"todo_id": "A1-1", "status": "in_progress", "evidence": "Team entered"})
        queue = self.ledger.publish("second", ["[A1-2] Check activity"], snapshot=snapshot)
        self.assertEqual(focus_todo(queue)["id"], "A1-1")
        queue = self.ledger.publish("third", ["[A1-2] Check activity", "[A1-1] Stay in team"],
                                    snapshot=queue)
        self.assertEqual(focus_todo(queue)["id"], "A1-1")

    def test_dry_run_preserves_existing_ledger(self) -> None:
        self.ledger.publish("audit-existing", ["Observe the current state."])
        before = self.ledger.path.read_bytes()
        preview = auditor.apply_audit_result(self.root, self.result(), dry_run=True)
        self.assertIsNone(preview["control"])
        self.assertEqual(self.ledger.path.read_bytes(), before)
        self.assertFalse(self.control_dir.exists())

    def test_tool_guards_evidence_status_and_deferral_budget(self) -> None:
        runtime = self.make_runtime()
        executor = tool_interface(runtime, "codex").executor
        first, second = self.ledger.publish("audit-test", ["Observe the state.", "Confirm the result."])

        def update(call_id, todo_id, status, evidence=""):
            result = executor.execute(
                "update_audit_todo", {"todo_id": todo_id, "status": status, "evidence": evidence}, call_id
            )
            runtime.acknowledge(call_id)
            return result, json.loads(result.text)

        for idx, (status, evidence) in enumerate((("verified", "    "), ("blocked", "  vague  "))):
            result, receipt = update(f"invalid-{idx}", first["id"], status, evidence)
            self.assertFalse(result.success)
            self.assertIn("observable evidence", receipt["error"])
            self.assertEqual(receipt["remaining_active"], 2)
        denied = executor.execute(
            "update_audit_todo", {"todo_id": first["id"], "status": "superseded", "evidence": ""}, "denied"
        )
        self.assertFalse(denied.success)
        self.assertEqual(self.ledger.read(), [first, second])
        unknown, receipt = update("unknown", "A99-1", "in_progress")
        self.assertFalse(unknown.success)
        self.assertIn("Unknown", receipt["error"])
        for count in range(1, 4):
            result, receipt = update(f"defer-{count}", first["id"], "deferred")
            self.assertTrue(result.success)
            self.assertEqual(receipt["defer_count"], count)
            self.assertEqual("warning" in receipt, count == 3)
        result, receipt = update("exhausted", first["id"], "deferred")
        self.assertFalse(result.success)
        self.assertEqual(receipt["defer_count"], 3)
        self.assertIn("budget exhausted", receipt["warning"])
        self.assertTrue(update("progress", first["id"], "in_progress")[0].success)
        self.assertFalse(update("bypass", first["id"], "deferred")[0].success)
        result, receipt = update("verified", first["id"], "verified", "  Observed confirmation.  ")
        self.assertTrue(result.success)
        self.assertEqual(receipt["remaining_active"], 1)
        self.assertEqual(self.ledger.read()[0]["evidence"], "Observed confirmation.")
        self.assertFalse(update("closed", first["id"], "in_progress")[0].success)
        self.assertTrue(update("blocked", second["id"], "blocked", "Observed a permission error.")[0].success)
        self.assertEqual([item["status"] for item in self.ledger.read()], ["verified", "blocked"])

    def test_concurrent_updates_preserve_all_deferrals(self) -> None:
        [todo] = self.ledger.publish("audit-test", ["Observe the current state."])
        arguments = {"todo_id": todo["id"], "status": "deferred", "evidence": ""}
        with ThreadPoolExecutor(max_workers=5) as workers:
            receipts = list(workers.map(lambda _: self.ledger.update(arguments), range(5)))
        self.assertEqual(sorted(r["defer_count"] for r in receipts if r["ok"]), [1, 2, 3])
        self.assertEqual(self.ledger.read()[0]["defer_count"], 3)

    def test_live_receipt_needs_a_real_frame_and_promotes_next_objective(self):
        runtime = self.make_runtime()
        executor = tool_interface(runtime, "codex").executor
        first, second = self.ledger.publish("audit-test", ["Expand bag.", "Collect mail."])
        executor.execute("wait", {}, "wait")
        runtime.acknowledge("wait")
        runtime.begin_turn(runtime.prepare_input(Phase.STEP))
        for index, note in enumerate(("No rewards, balance unchanged", "event 99: claimed stamp",
                                      "event 1: 已领取 stamp visible")):
            result = executor.execute("update_audit_todo", {
                "todo_id": first["id"], "status": "verified", "evidence": note,
            }, str(index))
            runtime.acknowledge(str(index))
            self.assertEqual(result.success, index == 2, result.text)
        self.assertIn(second["id"], result.text)

    def test_live_receipt_cannot_invent_a_balance_gain(self):
        runtime = self.make_runtime()
        executor = tool_interface(runtime, "codex").executor
        self.ledger.publish("audit", ["[gain:silver] earn silver"], snapshot=[])
        for index in (1, 2):
            executor.execute("wait", {}, str(index))
            runtime.acknowledge(str(index))
            runtime.session.private[-1]["state"]["hud"] = {"silver": 104987}
            runtime.begin_turn(runtime.prepare_input(Phase.STEP))
        result = executor.execute("update_audit_todo", {
            "todo_id": "A1-1", "status": "verified",
            "evidence": "event 1 -> event 2 silver=104987->404987 source=quest",
        }, "receipt")
        self.assertFalse(result.success, result.text)
        self.assertIn("HUD", result.text)

    def test_progress_and_next_action_survive_context_handoff(self):
        runtime = self.make_runtime()
        first, second = self.ledger.publish("audit-test", ["Enter dungeon.", "Check skill."])
        self.ledger.update({"todo_id": first["id"], "status": "in_progress",
                            "evidence": "Timer 29:36, check EXP next."})
        message = runtime.context.active_audit_todos()
        self.assertIn("Timer 29:36", message)
        self.assertIn("FOCUS [A1-1]", message)
        self.assertIn(second["id"], message)

    def test_explicit_continuation_preserves_progress_and_deferral_budget(self):
        self.ledger.publish("first", ["Enter dungeon.", "Inspect bag."])
        for status in ("deferred", "in_progress"):
            self.ledger.update({"todo_id": "A1-1", "status": status,
                                "evidence": "Timer 29:36, check EXP next."})
        auditor.apply_audit_result(
            self.root, self.result("[A1-1] Check remaining time.", "Inspect supplies.")
        )
        resumed, fresh = self.ledger.read()[-2:]
        self.assertEqual(resumed["status"], "in_progress")
        self.assertEqual(resumed["defer_count"], 1)
        self.assertIn("Timer 29:36", resumed["evidence"])
        self.assertEqual(fresh["status"], "open")
        self.assertEqual(fresh["evidence"], "")

    def test_previous_run_ids_do_not_leak_from_guide_into_new_todos(self):
        result = auditor.apply_audit_result(
            self.root, self.result("[A3-1] Finish quiz.", "[A3-3] Check balance.")
        )
        self.assertNotIn("[A3-1]", result["instruction"])
        self.assertEqual(self.ledger.read()[0]["text"], "Finish quiz.")

    def test_expired_lock_recovers_and_fences_out_previous_writer(self) -> None:
        [todo] = self.ledger.publish("audit-test", ["Observe the current state."])
        with self.ledger._locked() as (staging, owner):
            old = time.time() - 60
            os.utime(owner.parent, (old, old))
            result = self.ledger.update({"todo_id": todo["id"], "status": "in_progress", "evidence": ""})
            self.assertTrue(result["ok"])
            with self.assertRaises(FileNotFoundError):
                self.ledger._write([todo], staging, owner)
        self.assertEqual(self.ledger.read()[0]["status"], "in_progress")

    def test_compact_and_fresh_recovery_read_the_current_ledger(self) -> None:
        runtime = self.make_runtime(backend="claude")
        active, closed = self.ledger.publish("audit-test", ["Observe the current state.", "Confirm the result."])
        executor = tool_interface(runtime, "claude").executor
        self.assertTrue(executor.execute(
            "update_audit_todo", {"todo_id": closed["id"], "status": "verified", "evidence": "Observed confirmation."}, "receipt"
        ).success)
        runtime.acknowledge("receipt")
        self.ledger.update({"todo_id": active["id"], "status": "deferred", "evidence": ""})
        context = runtime.context
        context.request_compact_checkpoint(reason="test handoff")
        self.assertTrue(executor.execute("write_working", {"content": "Temporary notes."}, "checkpoint").success)
        recovery = context.begin_compact_recovery()
        prompts = recovery_prompts(runtime)
        prompt = prompts.compact(recovery)
        self.assertIn("Temporary notes.", prompt)
        self.assertIn(f'ACTIVE_AUDIT_TODOS\n[{active["id"]}] deferred (defer_count=1/3) {active["text"]}', prompt)
        self.assertNotIn(closed["id"], prompt)
        self.assertEqual(recovery.working_memory.strip(), "Temporary notes.")
        context.complete_compact_recovery(recovery)
        fresh = context.begin_runtime_recovery()
        self.assertIn("ACTIVE_AUDIT_TODOS", prompts.fresh_runtime(fresh))
        self.ledger.update({"todo_id": active["id"], "status": "blocked", "evidence": "Observed a permission error."})
        self.assertNotIn("ACTIVE_AUDIT_TODOS", prompts.fresh_runtime(fresh))

    def run_turns(self, runtime, actions, *, before_action=None) -> list[str]:
        received = []

        class Backend:
            def set_reasoning_effort(self, effort):
                pass

            def run(self, task_input):
                turn = len(received)
                received.append(task_input.text)
                runtime.begin_turn(task_input)
                if before_action is not None:
                    before_action(turn)
                action = actions[turn]
                if action is None:
                    return BackendResult(0, "Continue the task.", "test-session")
                arguments = {} if action == "wait" else {"text": "test"}
                call_id = f"action-{turn}"
                runtime.execute(action, arguments, call_id)
                runtime.acknowledge(call_id)
                return BackendResult(0, "", "test-session", "decision_complete")

        play_loop(runtime.session, runtime, Backend(), control_dir=self.control_dir)
        self.assertEqual(runtime.session.decisions, sum(action is not None for action in actions))
        return received

    def test_periodic_reminder_waits_for_user_redirect_and_skips_closed_items(self) -> None:
        runtime = self.make_runtime(max_decisions=5)
        first, second = self.ledger.publish("audit-test", ["Observe the state.", "Confirm the result."])

        def before_action(turn):
            if turn == 1:
                self.write_control(id="user", text="/instruct Follow the current objective.")
                self.ledger.update({"todo_id": second["id"], "status": "verified", "evidence": "Observed confirmation."})

        with patch.dict(os.environ, {"VISTA_TODO_REMIND_INTERVAL": "2"}):
            received = self.run_turns(runtime, ["text"] * 5, before_action=before_action)
        self.assertIn("ACTIVE_AUDIT_TODOS", received[0])
        self.assertNotIn("ACTIVE_AUDIT_TODOS", received[1])
        self.assertIn("Follow the current objective.", received[2])
        self.assertNotIn("ACTIVE_AUDIT_TODOS", received[2])
        self.assertIn(first["id"], received[3])
        self.assertNotIn(second["id"], received[3])
        self.assertNotIn("ACTIVE_AUDIT_TODOS", received[4])

    def test_wait_reminder_fires_on_third_consecutive_wait(self) -> None:
        runtime = self.make_runtime(max_decisions=8)
        [todo] = self.ledger.publish("audit-test", ["Observe the state."])
        for _ in range(3):
            self.ledger.update({"todo_id": todo["id"], "status": "deferred", "evidence": ""})
        with patch.dict(os.environ, {"VISTA_TODO_REMIND_INTERVAL": "12"}):
            received = self.run_turns(runtime, ["wait", "text", "wait", "wait", "wait", "wait", "wait", "wait"])
        self.assertEqual([i for i, text in enumerate(received) if "ACTIVE_AUDIT_TODOS" in text], [0, 5])
        self.assertIn("budget exhausted", received[5])

    def test_reminder_interval_counts_turns_without_an_environment_action(self) -> None:
        runtime = self.make_runtime(max_decisions=3)
        self.ledger.publish("audit-test", ["Observe the state."])
        with patch.dict(os.environ, {"VISTA_TODO_REMIND_INTERVAL": "2"}):
            received = self.run_turns(runtime, [None, None, "text", "text", "text"])
        self.assertEqual(
            [i for i, text in enumerate(received) if "ACTIVE_AUDIT_TODOS" in text],
            [0, 2, 4],
        )

    def test_handoff_only_rechecks_outstanding_work_from_same_instance(self):
        previous = self.root / "cloudphone-m2-codex-20261212-200302"
        ledger = AuditTodoLedger(previous / "run/artifacts")
        ledger.publish("old", ["Review eligibility", "Claimed item"])
        ledger.update({"todo_id": "A1-2", "status": "verified", "evidence": "Already claimed"})
        runtime = self.make_runtime(max_decisions=1)
        runtime.session.game_id = "redfinger-m2"
        with patch.dict(os.environ, {"VISTA_PREVIOUS_RUN": str(previous)}):
            received = self.run_turns(runtime, ["wait"])
        self.assertIn("Review eligibility", received[0])
        self.assertNotIn("Claimed item", received[0])
        self.assertNotIn("A1-1", received[0])

    def test_user_redirect_delays_audit_and_stale_audits_are_skipped(self) -> None:
        runtime = self.make_runtime(max_decisions=3)
        old = auditor.apply_audit_result(self.root, self.result("Outdated action.", "Outdated check."))
        new = auditor.apply_audit_result(self.root, self.result("Current action.", "Current check."))
        # Concurrent publishers can append in a different order from ledger commits.
        inbox = self.control_dir / "inbox.jsonl"
        inbox.write_text("", encoding="utf-8")
        self.write_control(**new["control"])
        self.write_control(**old["control"])
        self.write_control(id="user", text="/goal Updated objective")
        received = self.run_turns(runtime, ["text"] * 3)
        self.assertIn("Updated objective", received[0])
        self.assertNotIn("Current action.", received[0])
        self.assertIn("[System-2 Strategic Review]", received[1])
        self.assertIn("[A2-1] Current action.", received[1])
        self.assertTrue(all("Outdated action." not in turn for turn in received))

    def test_closed_references_deliver_diagnosis_once_without_reopening(self):
        runtime = self.make_runtime(max_decisions=3)
        self.ledger.publish("first", ["Claim", "Upgrade"])
        for ref, state in [("A1-1", "verified"), ("A1-2", "blocked")]:
            self.ledger.update({"todo_id": ref, "status": state, "evidence": "event 9 observed"})
        snapshot = self.ledger.read()
        review = self.result("[A1-1] Claim again", "[A1-2] Retry upgrade")
        review.update(diagnosis="Puzzle layout changed.", audit_todo_receipts=snapshot)
        auditor.apply_audit_result(self.root, review)
        self.write_control(id="user", text="/instruct Current user goal")
        received = self.run_turns(runtime, ["text"] * 3)
        self.assertIn("Current user goal", received[0])
        self.assertEqual([i for i, t in enumerate(received) if "Puzzle layout changed." in t], [1])
        self.assertNotIn("Claim again", received[1])
        self.assertNotIn("Retry upgrade", received[1])
        self.assertNotIn("FOCUS [", received[1])
        self.assertEqual(self.ledger.read(), snapshot)
        prompt = auditor.build_audit_prompt("", "", {}, todo_receipts=snapshot)
        self.assertIn("No active IDs", prompt)

    def test_review_completed_after_snapshot_is_not_replayed(self):
        runtime = self.make_runtime(max_decisions=1)
        snapshot = self.ledger.publish("first", ["Claim"])
        self.ledger.update({"todo_id": "A1-1", "status": "verified", "evidence": "event 9 claimed"})
        review = self.result("[A1-1] Claim again", "[A1-1] Retry")
        review.update(diagnosis="Outdated diagnosis.", audit_todo_receipts=snapshot)
        auditor.apply_audit_result(self.root, review)
        self.assertNotIn("Outdated diagnosis.", self.run_turns(runtime, ["text"])[0])

    def test_unqueued_audit_is_recovered_from_the_published_ledger(self) -> None:
        runtime = self.make_runtime(max_decisions=1)
        self.control_dir.write_text("Temporarily unavailable", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            auditor.apply_audit_result(self.root, self.result())
        received = self.run_turns(runtime, ["text"])
        self.assertIn("ACTIVE_AUDIT_TODOS", received[0])
        self.assertIn("[A1-1]", received[0])

    def test_next_system2_review_and_archive_include_status_receipts(self) -> None:
        statuses = ("open", "in_progress", "verified", "blocked", "deferred")
        todos = self.ledger.publish("audit-test", [f"Directive {idx}." for idx in range(5)])
        for item, status in zip(todos[1:], statuses[1:], strict=True):
            self.ledger.update({"todo_id": item["id"], "status": status, "evidence": f"Observed {status} result."})
        with (
            patch.object(auditor, "load_provider_env", return_value=("provider", "token")),
            patch.object(auditor, "capture_audit_images", return_value=[("full_screen", b"test")]),
            patch.object(auditor, "call_dsh_headless", return_value=(json.dumps(self.result()), {})) as call,
        ):
            result = auditor.run_audit_once(self.root)
        prompt = call.call_args.args[4]
        self.assertIn("Challenge weak claims", prompt)
        self.assertIn("Allowed active IDs: A1-1, A1-2, A1-5", prompt)
        evidence = json.loads("{" + prompt.split("\n{", 1)[1])
        receipts = evidence["audit_todo_receipts"]
        self.assertEqual([item["status"] for item in receipts], list(statuses))
        self.assertEqual(receipts[2]["evidence"], "Observed verified result.")
        self.assertEqual(receipts[3]["evidence"], "Observed blocked result.")
        self.assertEqual(receipts[4]["defer_count"], 1)
        archive = json.loads(Path(result["audit_path"]).read_text(encoding="utf-8"))
        self.assertEqual(receipts, archive["audit_todo_receipts"])


if __name__ == "__main__":
    unittest.main()
