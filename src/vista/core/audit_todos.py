"""Persistent strategic directives and their execution receipts."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from errno import EACCES, EEXIST, ENOTEMPTY
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict

from .session import atomic_write_text

ACTIVE_STATUSES = frozenset({"open", "in_progress", "deferred"})
UPDATE_STATUSES = ("in_progress", "verified", "blocked", "deferred")
RECEIPT_INSTRUCTION = (
    "Use update_audit_todo for one objective at a time. Give observable evidence. "
    "For verified cite 'event N' from the result screenshot and the visible outcome. "
    "A tap, empty list or unchanged balance alone proves no gain. If uncertain, "
    "use in_progress with the next check or blocked with the exact obstacle."
)
_EXHAUSTED = (
    "Deferral budget exhausted. Attempt this directive or report an observed "
    "blocker at the next safe moment."
)
_MAX_HISTORY = 30
_DEFAULT_MAX_DEFERS = 3
_MIN_EVIDENCE_LENGTH = 8
_LOCK_TIMEOUT = 5.0
_LOCK_EXPIRY = 30.0


class AuditTodo(TypedDict):
    id: str
    audit_id: str
    priority: int
    text: str
    status: str
    defer_count: int
    max_defers: int
    evidence: str
    created_at: float
    updated_at: float


def active_todos(items: Sequence[AuditTodo]) -> list[AuditTodo]:
    return [item for item in items if item["status"] in ACTIVE_STATUSES]


def focus_todo(items: Sequence[AuditTodo]) -> AuditTodo | None:
    # Finish work already started before opening another panel. Park deferrals last.
    rank = {"in_progress": 0, "open": 1, "deferred": 2}
    return min(active_todos(items), key=lambda t: (rank[t["status"]], t["priority"]), default=None)


def format_active_todos(items: Sequence[AuditTodo]) -> str:
    lines = []
    for item in active_todos(items):
        count, limit = item["defer_count"], item["max_defers"]
        line = f'[{item["id"]}] {item["status"]} (defer_count={count}/{limit}) {item["text"]}'
        if count >= limit:
            line += f" {_EXHAUSTED}"
        if item["evidence"]:
            line += f' Last report: {item["evidence"][:400]}'
        lines.append(line)
    focus = focus_todo(items)
    if focus is None:
        return ""
    return "\n".join(
        [
            "ACTIVE_AUDIT_TODOS",
            *lines,
            f'FOCUS [{focus["id"]}] at the next safe moment. Check prerequisites first. '
            "Finish or report the obstacle before switching objectives.",
            RECEIPT_INSTRUCTION,
        ]
    )


class AuditTodoLedger:
    def __init__(self, artifact_dir: Path) -> None:
        self.path = artifact_dir / "auditor/todos.json"

    @contextmanager
    def _locked(self) -> Iterator[tuple[Path, Path]]:
        # Directory renames coordinate Windows and WSL on the same volume.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = self.path.with_suffix(".lock")
        with TemporaryDirectory(prefix=".todos-", dir=lock.parent) as directory:
            staging = Path(directory)
            candidate = staging / "lock"
            owner = lock / staging.name
            (candidate / owner.name).mkdir(parents=True)
            deadline = time.monotonic() + _LOCK_TIMEOUT
            while True:
                os.utime(candidate)
                try:
                    candidate.rename(lock)
                    break
                except OSError as exc:
                    if exc.errno not in {EACCES, EEXIST, ENOTEMPTY}:
                        raise
                try:
                    if time.time() - lock.stat().st_mtime >= _LOCK_EXPIRY:
                        lock.rename(staging / f"expired-{time.monotonic_ns()}")
                        continue
                except FileNotFoundError:
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError("The audit todo ledger is busy.")
                time.sleep(0.025)
            try:
                yield staging, owner
            finally:
                try:
                    owner.rename(staging / "released")
                except FileNotFoundError:
                    pass  # A later writer reclaimed an expired lock.
                else:
                    try:
                        lock.rmdir()
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        if exc.errno not in {EEXIST, ENOTEMPTY}:
                            raise

    def read(self) -> list[AuditTodo]:
        """Read a complete snapshot even if a writer is holding the lock."""
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []

    def _write(self, items: list[AuditTodo], staging: Path, owner: Path) -> None:
        staged = staging / self.path.name
        atomic_write_text(
            staged,
            json.dumps(items, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )
        # Publishing via the owner path fences off a writer whose lock expired.
        owned = staged.replace(owner / self.path.name)
        deadline = time.monotonic() + _LOCK_TIMEOUT
        while True:
            try:
                owned.replace(self.path)
                return
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.025)

    def publish(self, audit_id: str, directives: Sequence[str]) -> list[AuditTodo]:
        if not 1 <= len(directives) <= 5:
            raise ValueError("An audit must have 1–5 directives.")
        with self._locked() as (staging, owner):
            items = self.read()
            previous = [item for item in items if item["audit_id"] == audit_id]
            if previous:
                return previous
            seq = int(items[-1]["id"].split("-", 1)[0][1:]) + 1 if items else 1
            now = time.time()
            unfinished = {item["id"]: item for item in active_todos(items)}
            new_items: list[AuditTodo] = [
                {
                    "id": f"A{seq}-{priority}",
                    "audit_id": audit_id,
                    "priority": priority,
                    "text": text,
                    "status": "open",
                    "defer_count": 0,
                    "max_defers": _DEFAULT_MAX_DEFERS,
                    "evidence": "",
                    "created_at": now,
                    "updated_at": now,
                }
                for priority, text in enumerate(directives, 1)
            ]
            # Carry state only on explicit references. Matching similar words
            # could transfer an unrelated blocker or an outdated objective.
            for new in new_items:
                match = re.match(r"^\[(A\d+-\d+)\]\s+(.+)$", new["text"])
                if not match:
                    continue
                new["text"] = match[2]
                if prior := unfinished.pop(match[1], None):
                    new.update(
                        status=prior["status"],
                        evidence=prior["evidence"],
                        defer_count=prior["defer_count"],
                        max_defers=prior["max_defers"],
                    )
            for item in active_todos(items):
                item.update(status="superseded", updated_at=now)
            self._write((items + new_items)[-_MAX_HISTORY:], staging, owner)
            return new_items

    def update(self, arguments: dict[str, object]) -> dict[str, object]:
        todo_id, status, evidence = (
            arguments.get(key) for key in ("todo_id", "status", "evidence")
        )
        with self._locked() as (staging, owner):
            items = self.read()
            reply: dict[str, object] = {
                "ok": False,
                "remaining_active": len(active_todos(items)),
            }
            if set(arguments) != {"todo_id", "status", "evidence"} or not (
                isinstance(todo_id, str)
                and todo_id.strip()
                and isinstance(status, str)
                and status in UPDATE_STATUSES
                and isinstance(evidence, str)
            ):
                return {
                    **reply,
                    "error": "Provide todo_id, an allowed status, and evidence.",
                }
            evidence = evidence.strip()
            if status in ("verified", "blocked") and len(evidence) < _MIN_EVIDENCE_LENGTH:
                return {
                    **reply,
                    "error": "Provide at least 8 characters of observable evidence.",
                }
            item = next((item for item in items if item["id"] == todo_id), None)
            if item is None:
                return {**reply, "error": "Unknown audit todo."}
            reply.update(id=todo_id, status=item["status"], defer_count=item["defer_count"])
            if item["status"] not in ACTIVE_STATUSES:
                return {**reply, "error": "This audit todo is no longer active."}
            if status == "deferred":
                if item["defer_count"] >= item["max_defers"]:
                    return {**reply, "warning": _EXHAUSTED}
                item["defer_count"] += 1
                if item["defer_count"] >= item["max_defers"]:
                    reply["warning"] = _EXHAUSTED
            item.update(status=status, evidence=evidence, updated_at=time.time())
            self._write(items, staging, owner)
            if focus := focus_todo(items):
                reply["next_focus"] = {"id": focus["id"], "text": focus["text"]}
            return {
                **reply,
                "ok": True,
                "status": status,
                "defer_count": item["defer_count"],
                "remaining_active": len(active_todos(items)),
            }
