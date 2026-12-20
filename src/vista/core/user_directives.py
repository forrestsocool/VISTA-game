"""Persistent, game-agnostic human directives shared by System-1 and System-2."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from errno import EACCES, EEXIST, ENOTEMPTY
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from .session import atomic_write_text

ACTIVE_STATUS = "active"
TERMINAL_STATUSES = ("verified", "blocked", "cancelled")
AGENT_UPDATE_STATUSES = ("verified", "blocked")
_MAX_HISTORY = 50
_MIN_EVIDENCE_LENGTH = 8
_LOCK_TIMEOUT = 5.0
_LOCK_EXPIRY = 30.0
_MAX_DIRECTIVE_CHARS = 1000
_MAX_EVIDENCE_CHARS = 1000


class UserDirective(TypedDict):
    id: str
    text: str
    status: str
    created_at: float
    updated_at: float
    injected_count: int
    last_injected_at: float | None
    evidence: str
    carried_from: NotRequired[str]


UPDATE_USER_DIRECTIVE_TOOL = {
    "name": "update_user_directive",
    "description": (
        "Report completion or an observed blocker for an active human directive "
        "(from ACTIVE_USER_DIRECTIVES). Keep acting on active directives until you "
        "verify the requested outcome on screen or observe a concrete blocker, then "
        "call this tool with observable live evidence."
    ),
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["directive_id", "status", "evidence"],
        "properties": {
            "directive_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 128,
            },
            "status": {
                "type": "string",
                "enum": list(AGENT_UPDATE_STATUSES),
            },
            "evidence": {
                "type": "string",
                "minLength": _MIN_EVIDENCE_LENGTH,
                "maxLength": _MAX_EVIDENCE_CHARS,
            },
        },
    },
    "annotations": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}


def active_directives(items: Sequence[UserDirective]) -> list[UserDirective]:
    return [item for item in items[-1:] if item.get("status") == ACTIVE_STATUS]


def format_user_directives(items: Sequence[UserDirective]) -> str:
    active = active_directives(items)
    if not active:
        return ""
    lines = [
        "ACTIVE_USER_DIRECTIVES (High-priority human instructions; take precedence over "
        "routine autonomous farming/audits while respecting hard safety redlines: no real-money "
        "purchases, no unauthorized paid-currency spending, no disposing of equipped/tradable "
        "assets, and no destructive-risk actions):",
    ]
    for idx, item in enumerate(active, 1):
        lines.append(f"{idx}. [{item['id']}] {item['text']}")
    lines.append(
        "This order supersedes all previous human orders. Prioritize it now. When completed on screen or genuinely "
        "blocked by a verified obstacle, call update_user_directive(directive_id=..., "
        "status='verified'|'blocked', evidence=...) with concrete live evidence."
    )
    return "\n".join(lines)


def _normalize_item(raw: dict[str, Any]) -> UserDirective | None:
    directive_id = str(raw.get("id") or "").strip()
    text = str(raw.get("text") or "").strip()
    if not directive_id or not text:
        return None
    status = str(raw.get("status") or ACTIVE_STATUS).strip().lower()
    if status not in {ACTIVE_STATUS, *TERMINAL_STATUSES}:
        status = ACTIVE_STATUS
    created_at = float(raw.get("created_at") or time.time())
    updated_at = float(raw.get("updated_at") or created_at)
    injected_count = max(0, int(raw.get("injected_count") or 0))
    last_injected = raw.get("last_injected_at")
    last_injected_at = float(last_injected) if last_injected is not None else None
    evidence = str(raw.get("evidence") or "").strip()
    item: UserDirective = {
        "id": directive_id,
        "text": text[:_MAX_DIRECTIVE_CHARS],
        "status": status,
        "created_at": created_at,
        "updated_at": updated_at,
        "injected_count": injected_count,
        "last_injected_at": last_injected_at,
        "evidence": evidence[:_MAX_EVIDENCE_CHARS],
    }
    if carried := str(raw.get("carried_from") or "").strip():
        item["carried_from"] = carried
    return item


class UserDirectiveLedger:
    """Thread/process-safe JSON store for persistent human directives."""

    def __init__(self, control_dir: Path) -> None:
        self.control_dir = control_dir
        self.path = control_dir / "user_directives.json"
        self._lock_dir = control_dir / ".user_directives.lock"

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.control_dir.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + _LOCK_TIMEOUT
        while True:
            try:
                os.mkdir(self._lock_dir)
                break
            except FileExistsError:
                try:
                    age = time.time() - self._lock_dir.stat().st_mtime
                    if age > _LOCK_EXPIRY:
                        os.rmdir(self._lock_dir)
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out acquiring lock {self._lock_dir}")
                time.sleep(0.02)
            except OSError as exc:
                if exc.errno not in {EEXIST, EACCES} or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
        try:
            yield
        finally:
            try:
                os.rmdir(self._lock_dir)
            except OSError as exc:
                if exc.errno not in {ENOTEMPTY}:
                    pass

    def _read_unlocked(self) -> list[UserDirective]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return []
        if not isinstance(raw, list):
            return []
        items: list[UserDirective] = []
        for entry in raw:
            if isinstance(entry, dict):
                normalized = _normalize_item(entry)
                if normalized is not None:
                    items.append(normalized)
        # Old ledgers could contain several active rows. A closed newest
        # directive must never uncover a previous order.
        for item in items[:-1]:
            if item["status"] == ACTIVE_STATUS:
                item.update(status="cancelled", evidence="已被后续指令替代")
        return items

    def _write_unlocked(self, items: Sequence[UserDirective]) -> None:
        active = [item for item in items if item["status"] == ACTIVE_STATUS]
        closed = [item for item in items if item["status"] != ACTIVE_STATUS]
        keep_closed = max(0, _MAX_HISTORY - len(active))
        trimmed = [*closed[-keep_closed:], *active] if keep_closed else list(active)
        trimmed.sort(key=lambda item: (item["created_at"], item["id"]))
        atomic_write_text(
            self.path,
            json.dumps(trimmed, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )

    def read(self) -> list[UserDirective]:
        return self._read_unlocked()

    def active(self) -> list[UserDirective]:
        return active_directives(self._read_unlocked())

    def add(
        self,
        text: str,
        *,
        directive_id: str | None = None,
        created_at: float | None = None,
    ) -> UserDirective:
        cleaned = " ".join(str(text or "").strip().split())
        if not cleaned:
            raise ValueError("Directive text must not be empty.")
        cleaned = cleaned[:_MAX_DIRECTIVE_CHARS]
        now = float(created_at) if created_at is not None else time.time()
        did = (directive_id or f"dir-{time.time_ns()}").strip()
        with self._locked():
            items = self._read_unlocked()
            for existing in items:
                if existing["id"] == did:
                    return existing
            # Never replay an older inbox notification, even after history trimming.
            if items and created_at is not None and now < items[-1]["created_at"]:
                return items[-1]
            for existing in items:
                if existing["status"] == ACTIVE_STATUS:
                    existing.update(status="cancelled", updated_at=now, evidence="已被新指令替代")
            item: UserDirective = {
                "id": did,
                "text": cleaned,
                "status": ACTIVE_STATUS,
                "created_at": now,
                "updated_at": now,
                "injected_count": 0,
                "last_injected_at": None,
                "evidence": "",
            }
            items.append(item)
            self._write_unlocked(items)
            return item

    def update(
        self,
        directive_id: str,
        status: str,
        *,
        evidence: str = "",
    ) -> UserDirective:
        target = str(directive_id or "").strip()
        norm_status = str(status or "").strip().lower()
        if norm_status not in TERMINAL_STATUSES:
            raise ValueError(f"Unsupported directive status: {status!r}")
        cleaned_evidence = str(evidence or "").strip()[:_MAX_EVIDENCE_CHARS]
        if norm_status in AGENT_UPDATE_STATUSES and len(cleaned_evidence) < _MIN_EVIDENCE_LENGTH:
            raise ValueError(
                f"Evidence must be at least {_MIN_EVIDENCE_LENGTH} characters for {norm_status}."
            )
        now = time.time()
        with self._locked():
            items = self._read_unlocked()
            for item in items:
                if item["id"] == target:
                    if item["status"] != ACTIVE_STATUS:
                        return item
                    item["status"] = norm_status
                    item["updated_at"] = now
                    if cleaned_evidence:
                        item["evidence"] = cleaned_evidence
                    self._write_unlocked(items)
                    return item
        raise KeyError(f"Unknown user directive: {target}")

    def cancel(
        self,
        directive_id: str | None = None,
        *,
        reason: str = "Cancelled by user",
    ) -> list[UserDirective]:
        target = str(directive_id or "").strip() or None
        now = time.time()
        cancelled: list[UserDirective] = []
        with self._locked():
            items = self._read_unlocked()
            for item in items:
                if item["status"] != ACTIVE_STATUS:
                    continue
                if target is not None and item["id"] != target:
                    continue
                item["status"] = "cancelled"
                item["updated_at"] = now
                if reason:
                    item["evidence"] = reason[:_MAX_EVIDENCE_CHARS]
                cancelled.append(dict(item))  # type: ignore[arg-type]
            if cancelled:
                self._write_unlocked(items)
        return cancelled

    def mark_injected(self, ids: Sequence[str]) -> None:
        id_set = {str(did).strip() for did in ids if str(did).strip()}
        if not id_set:
            return
        now = time.time()
        with self._locked():
            items = self._read_unlocked()
            changed = False
            for item in items:
                if item["id"] in id_set and item["status"] == ACTIVE_STATUS:
                    item["injected_count"] = int(item.get("injected_count") or 0) + 1
                    item["last_injected_at"] = now
                    changed = True
            if changed:
                self._write_unlocked(items)

    def carry_over_from(self, previous_control_dir: Path, *, max_age_sec: float = 24 * 3600) -> list[UserDirective]:
        prev = UserDirectiveLedger(previous_control_dir)
        if not prev.path.is_file():
            return []
        now = time.time()
        prior_active = [
            item
            for item in prev.active()
            if (now - float(item.get("updated_at") or item.get("created_at") or now)) <= max_age_sec
        ]
        if not prior_active:
            return []
        carried: list[UserDirective] = []
        with self._locked():
            items = self._read_unlocked()
            if items:
                return []
            for old in prior_active:
                copied: UserDirective = {
                    **old,
                    "carried_from": previous_control_dir.parent.name,
                }
                items.append(copied)
                carried.append(copied)
            if carried:
                self._write_unlocked(items)
        return carried
