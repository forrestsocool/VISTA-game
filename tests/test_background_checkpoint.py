import json
import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vista.backends.codex.background import (
    BackgroundCheckpoint,
    SummaryRunner,
    copy_turn,
)
from vista.core.dispatcher import ToolExecution


class BackgroundTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.future = Future()
        self.launch = self.enterContext(
            patch("vista.backends.codex.background.launch", return_value=self.future)
        )
        self.controller = Mock()
        self.controller._save_compact_checkpoint.return_value = {"ok": True}
        self.runner = SimpleNamespace(
            controller=self.controller,
            compact_thresholds=SimpleNamespace(checkpoint_auto_compact_limit=74000),
            _last_context_tokens=35000,
            _active_thread_id="original",
            guide_path=self.root / "guide",
            working_path=self.root / "working",
        )
        self.bg = BackgroundCheckpoint(Mock())

    def test_snapshot_stops_at_exact_turn(self):
        source, target = self.runner.guide_path, self.runner.working_path
        line = (
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {"type": "turn_aborted", "turn_id": "abc"},
                }
            ).encode()
            + b"\n"
        )
        source.write_bytes(b"first\n" + line + b"next\n")
        copy_turn(source, target, "abc")
        self.assertEqual(target.read_bytes(), b"first\n" + line)

    def test_summarizer_cannot_act(self):
        runner = SummaryRunner.__new__(SummaryRunner)
        self.assertFalse(runner._execute_tool("tap", {}, "1").success)
        self.assertIsNone(runner.checkpoint)

    def test_nonblocking_and_ordered_merge(self):
        self.assertTrue(self.bg.advance(self.runner))
        self.bg.begin_turn(
            "original", [{"type": "text", "text": "changed order"}], True
        )
        self.bg.add_result("tap", {"x": 7}, ToolExecution("not executed", False))
        self.assertTrue(self.bg.advance(self.runner))
        self.controller.request_compact_checkpoint.assert_not_called()
        self.future.set_result({"working_memory": "previous"})
        self.bg.add_result("key", {}, ToolExecution("escaped", True))
        self.assertTrue(self.bg.advance(self.runner))
        self.launch.assert_called_once()
        self.controller.request_compact_checkpoint.assert_called_once()
        merged = self.controller._save_compact_checkpoint.call_args.args[0][
            "working_memory"
        ]
        self.assertLess(merged.index("previous"), merged.index("changed order"))
        self.assertLess(merged.index("not executed"), merged.index("escaped"))
        self.assertIsNone(self.bg.pending)

    def test_stale_session_discarded(self):
        self.bg.advance(self.runner)
        self.bg.begin_turn("other", [], True)
        self.future.set_result({"working_memory": "old"})
        self.assertIsNone(self.bg.pending)
        self.controller._save_compact_checkpoint.assert_not_called()

    def test_stale_memory_and_capacity_use_normal_checkpoint(self):
        self.bg.advance(self.runner)
        self.runner.working_path.write_text("new")
        self.future.set_result({"working_memory": "stale"})
        self.assertFalse(self.bg.advance(self.runner))
        self.runner._last_context_tokens = 65000
        self.assertFalse(self.bg.advance(self.runner))
        self.controller._save_compact_checkpoint.assert_not_called()

    def test_error_does_not_write(self):
        self.bg.advance(self.runner)
        self.future.set_exception(TimeoutError())
        self.assertFalse(self.bg.advance(self.runner))
        self.controller._save_compact_checkpoint.assert_not_called()
