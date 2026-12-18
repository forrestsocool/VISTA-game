import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vista.core.game_memory import GameMemory


class HandbookTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"VISTA_HANDBOOK": "1"}))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.memory = GameMemory(self.root, "A")

    def test_roadmap_follows_real_triggers_and_survives_restart(self):
        self.memory.record_fact(
            dict(
                event=3,
                topic="Chapter seven",
                field="reward",
                state="verified",
                value="Helm at Lv.47",
                evidence="Locked mission preview",
                domain="roadmap",
                triggers=["Helm", "Avatar/level"],
            )
        )
        other = GameMemory(self.root, "B")
        self.assertIn("Helm at Lv.47", other.search("roadmap"))
        self.assertIn("Helm at Lv.47", other.related("Helm", label=True))
        self.assertIn(
            "Helm at Lv.47",
            other.record_fact(
                dict(
                    event=4,
                    topic="Avatar",
                    field="level",
                    state="snapshot",
                    value="47",
                    evidence="Character page",
                )
            ),
        )
        self.assertIn(
            "Helm at Lv.47",
            (self.root / "handbook/roadmap.md").read_text(encoding="utf8"),
        )
        self.assertNotIn("Helm at Lv.47", other.related("Shop"))
        self.assertLessEqual(len(other.related("Helm").encode()), 1100)

    def asset(self, item, amount, event, binding="bound", kind="material", **extra):
        self.memory.observe(
            dict(
                item=item,
                amount=amount,
                event=event,
                binding=binding,
                kind=kind,
                facts="Visible in bag",
                **extra,
            )
        )

    def plan(self, event, count=1):
        return dict(
            event=event,
            rule="",
            risk="safe",
            basis="Visible cost on current preview",
            costs=[
                dict(
                    item="Ore", binding="bound", balance=100, cost=count * 10, reserve=0
                )
            ],
        )

    def test_tradable_upgrade_requires_current_nonbinding_target(self):
        self.asset("Ore", 100, 2)
        self.asset("Helm", 1, 1, "tradable", "equipment", equipped=False)
        plan = self.plan(2)
        plan["upgrade"] = dict(
            item="Helm",
            binding="tradable",
            result="unchanged",
            preview="No binding or destruction",
        )
        self.assertTrue(self.memory.check_spend(plan, 2, ""))
        self.asset("Helm", 1, 2, "tradable", "equipment", equipped=False)
        self.assertFalse(self.memory.check_spend(plan, 2, ""))
        plan["upgrade"]["result"] = "bind"
        self.assertTrue(self.memory.check_spend(plan, 2, ""))
        self.assertIn("Helm", self.memory.handbook.opportunities())

    def test_mixed_batch_only_after_verified_single_unit(self):
        def both(event, bound, tradable):
            self.asset("Ore", bound, event)
            self.asset("Ore", tradable, event, "tradable")

        both(1, 100, 20)
        one = self.plan(1)
        self.assertTrue(self.memory.check_spend(one, 1, ""))
        one["mixed"] = dict(item="Ore", recipe="Plate A", units=1)
        self.assertEqual(self.memory.check_spend(one, 1, ""), "")
        self.memory.handbook.note_dispatch(one)
        both(2, 90, 20)
        batch = self.plan(2, 5)
        batch["costs"][0]["balance"] = 90
        batch["mixed"] = dict(item="Ore", recipe="Plate B", units=5)
        self.assertTrue(self.memory.check_spend(batch, 2, ""))
        batch["mixed"]["recipe"] = "Plate A"
        self.assertFalse(self.memory.check_spend(batch, 2, ""))
        both(3, 90, 19)
        batch["event"] = 3
        self.assertTrue(self.memory.check_spend(batch, 3, ""))
        self.assertTrue(self.memory.check_spend(self.plan(1), 1, ""))

    def test_tool_round_trip_with_same_event_proof_and_batch(self):
        from tests.test_cloudphone_capture_geometry import FakeRuntime
        from vista.backends.binding import tool_interface
        from vista.benchmarks.cloudphone.profiles import make_profile
        from vista.benchmarks.cloudphone.session import CloudPhoneSession
        from vista.core.profiles import Experiment, Phase
        from vista.core.runtime import TaskRuntime

        self.enterContext(patch.dict(os.environ, {"VISTA_MEMORY_DIR": str(self.root)}))
        session = CloudPhoneSession(FakeRuntime(), game_id="test", goal="play")
        runtime = TaskRuntime(
            session,
            Experiment(
                "Cloud phone",
                "test",
                "test",
                make_profile(goal="play"),
                "codex",
                "test",
                "low",
                {},
                {},
                "test",
            ),
            artifact_dir=self.root / "run" / "artifacts",
        )
        self.addCleanup(runtime.close)
        executor = tool_interface(runtime, "codex").executor
        import itertools

        ids = itertools.count()

        def call(name, args):
            runtime.acknowledge()
            if runtime.boundary:
                runtime.begin_turn(runtime.prepare_input(Phase.STEP))
            result = executor.execute(name, args, str(next(ids)))
            self.assertTrue(result.success, result.text)
            return result.text

        call(
            "record_fact",
            dict(
                event=0,
                topic="Story",
                field="reward",
                state="verified",
                value="Helm",
                evidence="Quest preview",
                domain="roadmap",
                triggers=["Lv47"],
            ),
        )
        self.assertIn("Helm", call("read_guide", dict(query="roadmap")))
        for event, amount, units in [(0, 100, 1), (1, 90, 3)]:
            for binding, value in [("bound", amount), ("tradable", 20)]:
                call(
                    "record_asset",
                    dict(
                        item="Ore",
                        kind="material",
                        amount=value,
                        binding=binding,
                        facts="In bag",
                        event=event,
                    ),
                )
            plan = self.plan(event, units)
            plan.update(mixed=dict(item="Ore", recipe="Gloves", units=units))
            plan["costs"][0]["balance"] = amount
            call("tap", dict(intent="spend", topic="Gloves", spend=plan, x=40, y=40))

    def test_incomplete_new_snapshot_cannot_erase_a_mixed_warning(self):
        self.asset("Ore", 30, 1, "tradable")
        self.asset("Ore", 100, 2)
        self.assertTrue(self.memory.check_spend(self.plan(2, 4), 2, ""))
        self.asset("Ore", 0, 2, "tradable")
        self.assertEqual(self.memory.check_spend(self.plan(2, 4), 2, ""), "")
