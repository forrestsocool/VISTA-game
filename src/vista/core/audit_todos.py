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
from typing import NotRequired, TypedDict

from .session import atomic_write_text

ACTIVE_STATUSES = frozenset({"open", "in_progress", "deferred"})
UPDATE_STATUSES = ("in_progress", "verified", "blocked", "deferred")
RECEIPT_INSTRUCTION = (
    "Proposals never authorize spending. Use update_audit_todo for one objective at a time. "
    "Give observable evidence. "
    "For verified cite 'event N' from the result screenshot and the visible outcome. "
    "A tap, empty list or unchanged balance alone proves no gain. If uncertain, "
    "use in_progress with the next check or blocked with the exact obstacle."
    " For gains cite two distinct frames in order, e.g. event 12 -> event 20 "
    "metric=100->120 source=farm. Replace metric with the exact [gain:...] key. "
    "Use ungrouped digits and source=chest, "
    "mail, quest, upgrade, farm or other. Separate one-off income."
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
_METRIC = r"[a-z][a-z0-9_]{0,31}"
_EVENT = r"\bevent[ =#]+(\d{1,9})(?!\d)"
_PAIR = re.compile(rf"{_EVENT}\s*(?:->|→)\s*{_EVENT}", re.I)
_GAIN = re.compile(rf"^\[gain:({_METRIC})\]\s*(?=\S)")
_DIRECTIVE = re.compile(r"^(?:\[after (A\d+-\d+)\]\s*)?(?:\[(A\d+-\d+)\]\s*)?(\S.*)$")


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
    after: NotRequired[str]
    generation: NotRequired[int]
    checkpoint: NotRequired[bool]
    review_focus: NotRequired[bool]
    gain: NotRequired[str]
    measurements: NotRequired[list[dict[str, object]]]
    proposed_by: NotRequired[str]
    kind: NotRequired[str]
    task: NotRequired[str]


def measurements(evidence: str) -> list[dict[str, object]]:
    """Keep model-reported deltas separate from the automatic HUD samples."""
    # Scope each delta to its explicit pair. A later citation may only explain
    # the result (or introduce an entirely separate measurement).
    pairs = list(_PAIR.finditer(evidence))
    if not pairs:
        return _deltas(evidence, [int(n) for n in re.findall(_EVENT, evidence, re.I)])
    result = []
    for index, pair in enumerate(pairs):
        end = pairs[index+1].start() if index+1 < len(pairs) else len(evidence)
        result.extend(_deltas(evidence[pair.end():end], [int(n) for n in pair.groups()]))
    return result


def _parse_metric_number(raw: str) -> int | float:
    return float(raw) if "." in raw else int(raw)


def _deltas(evidence: str, frames: list[int]) -> list[dict[str, object]]:
    if len(frames) != 2 or frames[1] <= frames[0]:
        return []
    source = re.search(r"\bsource=(chest|mail|quest|upgrade|farm|other)\b", evidence)
    results: list[dict[str, object]] = []
    for metric, a_raw, b_raw in re.findall(
        rf"\b({_METRIC})="
        r"(?<!,)(\d{1,15}(?:\.\d{1,6})?)(?!,\d)->(\d{1,15}(?:\.\d{1,6})?)(?!\d|,\d|\.\d)",
        evidence,
    ):
        before = _parse_metric_number(a_raw)
        after = _parse_metric_number(b_raw)
        delta: int | float = (
            round(after - before, 6)
            if isinstance(before, float) or isinstance(after, float)
            else after - before
        )
        results.append(
            dict(
                metric=metric,
                before=before,
                after=after,
                delta=delta,
                source=source[1] if source else "unknown",
                frames=[frames[0], frames[-1]],
            )
        )
    return results


def _would_cycle(items: dict[str, AuditTodo], child: str, parent: str) -> bool:
    visited = {child}
    while parent in items:
        if parent in visited:
            return True
        visited.add(parent)
        parent = items[parent].get("after", "")
    return False


def active_todos(items: Sequence[AuditTodo]) -> list[AuditTodo]:
    return [item for item in items if item["status"] in ACTIVE_STATUSES]


def focus_todo(items: Sequence[AuditTodo]) -> AuditTodo | None:
    # Finish work already started before opening another panel. Park deferrals last.
    rank = {"in_progress": 0, "open": 1, "deferred": 2}
    ready = [item for item in active_todos(items) if not item.get("after")]
    return min(ready, key=lambda t: (0 if t.get("review_focus") else rank[t["status"]],
                                    t["priority"]), default=None)


def proposal_text(item: AuditTodo) -> str:
    prefix = f'[schedule {item["task"]}] ' if item.get("task") else ""
    if item.get("checkpoint"):
        return item["text"]
    if item.get("kind") == "observation":
        return f'{prefix}{item["text"]} (Read only)'
    if item.get("kind") == "outcome":
        return f'{prefix}{item["text"]} (Goal only, no spending authority)'
    return f'{prefix}{item["text"]} (Free steps only from this unverified proposal)'


def format_active_todos(items: Sequence[AuditTodo], *, reminder: bool = False) -> str:
    lines = []
    for item in active_todos(items):
        count, limit = item["defer_count"], item["max_defers"]
        line = f'[{item["id"]}] {item["status"]} (defer_count={count}/{limit}) {proposal_text(item)}'
        if item.get("after"):
            line += f' Waiting for [{item["after"]}].'
        if count >= limit:
            line += f" {_EXHAUSTED}"
        if item["evidence"]:
            line += f' Last report: {item["evidence"][:400]}'
        lines.append(line)
    focus = focus_todo(items)
    if focus is None:
        return ""
    if reminder:
        metric = focus.get("gain")
        evidence = (f"event N -> event M {metric}=before->after source=..." if metric
                    else "event N and the observed result")
        return "\n".join(["ACTIVE_AUDIT_TODOS", *lines,
            f'FOCUS [{focus["id"]}] when safe. Verify prerequisites. '
            f'Use update_audit_todo with {evidence} or report the blocker.'])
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

    def ensure_checkpoint(self, text: str, objective: str, *, task: str = "", due: float = 0) -> None:
        """Queue a sensor-triggered recheck without replacing a strategic review."""
        with self._locked() as (staging, owner):
            items = self.read()
            if task:
                if len(active_todos(items)) >= 6 or any(
                    item.get("task") == task and (item["status"] in ACTIVE_STATUSES
                        or item["updated_at"] >= due) for item in items
                ):
                    return
            elif any(objective in item["text"] and (item["status"] in ACTIVE_STATUSES
                   or item["status"] == "verified") for item in items):
                return
            now = time.time()
            latest = items[-1]["audit_id"] if items else "checkpoint"
            checkpoint = AuditTodo(
                id=f"A0-{1 + max((int(t['id'][3:]) for t in items if t['id'].startswith('A0-')), default=0)}",
                audit_id=latest, priority=0, text=text,
                status="open", defer_count=0, max_defers=_DEFAULT_MAX_DEFERS,
                evidence="", created_at=now, updated_at=now, checkpoint=True,
            )
            if task:
                checkpoint.update(task=task, kind="observation")
            self._write(items + [checkpoint], staging, owner)

    def publish(self, audit_id: str, directives: Sequence[str], *,
                kinds: Sequence[str] | None = None,
                tasks: Sequence[str] | None = None,
                snapshot: Sequence[AuditTodo] | None = None) -> list[AuditTodo]:
        if not 1 <= len(directives) <= 5:
            raise ValueError("An audit must have 1–5 directives.")
        with self._locked() as (staging, owner):
            items = self.read()
            previous = [item for item in items if item["audit_id"] == audit_id]
            if previous:
                return previous
            seq = max((t.get("generation", int(t["id"].split("-")[0][1:]))
                       for t in items), default=0) + 1
            now = time.time()
            unfinished = {item["id"]: item for item in active_todos(items)}
            new_items: list[AuditTodo] = [
                {
                    "id": f"A{seq}-{priority}",
                    "audit_id": audit_id,
                    "proposed_by": audit_id,
                    "kind": kinds[priority - 1] if kinds else "unspecified",
                    **({"task": tasks[priority - 1]} if tasks and tasks[priority - 1] else {}),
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
            if snapshot is not None:
                # Live reviews run concurrently with the player. Reconcile while
                # holding the receipt lock; never rename an outstanding ID.
                known = {t["id"]: t for t in items}
                seen = {t["id"]: t for t in snapshot}
                queue: list[AuditTodo] = []
                for new in new_items:
                    match = _DIRECTIVE.fullmatch(new["text"].strip())
                    if not match:
                        continue
                    dependency, ref, text = match.groups()
                    if new.get("task") and any(t.get("task") == new["task"] and t["id"] != ref
                                               for t in [*unfinished.values(), *queue]):
                        continue
                    if re.match(r"^\[(?:after )?A\d+-\d+\]", text):
                        continue
                    if dependency:
                        if dependency not in seen or dependency not in known:
                            continue
                        status = known[dependency]["status"]
                        if status in ACTIVE_STATUSES:
                            new["after"] = dependency
                        elif status != "verified":
                            continue
                    gain = _GAIN.match(text)
                    if gain:
                        new["gain"] = gain[1]
                        text = text[gain.end():]
                    elif text.startswith("[gain:"):
                        continue  # Never silently turn an invalid gain into a check.
                    if ref:
                        if ref not in seen or ref not in unfinished:
                            continue
                        current = unfinished[ref]
                        if new.get("task") and current.get("task", new["task"]) != new["task"]:
                            continue
                        if (new["kind"] != "unspecified" and current.get("kind", "unspecified") != "unspecified"
                                and current["kind"] != new["kind"]):
                            continue
                        if current["updated_at"] == seen[ref]["updated_at"]:
                            if "after" in new:
                                if (current.get("after", dependency) != dependency
                                        or _would_cycle(known, ref, dependency)):
                                    continue
                                current["after"] = dependency
                            if gain:
                                current.setdefault("gain", gain[1])
                            tag = f'[gain:{current["gain"]}] ' if current.get("gain") else ""
                            current["text"] = tag + text
                            current["proposed_by"] = audit_id
                            if new.get("task"):
                                current["task"] = new["task"]
                            if current.get("kind", "unspecified") == "unspecified":
                                current["kind"] = new["kind"]
                        queue.append(unfinished.pop(ref))
                        continue
                    new["text"] = (f"[gain:{gain[1]}] " if gain else "") + text
                    if any(t["text"] == new["text"] for t in [*unfinished.values(), *queue]):
                        continue
                    if new["kind"] == "observation" and not new.get("task") and any(
                        t["status"] == "verified" and t["text"] == new["text"] for t in items
                    ):
                        continue
                    # Bound new work, never evict existing unresolved objectives.
                    if len(queue) + len(unfinished) < 6:
                        queue.append(new)
                # An explicit first choice can outrank parked work omitted from
                # this review. Preserve receipts and protect concurrent progress.
                first = queue[0] if queue else None
                queue.extend(unfinished.values())
                for item in queue:
                    item.pop("review_focus", None)
                # Schedule a prerequisite ahead of unrelated fresh work.
                required = {t.get("after") for t in queue}
                queue.sort(key=lambda t: not (t["id"] in required or t.get("checkpoint")))
                def unchanged(t: AuditTodo) -> bool:
                    prior = seen.get(t["id"])
                    return prior is not None and prior["updated_at"] == t["updated_at"]

                ongoing = [t for t in queue if t["status"] == "in_progress"]
                if (first and queue[0] is first and not first.get("after")
                        and (first["id"] not in known or unchanged(first))
                        and not (first["status"] == "deferred" and first["defer_count"])
                        and ongoing and all(t["id"] in unfinished and unchanged(t) for t in ongoing)):
                    first["review_focus"] = True
                for priority, item in enumerate(queue, 1):
                    item.update(audit_id=audit_id, priority=priority, generation=seq)
                closed = [t for t in items if t["status"] not in ACTIVE_STATUSES]
                self._write((closed + queue)[-_MAX_HISTORY:], staging, owner)
                return queue
            # Standalone replacement without an audit snapshot.
            # Carry state only on explicit references. Matching similar words
            # could transfer an unrelated blocker or an outdated objective.
            for new in new_items:
                match = re.match(r"^\[(A\d+-\d+)\]\s*(.+)$", new["text"])
                if match:
                    new["text"] = match[2]
                if gain := _GAIN.match(new["text"]):
                    new["gain"] = gain[1]
                elif new["text"].startswith("[gain:"):
                    raise ValueError("Invalid gain metric.")
                if match and (prior := unfinished.pop(match[1], None)):
                    if metric := prior.get("gain"):
                        new["gain"] = metric
                        new["text"] = f"[gain:{metric}] " + _GAIN.sub("", new["text"])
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
            if item.get("after") and status != "blocked":
                return {**reply, "error": f'Finish prerequisite {item["after"]} first.'}
            readings = measurements(evidence)
            if status == "verified" and (metric := item.get("gain")):
                if not any(r["metric"] == metric and int(r["delta"]) > 0 for r in readings):
                    return {**reply, "required_gain": metric,
                            "error": f"Need rising {metric}. Cite a pair, e.g. event 1 -> event 8 "
                            f"{metric}=100->120 source=quest. Otherwise report blocked/in_progress."}
            if status == "deferred":
                if item["defer_count"] >= item["max_defers"]:
                    return {**reply, "warning": _EXHAUSTED}
                item["defer_count"] += 1
                if item["defer_count"] >= item["max_defers"]:
                    reply["warning"] = _EXHAUSTED
            for task in items:
                if task is item or status == "in_progress":
                    task.pop("review_focus", None)
            item.update(status=status, evidence=evidence, updated_at=time.time())
            if readings:
                item["measurements"] = (item.get("measurements", []) + readings)[-12:]
            if status in ("verified", "blocked"):
                for child in active_todos(items):
                    if child.get("after") == todo_id:
                        child.pop("after")
                        child.update(
                            status="in_progress" if status == "verified" else "deferred",
                            priority=0, updated_at=time.time(),
                            evidence=f"Prerequisite {todo_id} {status}: {evidence[:240]}. "
                                     "Recheck eligibility before proceeding.",
                        )
            self._write(items, staging, owner)
            if focus := focus_todo(items):
                reply["next_focus"] = {"id": focus["id"], "text": proposal_text(focus)}
            return {
                **reply,
                "ok": True,
                "status": status,
                "defer_count": item["defer_count"],
                "remaining_active": len(active_todos(items)),
            }
