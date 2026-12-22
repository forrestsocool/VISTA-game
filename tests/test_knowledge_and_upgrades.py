from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from vista.backends.binding import prepare_player
from vista.backends.session import prepare_directory
from vista.benchmarks.cloudphone import auditor
from vista.benchmarks.cloudphone.environment import BrowserStep, Frame
from vista.benchmarks.cloudphone.profiles import make_experiment, make_profile
from vista.benchmarks.cloudphone.session import CloudPhoneSession
from vista.core.game_memory import GameMemory
from vista.core.knowledge_store import KNOWLEDGE_TOPICS, MAX_TOPIC_CHARS, KnowledgeStore
from vista.core.runtime import TaskRuntime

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


class KnowledgeAndUpgradesTests(unittest.TestCase):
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

    def test_knowledge_store_crud_routing_and_limits(self) -> None:
        store = KnowledgeStore(self.root / "knowledge")
        self.assertEqual(store.read("items"), "")
        self.assertIn("items", store.index_summary())
        self.assertIn("empty", store.index_summary())

        store.write("items", "- Fragment Chest (bound): long-press -> Use link -> Craft menu", mode="append")
        store.write("items", "- Upgrade Stone Box (bound): opens 1 stone of choice", mode="append")
        # Duplicate append is idempotent
        store.write("items", "- Upgrade Stone Box (bound): opens 1 stone of choice", mode="append")
        text = store.read("items")
        self.assertEqual(text.count("Upgrade Stone Box"), 1)
        self.assertIn("Fragment Chest", text)

        store.write("progression", "Safe limit: +0->+5 0% destroy; +5->+6 40% destroy.", mode="replace")
        store.write(
            "roadmap",
            "- Main 5-14 (locked@Lv45): rewards Hero Accessory Selector -> craft armor first.\n"
            "- Breakthrough tab: unlocks after slot reaches Lv.5.",
            mode="replace",
        )
        self.assertEqual(KnowledgeStore.infer_topics("open inventory chest fragment")[0], "items")
        self.assertEqual(KnowledgeStore.infer_topics("장비 강화 제작")[0], "progression")
        self.assertEqual(KnowledgeStore.infer_topics("shop gold market")[0], "resources")
        self.assertEqual(KnowledgeStore.infer_topics("boss dungeon map")[0], "farming")
        self.assertEqual(KnowledgeStore.infer_topics("主线 支线 隐藏 任务 未解锁 奖励")[0], "roadmap")

        jit = store.jit_snippet("inventory fragment chest")
        self.assertIn("[Knowledge: items.md]", jit)
        self.assertIn("Fragment Chest", jit)
        jit_roadmap = store.jit_snippet("main quest locked chapter reward")
        self.assertIn("[Knowledge: roadmap.md]", jit_roadmap)
        self.assertIn("Main 5-14", jit_roadmap)

        snap = store.snapshot_for_auditor()
        self.assertEqual(set(snap.keys()), {"roadmap", "items", "progression"})

        with self.assertRaises(ValueError):
            store.write("unknown_topic", "bad")
        with self.assertRaises(ValueError):
            store.write("items", "x" * (MAX_TOPIC_CHARS + 1))

    def test_read_and_write_guide_progressive_disclosure_and_jit_recall(self) -> None:
        runtime = self.make_runtime()
        ctx = runtime.context

        # Empty topic read returns helpful prompt
        reply = ctx._memory_reply("read_guide", {"topic": "items"})
        self.assertTrue(reply.success)
        self.assertIn("currently empty", reply.text)

        # Write topic in append mode
        w1 = ctx._memory_reply(
            "write_guide",
            {
                "topic": "items",
                "mode": "append",
                "content": "- Blueprint Box (bound): long-press tooltip -> Use button opens Craft.",
            },
        )
        self.assertTrue(w1.success)
        self.assertIn("items", w1.text)

        # Read topic back directly
        r_topic = ctx._memory_reply("read_guide", {"topic": "items"})
        self.assertTrue(r_topic.success)
        self.assertIn("Blueprint Box", r_topic.text)

        # Plain read_guide() includes GUIDE.md + progressive knowledge index
        r_index = ctx._memory_reply("read_guide", {})
        self.assertTrue(r_index.success)
        self.assertIn("Progressive Knowledge Index", r_index.text)
        self.assertIn("`items`", r_index.text)

        # Archived into GameMemory so query search finds it too
        r_query = ctx._memory_reply("read_guide", {"query": "Blueprint Box"})
        self.assertTrue(r_query.success)
        self.assertIn("Blueprint Box", r_query.text)

        # JIT recall surfaces matching topic ONCE and deduplicates subsequent calls
        first_jit = ctx.recall("inventory chest box", label=True)
        self.assertIn("[Knowledge: items.md]", first_jit)
        self.assertIn("Blueprint Box", first_jit)
        second_jit = ctx.recall("inventory chest box", label=True)
        self.assertEqual(second_jit, "")

        # Invalid combination rejected
        bad = ctx._memory_reply("read_guide", {"topic": "items", "query": "box"})
        self.assertFalse(bad.success)

    def test_spend_target_allows_non_binding_tradable_upgrade_and_blocks_binding_or_destruction(self) -> None:
        mem = GameMemory(self.root / "memory", "run-1")
        mem.observe({
            "event": 10,
            "item": "Armor Stone (bound)",
            "kind": "material",
            "binding": "bound",
            "amount": 25,
            "facts": "Bound armor upgrade stone",
        })
        mem.observe({
            "event": 10,
            "item": "Gold",
            "kind": "currency",
            "binding": "ordinary",
            "amount": 1_000_000,
            "facts": "Ordinary gold currency",
        })
        book = "Protect tradable items and paid currency."

        # Safe value-add upgrade on a preserved, non-binding tradable unequipped item -> ALLOWED
        ok_plan = {
            "event": 10,
            "rule": "",
            "basis": "Preview confirms +0->+1 is 100% success, 0% destroy, and keeps ring tradable.",
            "risk": "safe",
            "target": {
                "item": "Fine Ring",
                "binding": "tradable",
                "preserved": True,
                "keeps_tradable": True,
            },
            "costs": [
                {"item": "Armor Stone (bound)", "binding": "bound", "balance": 25, "cost": 1, "reserve": 0},
                {"item": "Gold", "binding": "ordinary", "balance": 1_000_000, "cost": 4000, "reserve": 500_000},
            ],
        }
        self.assertEqual(mem.check_spend(ok_plan, 10, book), "")

        # Tradable target that would become bound -> REJECTED
        bind_plan = {
            **ok_plan,
            "target": {
                "item": "Fine Ring",
                "binding": "tradable",
                "preserved": True,
                "keeps_tradable": False,
            },
        }
        self.assertIn("tradable", mem.check_spend(bind_plan, 10, book).lower())

        # Target not preserved -> REJECTED
        destroy_plan = {
            **ok_plan,
            "target": {
                "item": "Fine Ring",
                "binding": "bound",
                "preserved": False,
            },
        }
        self.assertIn("preserved", mem.check_spend(destroy_plan, 10, book).lower())

        # Mixed-stack 1-unit bound probe (both bound and tradable leather recorded, spend uses bound stack)
        mem.observe({
            "event": 11,
            "item": "Leather",
            "kind": "material",
            "binding": "bound",
            "amount": 227,
            "facts": "Bound leather stack",
        })
        mem.observe({
            "event": 11,
            "item": "Leather",
            "kind": "material",
            "binding": "tradable",
            "amount": 64,
            "facts": "Tradable leather stack",
        })
        mem.observe({
            "event": 11,
            "item": "Gold",
            "kind": "currency",
            "binding": "ordinary",
            "amount": 1_000_000,
            "facts": "Ordinary gold",
        })
        probe_plan = {
            "event": 11,
            "rule": "",
            "basis": "1-unit bounded probe: bound Leather 227 >= 10, verify tradable 64 stays unchanged.",
            "risk": "safe",
            "costs": [
                {"item": "Leather", "binding": "bound", "balance": 227, "cost": 10, "reserve": 200},
                {"item": "Gold", "binding": "ordinary", "balance": 1_000_000, "cost": 3000, "reserve": 500_000},
            ],
        }
        self.assertEqual(mem.check_spend(probe_plan, 11, book), "")

    def test_idle_bound_assets_and_unequipped_equipment_telemetry(self) -> None:
        mem = GameMemory(self.root / "memory", "run-2")
        mem.observe({
            "event": 1,
            "item": "Armor Stone (bound)",
            "kind": "material",
            "binding": "bound",
            "amount": 27,
            "facts": "Unused bound armor enhance stones",
        })
        mem.observe({
            "event": 2,
            "item": "Upgrade Box (bound)",
            "kind": "item",
            "binding": "bound",
            "amount": 131,
            "facts": "Selection chest for upgrade stones",
        })
        mem.observe({
            "event": 3,
            "item": "Core Ore (bound)",
            "kind": "material",
            "binding": "bound",
            "amount": 60,
            "facts": "Actively spent core ore",
        })
        mem.observe({
            "event": 4,
            "item": "Gold",
            "kind": "currency",
            "binding": "bound",
            "amount": 5000,
            "facts": "Currency should be excluded from idle materials",
        })
        mem.observe({
            "event": 5,
            "item": "Starter Ring",
            "kind": "equipment",
            "binding": "tradable",
            "amount": 1,
            "equipped": False,
            "level": 0,
            "grade": "uncommon",
            "facts": "Unequipped tradable ring in inventory",
        })
        mem.observe({
            "event": 6,
            "item": "Main Bow",
            "kind": "equipment",
            "binding": "bound",
            "amount": 1,
            "equipped": True,
            "level": 5,
            "facts": "Equipped weapon",
        })

        run_dir = self.root / "run-2"
        events_path = run_dir / "run/artifacts/events.jsonl"
        events_path.parent.mkdir(parents=True, exist_ok=True)
        events_path.write_text(
            json.dumps({
                "event": "tool_started",
                "tool": "tap",
                "ts": 1000.0,
                "arguments": {
                    "x": 100,
                    "y": 100,
                    "intent": "spend",
                    "spend": {
                        "costs": [{"item": "Core Ore (bound)", "binding": "bound", "balance": 65, "cost": 5, "reserve": 0}]
                    },
                },
            }) + "\n",
            encoding="utf-8",
        )

        summary = auditor.summarize_recent_behavior(run_dir, now=1010.0)
        self.assertEqual(summary.get("recent_spent_items"), ["core ore (bound)"])

        enriched = auditor.enrich_behavior_with_memory(summary, run_dir, memory=mem)
        idle_names = [row["item"] for row in enriched.get("idle_bound_materials", [])]
        self.assertIn("Armor Stone (bound)", idle_names)
        self.assertIn("Upgrade Box (bound)", idle_names)
        self.assertNotIn("Core Ore (bound)", idle_names)
        self.assertNotIn("Gold", idle_names)

        unequipped = enriched.get("recorded_unequipped_equipment", [])
        self.assertEqual(len(unequipped), 1)
        self.assertEqual(unequipped[0]["item"], "Starter Ring")
        self.assertEqual(unequipped[0]["binding"], "tradable")
        self.assertEqual(unequipped[0]["level"], 0)

    def test_auditor_prompt_and_knowledge_updates_application(self) -> None:
        prompt = auditor.build_audit_prompt(
            "GUIDE index",
            "WORKING",
            {"idle_bound_materials": [{"item": "Stone (bound)", "amount": 20}]},
            goal_text=GOAL,
            playbook_text="Protect tradable assets.",
            knowledge_topics={"items": "- Chest (bound): gives fragments"},
        )
        self.assertIn("knowledge_topics", prompt)
        self.assertIn("Scope-bound risk warnings", prompt)
        self.assertIn("Dynamic menu & feature evolution", prompt)
        self.assertIn("Quest, milestone & reward lookahead planning", prompt)
        self.assertIn("Idle bound materials trigger", prompt)
        self.assertIn("Mixed-stack 1-unit bounded probe", prompt)
        self.assertIn("Multi-hop crafting & item-tooltip navigation", prompt)
        self.assertIn("knowledge_updates", prompt)

        # Valid aligned audit applies knowledge_updates
        run_dir = self.root / "audit-run"
        (run_dir / "run/artifacts").mkdir(parents=True, exist_ok=True)
        (run_dir / "control").mkdir(parents=True, exist_ok=True)
        payload = {
            "diagnosis": "Verified item tooltip and safe upgrade limit.",
            "stale_or_wrong_guide_claims": [],
            "updated_guide": None,
            "knowledge_updates": [
                {
                    "topic": "items",
                    "mode": "append",
                    "content": "- Epic Box (bound): long-press -> Use opens Craft menu.",
                },
                {
                    "topic": "progression",
                    "mode": "replace",
                    "content": "Safe enhancement +0->+5 (0% destroy); +5->+6 has 40% destroy risk.",
                },
            ],
            "directives": [
                {
                    "objective": "Inspect upgrade panel for unequipped ring safe preview.",
                    "next": "Open Upgrade panel and select Starter Ring.",
                    "verify": "Preview confirms 0% destroy and tradable preserved.",
                    "kind": "observation",
                    "decision": "aligned",
                    "spends": False,
                    "rule": "",
                    "evidence": "event 10 shows 27 idle bound stones.",
                }
            ],
        }
        applied = auditor.apply_audit_result(run_dir, payload, playbook_path=self.playbook_path)
        self.assertEqual(applied["knowledge_updated_topics"], ["items", "progression"])
        self.assertIn("Knowledge topics updated by System-2 (items, progression)", applied["instruction"])
        store = KnowledgeStore.for_memory_dir(run_dir / "run/artifacts/context")
        self.assertIn("Epic Box", store.read("items"))
        self.assertIn("+0->+5", store.read("progression"))

        # Conflict audit discards knowledge_updates
        conflict_payload = {
            **payload,
            "knowledge_updates": [
                {"topic": "farming", "mode": "replace", "content": "Should not be written."}
            ],
            "directives": [
                {
                    "objective": "Bad conflicting directive",
                    "kind": "outcome",
                    "decision": "conflict",
                    "spends": True,
                    "rule": "",
                    "evidence": "conflict",
                }
            ],
        }
        applied_conflict = auditor.apply_audit_result(
            run_dir, conflict_payload, playbook_path=self.playbook_path
        )
        self.assertEqual(applied_conflict["knowledge_updated_topics"], [])
        self.assertEqual(store.read("farming"), "")


if __name__ == "__main__":
    unittest.main()
