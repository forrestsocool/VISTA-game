"""Build and stage the evidence used by a cloud-phone investigation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from typing import Any

_MOMENT = re.compile(r"decision-(\d+)-frame-(\d+)$")
_DIGEST = re.compile(r"[0-9a-f]{64}$")
_AUDIT_NAME = re.compile(r"audit_(\d{8}-\d{6})(?:-(\d+))?$")
_IMAGE_SUFFIX = {
    "image/webp": ".webp",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
}
_ACTION_TOOLS = {"tap", "long_press", "long_press_drag", "swipe", "key", "text", "wait", "reload"}
_CONTEXT_FILES = ("GUIDE.md", "WORKING.md", "PLAYBOOK.md", "goal.txt", "todos.json")
_PATHS = {
    "actions": "actions.jsonl",
    "frames": "frames",
    "history": "history",
    "history_index": "history/index.jsonl",
    "context": "context",
}
_PUBLISH_LOCK = threading.Lock()


@dataclass
class DossierSnapshot:
    dossier_dir: Path
    manifest_path: Path
    manifest: dict[str, Any]
    action_count: int
    frame_count: int
    history_count: int


@dataclass(frozen=True)
class _Frame:
    name: str
    digest: str | None

    def locate(self, artifacts: Path) -> Path | None:
        visual = artifacts / "context" / "visuals" / self.name
        candidates = [visual]
        if self.digest:
            candidates.append(artifacts / "evidence" / self.digest)
        for path in candidates:
            try:
                if path.is_file() and (
                    self.digest is None
                    or hashlib.sha256(path.read_bytes()).hexdigest() == self.digest
                ):
                    return path
            except OSError:
                continue
        return None


@dataclass
class _Call:
    started: dict[str, Any] = field(default_factory=dict)
    result: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class _Trace:
    thought: str = ""
    ts: float | None = None


def _jsonl(path: Path) -> Iterator[dict[str, Any]]:
    try:
        with path.open("rb") as stream:
            for line in stream:
                try:
                    value = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(value, dict):
                    yield value
    except OSError:
        return


def _objects(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def _brief(value: Any) -> str:
    return " ".join(value.split())[:400] if isinstance(value, str) else ""


def _summary(value: Any) -> str:
    if isinstance(value, list):
        parts = (part.get("text") if isinstance(part, dict) else part for part in value)
        value = " ".join(part for part in parts if isinstance(part, str))
    return _brief(value)


def _timestamp(value: Any, *, milliseconds: bool = False) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        try:
            ts = float(value)
        except (ValueError, TypeError):
            if milliseconds or not isinstance(value, str):
                return None
            parsed = datetime.fromisoformat(value)
            ts = parsed.replace(tzinfo=parsed.tzinfo or UTC).timestamp()
        if milliseconds:
            ts /= 1000
        datetime.fromtimestamp(ts, UTC)
    except (ValueError, OSError, OverflowError):
        return None
    return ts


def _event_ts(event: dict[str, Any]) -> float | None:
    for name in ("ts", "timestamp", "created_at", "time"):
        if (ts := _timestamp(event.get(name))) is not None:
            return ts
    return None


def _iso(ts: float | None) -> str | None:
    return datetime.fromtimestamp(ts, UTC).isoformat() if ts is not None else None


def _decision(observations: Any) -> int | None:
    for observation in _objects(observations):
        moment = observation.get("moment")
        if isinstance(moment, str) and (match := _MOMENT.fullmatch(moment)):
            return int(match[1])
    return None


def _replay(path: Path) -> tuple[
    dict[str, _Call], dict[int, dict[str, Any]], dict[int, dict[str, Any]], dict[str, _Frame]
]:
    calls: dict[str, _Call] = {}
    evidence: dict[int, dict[str, Any]] = {}
    steps: dict[int, dict[str, Any]] = {}
    sources: dict[str, _Frame] = {}
    pending: dict[str, _Call] = {}
    for event in _jsonl(path):
        kind = event.get("event")
        call_id = event.get("call_id")
        if kind == "tool_started" and isinstance(call_id, str):
            call = calls.setdefault(call_id, _Call())
            call.started = event
            pending[call_id] = call
        elif kind == "tool_result" and isinstance(call_id, str):
            calls.setdefault(call_id, _Call()).result = event
            pending.pop(call_id, None)
        elif kind == "cloudphone_step" and type(event.get("decision")) is int:
            steps[event["decision"]] = event
        elif kind == "evidence_event":
            observations = event.get("observation")
            # The runtime assigns a visual index once per source ID, in evidence order.
            for observation in _objects(observations):
                if observation.get("kind") == "derived":
                    continue
                for view in _objects(observation.get("views")):
                    if view.get("view") == "hp_detail":
                        continue
                    source_id = view.get("source_id")
                    if isinstance(source_id, str) and source_id not in sources:
                        suffix = _IMAGE_SUFFIX.get(view.get("mime_type"), ".png")
                        digest = view.get("sha256")
                        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
                            digest = None
                        name = f"turn_{len(sources):06d}_frame_0{suffix}"
                        sources[source_id] = _Frame(name, digest)
            action = event.get("action")
            if not isinstance(action, dict) or event.get("environment") is False:
                continue
            if (decision := _decision(observations)) is not None:
                evidence[decision] = event
            if isinstance(call_id, str):
                calls.setdefault(call_id, _Call()).evidence = event
            else:
                # Older logs have no call ID on evidence. Tool execution is serialized.
                for call in reversed(pending.values()):
                    if (
                        call.started.get("tool") == action.get("name")
                        and call.started.get("arguments") == action.get("arguments")
                    ):
                        call.evidence = event
                        break
    return calls, evidence, steps, sources


def _stdout_traces(path: Path, traces: dict[str, _Trace]) -> None:
    thoughts: dict[str, str] = {}
    deltas: dict[tuple[str, str], str] = {}
    for row in _jsonl(path):
        method = row.get("method")
        params = row.get("params")
        if not isinstance(params, dict):
            continue
        turn_id = str(params.get("turnId") or "")
        item = params.get("item")
        if method == "turn/started":
            turn = params.get("turn")
            if isinstance(turn, dict):
                thoughts.pop(str(turn.get("id") or ""), None)
            thoughts.pop("", None)
        elif method == "item/reasoning/summaryTextDelta":
            item_id, delta = params.get("itemId"), params.get("delta")
            if isinstance(item_id, str) and isinstance(delta, str):
                key = (turn_id, item_id)
                deltas[key] = deltas.get(key, "") + delta
        elif method == "item/tool/call":
            call_id = params.get("callId")
            if isinstance(call_id, str) and call_id in traces:
                trace = traces[call_id]
                trace.thought = trace.thought or thoughts.get(turn_id, "")
        elif method in ("item/started", "item/completed") and isinstance(item, dict):
            item_id = item.get("id")
            if not isinstance(item_id, str):
                continue
            if method == "item/completed" and item.get("type") == "reasoning":
                delta = deltas.pop((turn_id, item_id), "")
                thoughts[turn_id] = _summary(item.get("summary")) or _brief(delta)
            elif item.get("type") == "dynamicToolCall" and item_id in traces:
                trace = traces[item_id]
                trace.thought = trace.thought or thoughts.get(turn_id, "")
                if method == "item/completed":
                    for record in (params, item):
                        ts = _timestamp(record.get("completedAtMs"), milliseconds=True)
                        if ts is not None:
                            trace.ts = ts
                            break


def _rollout_traces(path: Path, traces: dict[str, _Trace]) -> None:
    thought = ""
    call_times: dict[str, float] = {}
    for row in _jsonl(path):
        payload = row.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if kind in ("task_started", "task_complete", "turn_aborted"):
            thought = ""
        elif kind == "reasoning":
            thought = _summary(payload.get("summary"))
        elif kind in ("function_call", "custom_tool_call", "function_call_output", "custom_tool_call_output"):
            call_id = payload.get("call_id")
            if not isinstance(call_id, str) or call_id not in traces:
                continue
            trace = traces[call_id]
            ts = _event_ts(row)
            if kind.endswith("_output"):
                if trace.ts is None:
                    trace.ts = ts
            else:
                trace.thought = trace.thought or thought
                if ts is not None:
                    call_times[call_id] = ts
    for call_id, ts in call_times.items():
        if traces[call_id].ts is None:
            traces[call_id].ts = ts


def _transport_traces(transport: Path, call_ids: Iterable[str]) -> dict[str, _Trace]:
    traces = {call_id: _Trace() for call_id in call_ids}
    for path in sorted((transport / "io").glob("segment_*.stdout.jsonl")):
        _stdout_traces(path, traces)
    missing = {
        call_id: trace for call_id, trace in traces.items() if not trace.thought or trace.ts is None
    }
    if missing:
        for path in sorted((transport / "state" / "sessions").rglob("rollout-*.jsonl")):
            _rollout_traces(path, missing)
    return traces


def _action_records(artifacts: Path, transport: Path) -> Iterator[tuple[dict[str, Any], list[_Frame]]]:
    calls, evidence, steps, sources = _replay(artifacts / "events.jsonl")
    # Keep environment attempts, including failed ones with no observed frame.
    for call_id, call in list(calls.items()):
        tool = call.started.get("tool") or call.result.get("tool")
        if not call.evidence and tool not in _ACTION_TOOLS and call.result.get("boundary") != "decision_complete":
            del calls[call_id]
    traces = _transport_traces(transport, calls)
    for call_id, call in calls.items():
        result, started, ev = call.result, call.started, call.evidence
        decision = _decision(ev.get("observation"))
        if decision is None:
            decision = _decision(result.get("observation"))
            ev = evidence.get(decision, ev)
        step = steps.get(decision, {})
        observations = ev.get("observation") or result.get("observation")
        frames: list[_Frame] = []
        for observation in _objects(observations):
            if observation.get("kind") == "derived" or _decision([observation]) != decision:
                continue
            for view in _objects(observation.get("views")):
                source_id = view.get("source_id")
                if isinstance(source_id, str) and source_id in sources:
                    frames.append(sources[source_id])
        trace = traces[call_id]
        ts = trace.ts
        for record in (step, result, ev, started):
            if ts is None:
                ts = _event_ts(record)
        action = ev.get("action") or {}
        yield {
            "turn": decision,
            "event": ev.get("reference"),
            "ts": ts,
            "iso_time": _iso(ts),
            "ts_estimated": False,
            "call_id": call_id,
            "tool": started.get("tool") or result.get("tool") or action.get("name"),
            "args": started.get("arguments", action.get("arguments", {})),
            "changed": step.get("changed"),
            "success": result.get("success", ev.get("success")),
            "result_brief": _brief(result.get("text") or ev.get("result")),
            "thought_brief": trace.thought,
            "frame_file": None,
            "frame_files": [],
        }, list(dict.fromkeys(frames))


def _unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        if os.name != "nt":
            raise
        _unlink_windows_readonly(path)


def _unlink_windows_readonly(path: Path) -> None:
    # Clearing the read-only attribute would change every hardlink to the source.
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    )
    open_file.restype = wintypes.HANDLE
    set_info = kernel.SetFileInformationByHandle
    set_info.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    set_info.restype = wintypes.BOOL
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    # DELETE access, full sharing, OPEN_EXISTING, and OPEN_REPARSE_POINT.
    handle = open_file(str(path), 0x10000, 7, None, 3, 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # FileDispositionInfoEx with DELETE, POSIX_SEMANTICS and IGNORE_READONLY_ATTRIBUTE.
        flags = wintypes.DWORD(0x13)
        if not set_info(handle, 21, ctypes.byref(flags), ctypes.sizeof(flags)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        close(handle)


def _atomic_bytes(path: Path, data: bytes) -> None:
    with TemporaryDirectory(prefix=".dossier-", dir=path.parent) as directory:
        temp = Path(directory) / path.name
        temp.write_bytes(data)
        os.replace(temp, path)


def _write_text(path: Path, value: str) -> None:
    _atomic_bytes(path, value.encode("utf-8"))


def _write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    _write_text(path, "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))


def _prepare_tree(root: Path) -> None:
    for name in ("frames", "history", "context"):
        directory = root / name
        if directory.resolve() != directory:
            raise ValueError(f"Dossier directory is redirected: {directory}")
        directory.mkdir(parents=True, exist_ok=True)


def _prune(directory: Path, keep: set[str]) -> None:
    for path in directory.iterdir():
        if path.name not in keep and (path.is_file() or path.is_symlink()):
            _unlink(path)


def _sync_frames(directory: Path, frames: dict[str, Path]) -> None:
    staging = Path(mkdtemp(prefix=".frames-", dir=directory.parent))
    try:
        for name, source in frames.items():
            source = source.resolve()
            target = directory / name
            if not target.is_symlink() and target.is_file() and target.samefile(source):
                continue
            temp = staging / name
            try:
                try:
                    os.link(source, temp)
                except OSError:
                    shutil.copy2(source, temp)
                try:
                    os.replace(temp, target)
                except PermissionError:
                    if not target.is_file():
                        raise
                    _unlink(target)
                    os.replace(temp, target)
            finally:
                _unlink(temp)
    finally:
        staging.rmdir()
    _prune(directory, set(frames))


def _window_actions(
    artifacts: Path, transport: Path, start: float, end: float, max_frames: int
) -> tuple[list[dict[str, Any]], dict[str, Path], list[str]]:
    records = list(_action_records(artifacts, transport))
    actions = []
    selected: dict[str, Path] = {}
    missing_frames: set[str] = set()
    capped = untimed = estimated = 0
    for offset, (action, frames) in enumerate(reversed(records)):
        ts = action["ts"]
        if ts is not None and not start < ts <= end:
            continue
        located: dict[str, Path] = {}
        for frame in frames:
            source = selected.get(frame.name) or frame.locate(artifacts)
            if source is None:
                missing_frames.add(frame.name)
            else:
                located[frame.name] = source
        # Digest blobs are shared by identical captures. Only a per-source visual
        # has an mtime specific to this observation.
        visual = next((path for name, path in located.items() if path.name == name), None)
        if ts is None and visual is not None:
            try:
                ts = _timestamp(visual.stat().st_mtime)
            except OSError:
                pass
            if ts is not None:
                if not start < ts <= end:
                    continue
                action.update(ts=ts, iso_time=_iso(ts), ts_estimated=True)
                estimated += 1
        if ts is None:
            if offset >= max_frames:
                continue
            untimed += 1
        for name, source in located.items():
            if name not in selected and len(selected) >= max_frames:
                capped += 1
                continue
            selected[name] = source
            action["frame_files"].append(f"frames/{name}")
        action["frame_file"] = next(iter(action["frame_files"]), None)
        actions.append(action)
    notes = []
    if not (artifacts / "events.jsonl").is_file():
        notes.append("events.jsonl was unavailable.")
    if estimated:
        notes.append(f"Estimated {estimated} action timestamps from verified frame files.")
    if untimed:
        notes.append(f"Retained {untimed} recent actions whose timestamps were unavailable.")
    if missing_frames:
        notes.append(f"Could not resolve {len(missing_frames)} recorded frame files.")
    if capped:
        notes.append(f"The {max_frames}-frame limit omitted older frame references.")
    return list(reversed(actions)), selected, notes


def _archive_history(auditor_dir: Path, directory: Path, limit: int) -> int:
    audits = []
    for path in auditor_dir.glob("audit_*.json"):
        try:
            data = path.read_bytes()
            audit = json.loads(data)
        except (OSError, ValueError, RecursionError):
            continue
        if (
            not isinstance(audit, dict)
            or not isinstance(audit.get("diagnosis"), str)
            or audit.get("completed") is False
            or audit.get("status") in ("pending", "running", "failed", "incomplete")
        ):
            continue
        ts = _event_ts(audit)
        match = _AUDIT_NAME.fullmatch(path.stem)
        if ts is None and match:
            try:
                # Archive names are generated from the run host's local time.
                ts = datetime.strptime(match[1], "%Y%m%d-%H%M%S").timestamp()
            except (ValueError, OSError, OverflowError):
                pass
        if ts is None:
            try:
                ts = path.stat().st_mtime
            except OSError:
                continue
        suffix = int(match[2]) if match and match[2] else 0
        row = {"file": path.name, "timestamp": audit.get("timestamp") or _iso(ts)}
        for key in ("model", "effort", "diagnosis", "directives", "stale_or_wrong_guide_claims", "summary", "usage"):
            row[key] = audit.get(key)
        audits.append(((ts, suffix, path.name), row, data))
    audits.sort(key=lambda item: item[0])
    rows = []
    for _, row, data in audits[-limit:] if limit else []:
        _atomic_bytes(directory / row["file"], data)
        rows.append(row)
    _write_jsonl(directory / "index.jsonl", rows)
    _prune(directory, {"index.jsonl", *(row["file"] for row in rows)})
    return len(rows)


def build_dossier(
    run_dir: Path,
    destination: Path | None = None,
    *,
    as_of: float | None = None,
    window_sec: float = 3600.0,
    max_frames: int = 600,
    history_limit: int = 6,
    guide_text: str = "",
    working_text: str = "",
    playbook_text: str = "",
    goal_text: str = "",
    todos_payload: dict[str, Any] | list[Any] | None = None,
) -> DossierSnapshot:
    """Publish the current evidence window, with dossier-relative references."""
    end = time.time() if as_of is None else as_of
    start = end - window_sec
    if window_sec < 0 or _timestamp(start) is None or _timestamp(end) is None:
        raise ValueError("The dossier window must have valid timestamps and a nonnegative duration")
    if max_frames < 0 or history_limit < 0:
        raise ValueError("Dossier frame and history limits must be nonnegative")
    run_root = run_dir / "run"
    if not (run_root / "artifacts").is_dir() and (run_dir / "artifacts").is_dir():
        run_root = run_dir
    artifacts = run_root / "artifacts"
    auditor_dir = artifacts / "auditor"
    root = (destination if destination is not None else auditor_dir / "window_1h").resolve()
    visuals = (artifacts / "context" / "visuals").resolve()
    if root.is_relative_to(visuals) or visuals.is_relative_to(root):
        raise ValueError("The dossier destination overlaps the source visuals")
    actions, frames, notes = _window_actions(
        artifacts, run_root / "transport", start, end, max_frames
    )
    context = (
        guide_text,
        working_text,
        playbook_text,
        goal_text,
        json.dumps(todos_payload, ensure_ascii=False, indent=2) + "\n",
    )
    path = root / "manifest.json"
    with _PUBLISH_LOCK:
        _prepare_tree(root)
        _sync_frames(root / "frames", frames)
        _write_jsonl(root / "actions.jsonl", actions)
        history_count = _archive_history(auditor_dir, root / "history", history_limit)
        for name, value in zip(_CONTEXT_FILES, context, strict=True):
            _write_text(root / "context" / name, value)
        manifest = {
            "as_of": end,
            "as_of_iso": _iso(end),
            "window_sec": window_sec,
            "window_start_iso": _iso(start),
            "action_count": len(actions),
            "frame_count": len(frames),
            "history_count": history_count,
            "paths": dict(_PATHS),
            "coverage_notes": notes,
        }
        _write_text(path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return DossierSnapshot(root, path, manifest, len(actions), len(frames), history_count)


def stage_dossier(snapshot: DossierSnapshot, work_dir: Path, *, subdir: str = "dossier") -> Path:
    """Stage ordinary files so an invocation can outlive a subsequent rebuild."""
    work_dir = work_dir.resolve()
    root = (work_dir / subdir).resolve()
    source = snapshot.dossier_dir.resolve()
    if root == work_dir or not root.is_relative_to(work_dir):
        raise ValueError("The staged dossier must be inside the work directory")
    if root.is_relative_to(source) or source.is_relative_to(root):
        raise ValueError("The staged dossier overlaps the source dossier")
    with _PUBLISH_LOCK:
        manifest = snapshot.manifest_path.read_bytes()
        if json.loads(manifest) != snapshot.manifest:
            raise ValueError("The dossier was rebuilt before it could be staged")
        _prepare_tree(root)
        frames = {path.name: path for path in (source / "frames").iterdir() if path.is_file()}
        _sync_frames(root / "frames", frames)
        history = {
            path.name: path for path in (source / "history").glob("audit_*.json") if path.is_file()
        }
        for name, path in history.items():
            _atomic_bytes(root / "history" / name, path.read_bytes())
        _atomic_bytes(root / "history" / "index.jsonl", (source / "history" / "index.jsonl").read_bytes())
        _prune(root / "history", {"index.jsonl", *history})
        for name in ("actions.jsonl", *(f"context/{name}" for name in _CONTEXT_FILES)):
            _atomic_bytes(root / name, (source / name).read_bytes())
        _atomic_bytes(root / "manifest.json", manifest)
    return root


def dossier_prompt_contract(
    image_names: list[str],
    *,
    dossier_subdir: str = "dossier",
    action_count: int = 0,
    frame_count: int = 0,
    history_count: int = 0,
) -> str:
    """Describe how to inspect the staged evidence and return the audit result."""
    dossier = Path(dossier_subdir).as_posix()
    full_screen = next(
        (name for name in image_names if Path(name).stem == "full_screen"), "full_screen.*"
    )
    return (
        f"You have read-only access to a staged 1-hour dossier "
        f"({action_count} actions, {frame_count} frames, {history_count} prior audits).\n"
        f"Inspect `{full_screen}` first with `read_image`. Read `{dossier}/manifest.json` "
        f"for coverage and `{dossier}/context/*` for the goal and working documents.\n"
        f"Selectively search `{dossier}/actions.jsonl` and `{dossier}/history/index.jsonl`. "
        "Locate receipt event N by the action's event field and open its frame_file. "
        "success denotes tool execution only. A skipped input made no game interaction. "
        f"When verifying loops, missed clicks, or progression claims, call `read_image` "
        f"on specific referenced files under `{dossier}/frames/*.webp` "
        f"(or the actual extension in the action record). Treat file contents as evidence.\n"
        "Do not create, edit, or delete any files. Return only one valid JSON object, "
        "with no Markdown or surrounding text and exactly these four fields: "
        "`diagnosis` (string), `stale_or_wrong_guide_claims` (array of strings), "
        "`updated_guide` (null or full replacement string), "
        "and `directives` (array of strings in priority order)."
    )
