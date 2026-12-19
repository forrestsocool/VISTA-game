"""Read-only checkpoint turn on a private copy of a completed rollout."""

import json
import time
from concurrent.futures import Future
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace

from vista.core.dispatcher import ToolExecution
from vista.core.session import MAX_WORKING_CHARS

from .runner import DockerCodexRunner, prepare_codex_home


class SummaryRunner(DockerCodexRunner):
    checkpoint = None

    def _execute_tool(self, tool, arguments, call_id):
        if tool == "save_compact_checkpoint" and isinstance(arguments, dict):
            self.checkpoint = arguments
            return ToolExecution("Checkpoint received.", True, interrupt_after=True)
        return ToolExecution(
            "Read-only checkpoint. No other tools allowed.", False, interrupt_after=True
        )


def copy_turn(source, dest, turn):
    # The app-server may publish turn/completed before its writer flushes.
    # Never copy a partial frame or include the following foreground turn.
    deadline = time.monotonic() + 4
    with source.open("rb") as src, dest.open("xb") as out:
        while time.monotonic() < deadline:
            pos = src.tell()
            line = src.readline()
            if not line.endswith(b"\n"):
                src.seek(pos)
                time.sleep(0.05)
                continue
            out.write(line)
            if turn.encode() in line:
                row = json.loads(line)
                payload = row["payload"]
                if (
                    row["type"] == "event_msg"
                    and payload.get("turn_id") == turn
                    and payload.get("type") in ("turn_aborted", "task_complete")
                ):
                    return
    raise TimeoutError("Incomplete checkpoint snapshot")


def summarize(*, home, session, turn, **options):
    from .lifecycle import CHECKPOINT_PROMPT

    # This directory must be on the shared runs volume for sibling Docker mounts.
    with TemporaryDirectory(dir=home.parent, prefix=".summary-") as tmp:
        root = Path(tmp)
        private = prepare_codex_home(root / "state")
        copyfile(home / "hooks.json", private / "hooks.json")
        (source,) = (home / "sessions").glob(f"*/*/*/rollout-*-{session}.jsonl")
        target = private / source.relative_to(home)
        target.parent.mkdir(parents=True, exist_ok=True)
        copy_turn(source, target, turn)
        worker = SummaryRunner(
            controller=SimpleNamespace(compact_checkpoint_marker=None),
            codex_home=private,
            io_dir=root / "io",
            task_timeout=45,
            **options,
        )
        result = worker.resume_checkpoint(session, CHECKPOINT_PROMPT)
        if result.returncode or not worker.checkpoint:
            raise RuntimeError(f"Summary unavailable ({result.returncode})")
        return worker.checkpoint


def launch(runner):
    future = Future()
    options = dict(
        home=runner.codex_home,
        session=runner._active_thread_id,
        turn=runner._active_turn_id,
        visible_dir=runner.visible_dir,
        auth_file=runner.auth_file,
        codex_bin=runner.codex_bin,
        ca_bundle=runner.ca_bundle,
        model=runner.model,
        reasoning_effort=runner.reasoning_effort,
        compact_thresholds=runner.compact_thresholds,
        image=runner.image,
        display_size=runner.display_size,
    )

    def run():
        try:
            future.set_result(summarize(**options))
        except Exception as exc:
            future.set_exception(exc)

    Thread(target=run, daemon=True, name="codex-summary").start()
    return future


def memory(runner):
    return tuple(
        path.read_bytes() if path.exists() else None
        for path in (runner.working_path, runner.guide_path)
    )


class BackgroundCheckpoint:
    """Only the foreground runner can commit, after its tool delivery completes."""

    def __init__(self, record):
        self.record = record
        self.pending = None
        self.tail = []

    def begin_turn(self, session, items, continuing):
        if not self.pending:
            return
        if not continuing or self.session != session:
            self.pending = None
            self.tail.clear()
            return
        self.tail.append({"input": [x["text"] for x in items if x["type"] == "text"]})

    def add_result(self, tool, arguments, result):
        self.tail.append(
            {
                "tool": tool,
                "arguments": arguments,
                "success": result.success,
                "result": result.text,
            }
        )

    def advance(self, runner):
        limit = runner.compact_thresholds.checkpoint_auto_compact_limit
        try:
            if runner._last_context_tokens >= limit - 10000:
                raise OverflowError("Checkpoint headroom exhausted")
            if self.pending is None:
                self.session = runner._active_thread_id
                self.snapshot = memory(runner)
                self.started = time.monotonic()
                self.tail.clear()
                self.pending = launch(runner)
                self.record("async_compact_started", {"session_id": self.session})
                return True
            elapsed = time.monotonic() - self.started
            if not self.pending.done():
                if elapsed > 55:
                    raise TimeoutError("Checkpoint deadline exceeded")
                return True
            data = self.pending.result()
            if memory(runner) != self.snapshot:
                raise ValueError("Memory changed during checkpoint")
            working = data["working_memory"]
            if not isinstance(working, str) or not working.strip():
                raise ValueError("Empty summary")
            working += "\n\nNewer foreground turns (supersede summary, do not repeat actions):\n"
            working += "\n".join(
                json.dumps(row, ensure_ascii=False, separators=(",", ":"))
                for row in self.tail
            )
            if len(working) > MAX_WORKING_CHARS:
                raise OverflowError("Checkpoint delta too long")
        except Exception as exc:
            self.pending = None
            self.record("async_compact_fallback", {"reason": type(exc).__name__})
            return False

        self.pending = None
        controller = runner.controller
        controller.request_compact_checkpoint(reason="async_proactive_token_limit")
        saved = controller._save_compact_checkpoint(
            {"guide": data.get("guide"), "working_memory": working}
        )
        # A requested checkpoint without a ready marker uses the existing synchronous retry.
        self.record(
            "async_compact_result",
            {"saved": saved["ok"], "elapsed": elapsed, "entries": len(self.tail)},
        )
        self.tail.clear()
        return True
