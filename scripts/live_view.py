#!/usr/bin/env python3
"""VISTA Live Console: 1 FPS stream, pure-UI transient controls, document center, and evolution analytics."""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import math
import os
import re
import sys
import threading
import time
from bisect import bisect_left, insort_right
from collections import Counter, deque
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

if __package__:
    from .wentian import Wentian
else:
    from wentian import Wentian

from vista.benchmarks.cloudphone.liveness import handoff
from vista.benchmarks.cloudphone.takeover import TakeoverMonitor
from vista.benchmarks.cloudphone.auditor import (  # noqa: E402
    compose_effective_goal,
    parse_focus_goal_text,
    pending_focus,
)
from vista.core.playbook import (  # noqa: E402
    MAX_PLAYBOOK_CHARS,
    Playbook,
    parse_playbook_command,
)
from vista.core.user_directives import UserDirectiveLedger  # noqa: E402

ACTION_TOOLS = frozenset(
    {"tap", "long_press", "long_press_drag", "tap_sequence", "swipe", "key", "text", "wait", "reload"}
)
BEIJING = timezone(timedelta(hours=8))
MAX_RECENT_ACTIONS = 16
MAX_TIMELINE_ITEMS = 120
MAX_UPDATE_EVENTS = 160
TREND_WINDOWS = (900, 3600, 21600, 86400)
TREND_BINS = 60
VIEWER_IDLE_TIMEOUT_SECONDS = 10.0
TAP_BUCKET_PX = 20
PLAYBOOK_USAGE = "请在界面「参考攻略 (PLAYBOOK.md)」编辑器中直接替换、追加或清空内容"
MAX_COMMAND_BYTES = 20_000
# An escaped Unicode character can take up to 12 bytes in a JSON string.
MAX_PLAYBOOK_REQUEST_BYTES = 12 * MAX_PLAYBOOK_CHARS + 2048
ARTIFACT_IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _read_dict(path: Path) -> dict[str, Any] | None:
    value = _read_json(path)
    return value if isinstance(value, dict) else None


def _read_text_with_mtime(paths: tuple[Path, ...]) -> tuple[str, float | None]:
    for path in paths:
        try:
            stat = path.stat()
            if stat.st_size >= 0 and path.is_file():
                return path.read_text(encoding="utf-8", errors="replace"), stat.st_mtime
        except OSError:
            continue
    return "", None


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _iter_jsonl(path: Path):
    try:
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                line = line.strip()
                if not line:
                    continue
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(value, dict):
                    yield value
    except OSError:
        return


def _tap_bucket(tool: str | None, arguments: Any) -> tuple[int, int] | None:
    if tool not in {"tap", "long_press"} or not isinstance(arguments, dict):
        return None
    x, y = arguments.get("x"), arguments.get("y")
    if isinstance(x, (int, float)) and isinstance(y, (int, float)):
        if math.isfinite(x) and math.isfinite(y):
            return (int(x) // TAP_BUCKET_PX * TAP_BUCKET_PX, int(y) // TAP_BUCKET_PX * TAP_BUCKET_PX)
    return None


class LiveCapture:
    """On-demand low-FPS CDP JPEG capturer suitable for headless / VPS runs."""

    def __init__(
        self,
        cdp_url: str,
        *,
        fps: float = 1.0,
        quality: int = 62,
        capture_selector: str | None = "video",
        capture_target: str = "element",
        page_url_match: str | None = None,
    ) -> None:
        self.cdp_url = cdp_url
        self.fps = max(0.2, min(fps, 30.0))
        self.interval = 1.0 / self.fps
        self.quality = max(20, min(quality, 95))
        self.capture_selector = capture_selector
        self.capture_target = capture_target
        self.page_url_match = (page_url_match or "").strip() or None
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._frame: bytes | None = None
        self._updated = 0.0
        self._seq = 0
        self._stream_id = ""
        self._frame_times: deque[float] = deque(maxlen=30)
        self._cached_info: dict[str, Any] | None = None
        self._cached_info_at = 0.0
        self._error: str | None = None
        self._last_viewer_at = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def touch_viewer(self) -> None:
        with self._lock:
            self._last_viewer_at = time.time()

    def confirm_stream(self) -> bool:
        """Wake idle capture and wait for two frames from the current player."""
        with self._cond:
            self._last_viewer_at = time.time()
            before = self._seq
            self._cond.wait_for(
                lambda: self._stop.is_set() or self._seq >= before + 2,
                timeout=max(8.0, 3 * self.interval),
            )
            return not self._stop.is_set() and self._frame is not None and self._seq >= before + 2

    def latest(self) -> tuple[bytes | None, float, str | None]:
        with self._lock:
            self._last_viewer_at = time.time()
            return self._frame, self._updated, self._error

    def wait_next(self, last_seq: int, timeout: float = 1.0) -> tuple[bytes | None, int, float, str | None]:
        with self._cond:
            self._last_viewer_at = time.time()
            if (self._frame is None or self._seq == last_seq) and not self._stop.is_set():
                self._cond.wait(timeout=timeout)
            self._last_viewer_at = time.time()
            return self._frame, self._seq, self._updated, self._error

    def status(self) -> dict[str, Any]:
        with self._lock:
            actual_fps = 0.0
            if len(self._frame_times) >= 2:
                span = self._frame_times[-1] - self._frame_times[0]
                if span > 0:
                    actual_fps = round((len(self._frame_times) - 1) / span, 1)
            return {
                "fps": self.fps,
                "actual_fps": actual_fps,
                "updated": self._updated,
                "stream_id": self._stream_id,
                "has_frame": self._frame is not None,
                "error": self._error,
            }

    def stop(self) -> None:
        self._stop.set()
        with self._cond:
            self._cond.notify_all()

    def _pick_page(self, browser: Any) -> Any | None:
        contexts = browser.contexts
        if not contexts:
            return None
        pages = [page for context in contexts for page in context.pages]
        if not pages:
            return None
        if self.page_url_match:
            for page in pages:
                try:
                    if not page.is_closed() and self.page_url_match in (page.url or ""):
                        return page
                except Exception:
                    continue
            return None
        for page in pages:
            try:
                if "player-window" in (page.url or ""):
                    return page
            except Exception:
                continue
        return pages[0]

    def _capture_page(self, page: Any, cdp: Any) -> bytes:
        from vista.benchmarks.cloudphone.environment import capture_surface

        if page.is_closed():
            raise RuntimeError("Target page is closed")
        now = time.monotonic()
        info = self._cached_info
        if info is None or now - self._cached_info_at >= 2.0:
            selector = (
                self.capture_selector
                if self.capture_target != "page" and self.capture_selector
                else ""
            )
            info = page.evaluate(
                """(sel) => {
                    let target = null;
                    if (sel) {
                        const el = document.querySelector(sel);
                        if (el && (!(el instanceof HTMLVideoElement) ||
                                   (el.readyState >= 2 && el.videoWidth > 0))) {
                            const r = el.getBoundingClientRect();
                            if (r.width > 20 && r.height > 20) {
                                target = {x: r.x, y: r.y, width: r.width, height: r.height};
                            }
                        }
                    }
                    return {viewport: {width: innerWidth, height: innerHeight}, target};
                }""",
                selector,
            )
            if selector == "video" and self.page_url_match and not info.get("target"):
                raise RuntimeError("Player video unavailable")
            self._cached_info = info
            self._cached_info_at = now
        frame, _ = capture_surface(
            cdp,
            info["viewport"],
            info.get("target"),
            jpeg_quality=self.quality,
            image_format="jpeg",
        )
        return frame.png

    def _run(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:  # pragma: no cover - optional runtime dependency
            with self._lock:
                self._error = f"playwright unavailable: {exc}"
            return
        while not self._stop.is_set():
            try:
                with sync_playwright() as playwright:
                    browser = playwright.chromium.connect_over_cdp(
                        self.cdp_url, timeout=10_000
                    )
                    attached_page = None
                    cdp = None
                    while not self._stop.is_set():
                        with self._lock:
                            idle = (
                                self._updated > 0
                                and time.time() - self._last_viewer_at
                                > VIEWER_IDLE_TIMEOUT_SECONDS
                            )
                        if idle:
                            self._stop.wait(0.5)
                            continue
                        page = self._pick_page(browser)
                        if page is None or page.is_closed():
                            # context.pages is cached. Sleeping here never pumps
                            # Playwright events for a replacement player window.
                            raise RuntimeError("Player window unavailable")
                        started = time.monotonic()
                        new_player = page is not attached_page
                        if new_player:
                            if cdp is not None:
                                try:
                                    if attached_page is not None and not attached_page.is_closed():
                                        cdp.detach()
                                except Exception:
                                    pass
                            page.set_default_timeout(5_000)
                            cdp = page.context.new_cdp_session(page)
                            attached_page = page
                            self._cached_info = None
                        frame = self._capture_page(page, cdp)
                        now_mono = time.monotonic()
                        with self._cond:
                            if new_player:
                                self._stream_id = str(time.time_ns())
                            self._frame = frame
                            self._updated = time.time()
                            self._seq += 1
                            self._frame_times.append(now_mono)
                            self._error = None
                            self._cond.notify_all()
                        elapsed = now_mono - started
                        wait_time = max(0.005, self.interval - elapsed)
                        self._stop.wait(wait_time)
            except Exception as exc:
                with self._cond:
                    self._frame = None
                    self._frame_times.clear()
                    self._error = f"{type(exc).__name__}: {exc}"
                    self._cond.notify_all()
                self._stop.wait(1.5)


class ControlStore:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.path = directory / "inbox.jsonl"
        self._lock = threading.Lock()

    def append(self, kind: str, text: str, **extra: Any) -> dict[str, Any]:
        self.directory.mkdir(parents=True, exist_ok=True)
        record = {
            "id": f"cmd-{time.time_ns()}",
            "kind": kind,
            "text": text,
            "created_at": time.time(),
            **extra,
        }
        with self._lock:
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
                stream.flush()
        return record

    def list(self) -> list[dict[str, Any]]:
        return list(_iter_jsonl(self.path))


class RunState:
    """Incrementally cached reader for VISTA run artifacts, documents, and evolution metrics."""

    def __init__(self, run_dir: Path, control_dir: Path) -> None:
        self.input_dir = run_dir.resolve()
        self.control_dir = control_dir.resolve()
        self.controls = ControlStore(self.control_dir)
        self._order_lock = threading.Lock()
        self.wentian = Wentian(self.run_container)
        self._lock = threading.Lock()
        self._segment_cache: dict[str, tuple[int, int, list[dict[str, Any]]]] = {}
        self._events_path: Path | None = None
        self._events_offset = 0
        self._events_inode: int | None = None
        self._decisions = 0
        self._effort: str | None = None
        self._effort_reason: str | None = None
        self._no_change_streak = 0
        self._screen_size: tuple[int, int] | None = None
        self._action_seq = 0
        self._inflight_actions: dict[str, dict[str, Any]] = {}
        self._recent_actions: deque[dict[str, Any]] = deque(maxlen=MAX_RECENT_ACTIONS)
        self._current_frame: str | None = None
        self._frames: dict[str, str] = {}
        self._latest_image_dir_mtime: tuple[int, int] | None = None
        self._latest_image_path: Path | None = None

        # Incremental telemetry & evolution state
        self._sim_ts: float = 0.0
        self._last_action_tool: str = "tap"
        self._last_tap_bucket: tuple[int, int] | None = None
        self._last_usage: dict[str, int] = {}
        self._cur_no_change_streak = 0
        self._tool_counts: Counter[str] = Counter()
        self._compact_count = 0
        self._guide_write_count = 0
        self._playbook_update_count = 0
        self._step_metrics: list[dict[str, Any]] = []
        self._timed_steps: list[dict[str, Any]] = []
        self._update_events: deque[dict[str, Any]] = deque(maxlen=MAX_UPDATE_EVENTS)
        self._analytics_cache_key: tuple[Any, ...] | None = None
        self._analytics_cache: dict[str, Any] | None = None

    @property
    def root(self) -> Path:
        candidate = self.input_dir / "run"
        return candidate if candidate.exists() else self.input_dir

    @property
    def run_container(self) -> Path:
        return self.input_dir.parent if self.input_dir.name == "run" else self.input_dir

    def latest_image(self) -> Path | None:
        roots = (
            self.root / "artifacts" / "context" / "visuals",
            self.root / "transport" / "visible" / "screenshots",
        )
        mtimes = []
        for directory in roots:
            try:
                mtimes.append(directory.stat().st_mtime_ns)
            except OSError:
                mtimes.append(-1)
        signature = (mtimes[0], mtimes[1])
        with self._lock:
            if signature == self._latest_image_dir_mtime and self._latest_image_path is not None:
                if self._latest_image_path.is_file():
                    return self._latest_image_path
        candidates: list[Path] = []
        for directory in roots:
            if directory.is_dir():
                candidates.extend(
                    path
                    for path in directory.iterdir()
                    if path.suffix.lower() in ARTIFACT_IMAGE_MIME_TYPES and path.is_file()
                )
        latest = (
            max(candidates, key=lambda path: (path.stat().st_mtime_ns, str(path)))
            if candidates
            else None
        )
        with self._lock:
            self._latest_image_dir_mtime = signature
            self._latest_image_path = latest
        return latest

    def _anchor_start_ts(self, events_path: Path) -> float:
        visuals = self.root / "artifacts" / "context" / "visuals"
        if visuals.is_dir():
            for first_frame in sorted(visuals.glob("turn_000000_frame_0.*")):
                try:
                    return first_frame.stat().st_mtime
                except OSError:
                    pass
        try:
            return events_path.stat().st_ctime or events_path.stat().st_mtime
        except OSError:
            return time.time()

    @staticmethod
    def _parse_segment(segment: Path) -> list[dict[str, Any]]:
        try:
            segment_time = segment.stat().st_mtime
        except OSError:
            return []
        items: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for message in _iter_jsonl(segment):
            method = message.get("method")
            params = message.get("params")
            if not isinstance(method, str) or not isinstance(params, dict):
                continue
            item = params.get("item")
            if method == "item/started" and isinstance(item, dict):
                item_id = item.get("id")
                if not isinstance(item_id, str):
                    continue
                key = f"{segment.name}:{item_id}"
                kind = item.get("type")
                if kind not in {"reasoning", "agentMessage", "dynamicToolCall"}:
                    continue
                if key not in items:
                    items[key] = {
                        "id": key,
                        "kind": kind,
                        "logged_at": message.get("logged_at"),
                        "text": "",
                        "tool": item.get("tool"),
                        "arguments": item.get("arguments"),
                        "status": item.get("status"),
                        "success": item.get("success"),
                    }
                    order.append(key)
                elif kind == "dynamicToolCall":
                    items[key].update(
                        {
                            "tool": item.get("tool"),
                            "arguments": item.get("arguments"),
                            "status": item.get("status"),
                        }
                    )
                continue
            if method in {
                "item/reasoning/summaryTextDelta",
                "item/agentMessage/delta",
            }:
                item_id = params.get("itemId")
                if not isinstance(item_id, str):
                    continue
                key = f"{segment.name}:{item_id}"
                if key not in items:
                    items[key] = {
                        "id": key,
                        "kind": (
                            "reasoning"
                            if method == "item/reasoning/summaryTextDelta"
                            else "agentMessage"
                        ),
                        "text": "",
                        "tool": None,
                        "arguments": None,
                        "status": None,
                        "success": None,
                    }
                    order.append(key)
                delta = params.get("delta")
                if isinstance(delta, str):
                    items[key]["text"] += delta
                continue
            if method == "item/completed" and isinstance(item, dict):
                item_id = item.get("id")
                if not isinstance(item_id, str):
                    continue
                key = f"{segment.name}:{item_id}"
                if key not in items:
                    continue
                kind = item.get("type")
                if kind == "agentMessage" and isinstance(item.get("text"), str):
                    items[key]["text"] = item["text"]
                elif kind == "reasoning":
                    summary = item.get("summary")
                    if not items[key]["text"] and isinstance(summary, list):
                        items[key]["text"] = "".join(
                            part.get("text", "")
                            for part in summary
                            if isinstance(part, dict)
                        )
                elif kind == "dynamicToolCall":
                    items[key].update(
                        {
                            "tool": item.get("tool"),
                            "arguments": item.get("arguments"),
                            "status": item.get("status"),
                            "success": item.get("success"),
                        }
                    )
        return [
            {**items[key], "segment_time": segment_time}
            for key in order
            if items[key].get("text") or items[key].get("tool")
        ]

    def timeline(self) -> list[dict[str, Any]]:
        io_dir = self.root / "transport" / "io"
        if not io_dir.is_dir():
            return []
        segments = sorted(io_dir.glob("segment_*.stdout.jsonl"))
        combined: list[dict[str, Any]] = []
        with self._lock:
            seen_names = set()
            for segment in segments:
                name = segment.name
                seen_names.add(name)
                try:
                    stat = segment.stat()
                except OSError:
                    continue
                cached = self._segment_cache.get(name)
                if (
                    cached is not None
                    and cached[0] == stat.st_size
                    and cached[1] == stat.st_mtime_ns
                ):
                    parsed = cached[2]
                else:
                    parsed = self._parse_segment(segment)
                    self._segment_cache[name] = (stat.st_size, stat.st_mtime_ns, parsed)
                combined.extend(parsed)
            stale = set(self._segment_cache) - seen_names
            for name in stale:
                self._segment_cache.pop(name, None)
        if len(combined) > MAX_TIMELINE_ITEMS:
            return combined[-MAX_TIMELINE_ITEMS:]
        return combined

    def _reset_event_state(self, path: Path) -> None:
        self._events_path = path
        self._events_offset = 0
        self._decisions = 0
        self._effort = None
        self._effort_reason = None
        self._no_change_streak = 0
        self._screen_size = None
        self._action_seq = 0
        self._inflight_actions.clear()
        self._recent_actions.clear()
        self._current_frame = None
        self._frames.clear()
        self._sim_ts = self._anchor_start_ts(path)
        self._last_action_tool = "tap"
        self._last_tap_bucket = None
        self._last_usage = {}
        self._cur_no_change_streak = 0
        self._tool_counts.clear()
        self._compact_count = 0
        self._guide_write_count = 0
        self._playbook_update_count = 0
        self._step_metrics.clear()
        self._timed_steps.clear()
        self._update_events.clear()
        self._analytics_cache_key = None
        self._analytics_cache = None

    def _sync_events(self) -> None:
        path = self.root / "artifacts" / "events.jsonl"
        try:
            stat = path.stat()
        except OSError:
            return
        with self._lock:
            if (
                self._events_path != path
                or self._events_inode != stat.st_ino
                or stat.st_size < self._events_offset
            ):
                self._reset_event_state(path)
                self._events_inode = stat.st_ino
            if stat.st_size == self._events_offset:
                return
            try:
                with path.open("rb") as stream:
                    stream.seek(self._events_offset)
                    chunk = stream.read()
            except OSError:
                return
            if not chunk:
                return
            last_newline = chunk.rfind(b"\n")
            if last_newline < 0:
                return
            complete = chunk[: last_newline + 1]
            self._events_offset += len(complete)
            for raw_line in complete.splitlines():
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    self._apply_event(event)
            self._analytics_cache_key = None

    def _update_screen_size(self, observations: Any) -> None:
        if not isinstance(observations, list):
            return
        for obs in observations:
            if not isinstance(obs, dict) or obs.get("kind") not in (None, "current"):
                continue
            views = obs.get("views")
            if not isinstance(views, list):
                continue
            for view in views:
                if not isinstance(view, dict):
                    continue
                w, h = view.get("width"), view.get("height")
                if isinstance(w, int) and isinstance(h, int) and w > 0 and h > 0:
                    self._screen_size = (w, h)

    def _decision_frame(self, observations) -> str | None:
        for obs in reversed(observations or []):
            if not isinstance(obs, dict) or obs.get("kind") != "current":
                continue
            if not str(obs.get("moment", "")).startswith("decision-"):
                continue
            for view in obs.get("views") or []:
                if not isinstance(view, dict):
                    continue
                digest = view.get("sha256")
                mime = view.get("mime_type")
                if (isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest)
                        and mime in ARTIFACT_IMAGE_MIME_TYPES.values()):
                    self._frames[digest] = mime
                    return digest
        return None

    def replay_frame(self, digest: str) -> tuple[bytes, str] | None:
        # Only serve full decision screens indexed from this run, never arbitrary files.
        with self._lock:
            mime = self._frames.get(digest)
        if not mime:
            return None
        path = self.root / "artifacts" / "evidence" / digest
        try:
            if not path.is_symlink() and path.is_file():
                return path.read_bytes(), mime
        except OSError:
            pass
        return None

    def _apply_event(self, event: dict[str, Any]) -> None:
        kind = event.get("event")
        raw_ts = event.get("ts")
        if isinstance(raw_ts, (int, float)) and math.isfinite(raw_ts) and raw_ts > 0:
            self._sim_ts = max(self._sim_ts, float(raw_ts))

        if kind == "evidence_event":
            self._update_screen_size(event.get("observation"))
            frame = self._decision_frame(event.get("observation"))
            if frame or event.get("environment") is True:
                self._current_frame = frame
            if event.get("environment") is True:
                self._decisions += 1
        elif kind == "model_input":
            self._update_screen_size(event.get("observation"))
        elif kind == "fresh_context":
            if self._decisions > 0:
                self._compact_count += 1
                self._update_events.append(
                    {
                        "ts": round(self._sim_ts, 1),
                        "decision": self._decisions,
                        "kind": "compact",
                        "label": "上下文压缩交接",
                        "detail": f"第 {self._compact_count} 次压缩恢复（step #{self._decisions}）",
                    }
                )
        elif kind == "backend_result":
            usage = event.get("reported_usage")
            if isinstance(usage, dict):
                self._last_usage = {
                    "input_tokens": int(usage.get("input_tokens") or 0),
                    "cached_tokens": int(usage.get("cached_input_tokens") or 0),
                    "output_tokens": int(usage.get("output_tokens") or 0),
                }
        elif kind == "reasoning_effort_changed":
            value = event.get("effort")
            if isinstance(value, str):
                self._effort = value
            reason = event.get("reason")
            if isinstance(reason, str):
                self._effort_reason = reason
                if reason == "no_change_streak":
                    streak = event.get("streak")
                    self._no_change_streak = int(streak) if isinstance(streak, int) else 2
                else:
                    self._no_change_streak = 0
        elif kind == "tool_started":
            tool = event.get("tool")
            args = event.get("arguments")
            if isinstance(tool, str) and tool:
                self._tool_counts[tool] += 1
            call_id = event.get("call_id")
            if tool in ACTION_TOOLS:
                self._last_action_tool = str(tool)
                self._last_tap_bucket = _tap_bucket(tool, args)
                if isinstance(call_id, str):
                    self._action_seq += 1
                    width, height = self._screen_size or (640, 360)
                    record = {
                        "seq": self._action_seq,
                        "before": self._current_frame,
                        "call_id": call_id,
                        "tool": tool,
                        "arguments": args or {},
                        "width": width,
                        "height": height,
                        "status": "running",
                        "success": None,
                        "text": "",
                        "timestamp": raw_ts if isinstance(raw_ts, (int, float)) else None,
                    }
                    self._inflight_actions[call_id] = record
                    self._recent_actions.append(record)
            elif tool == "write_guide":
                self._guide_write_count += 1
                chars = len(str((args or {}).get("content") or "")) if isinstance(args, dict) else 0
                self._update_events.append(
                    {
                        "ts": round(self._sim_ts, 1),
                        "decision": self._decisions,
                        "kind": "guide_write",
                        "label": "AI 更新 GUIDE.md",
                        "detail": f"写入 {chars} 字符实机经验（step #{self._decisions}）",
                    }
                )
            elif tool == "save_compact_checkpoint" and isinstance(args, dict) and args.get("guide"):
                self._guide_write_count += 1
                chars = len(str(args.get("guide") or ""))
                self._update_events.append(
                    {
                        "ts": round(self._sim_ts, 1),
                        "decision": self._decisions,
                        "kind": "guide_write",
                        "label": "检查点更新 GUIDE.md",
                        "detail": f"压缩前更新指南 {chars} 字符（step #{self._decisions}）",
                    }
                )
            elif tool == "update_audit_todo" and isinstance(args, dict):
                todo_id = str(args.get("todo_id") or "")
                st = str(args.get("status") or "")
                ev = str(args.get("evidence") or "")[:90]
                self._update_events.append(
                    {
                        "ts": round(self._sim_ts, 1),
                        "decision": self._decisions,
                        "kind": "todo_receipt",
                        "label": f"待办回执 {todo_id} → {st}",
                        "detail": ev or f"step #{self._decisions}",
                    }
                )
        elif kind == "tool_result":
            self._update_screen_size(event.get("observation"))
            call_id = event.get("call_id")
            if isinstance(call_id, str) and call_id in self._inflight_actions:
                record = self._inflight_actions.pop(call_id)
                record["after"] = self._decision_frame(event.get("observation"))
                record["status"] = "completed"
                record["success"] = event.get("success") is True
                record["text"] = str(event.get("text") or "")
                record["finished_at"] = time.time()
        elif kind == "playbook_updated":
            self._playbook_update_count += 1
            op = str(event.get("operation") or "update")
            chars = int(event.get("chars") or 0)
            self._update_events.append(
                {
                    "ts": round(self._sim_ts, 1),
                    "decision": self._decisions,
                    "kind": "playbook",
                    "label": f"参考攻略更新 ({op})",
                    "detail": f"当前 {chars} 字符",
                }
            )
        elif kind == "cloudphone_step":
            latency = float(event.get("latency_s") or 0.0)
            if not (isinstance(raw_ts, (int, float)) and raw_ts > 0):
                self._sim_ts += max(0.4, min(latency, 180.0))
            changed = event.get("changed")
            is_changed = changed is True
            if changed is False:
                self._cur_no_change_streak += 1
            else:
                self._cur_no_change_streak = 0
            decision = int(event.get("decision") or self._decisions or (len(self._step_metrics) + 1))
            self._step_metrics.append(
                {
                    "decision": decision,
                    "ts": round(self._sim_ts, 2),
                    "tool": self._last_action_tool,
                    "bucket": self._last_tap_bucket,
                    "changed": is_changed,
                    "observed": isinstance(changed, bool),
                    "latency_s": round(max(0.0, latency), 3),
                    "input_tokens": self._last_usage.get("input_tokens", 0),
                    "cached_tokens": self._last_usage.get("cached_tokens", 0),
                    "streak": self._cur_no_change_streak,
                }
            )

            # Historical runs may have been copied. Use recorded wall time only,
            # never file creation time or a latency-derived estimate on the x-axis.
            if isinstance(raw_ts, (float, int)) and 0 < raw_ts < 253402214400:
                step = self._step_metrics[-1]
                step["ts"] = raw_ts
                insort_right(self._timed_steps, step, key=lambda s: s["ts"])
            self._last_action_tool = ""
            self._last_tap_bucket = None

    def trend(self, span: int, end: int = 0) -> dict[str, Any]:
        """Return one window of equal time intervals. Missing samples stay empty."""
        self._sync_events()
        interval = span // TREND_BINS
        with self._lock:
            timed = self._timed_steps
            if not timed:
                return {"points": []}
            latest = (int(timed[-1]["ts"]) // interval + 1) * interval
            end = min(end or latest, latest)
            start = end - span
            lo = bisect_left(timed, start, key=lambda s: s["ts"])
            hi = bisect_left(timed, end, key=lambda s: s["ts"])
            steps = timed[lo:hi]
            first = timed[0]["ts"]

        points = []
        offset = 0
        for i in range(TREND_BINS):
            stop = start + (i + 1) * interval
            limit = bisect_left(steps, stop, lo=offset, key=lambda s: s["ts"])
            chunk = steps[offset:limit]
            offset = limit
            if not chunk:
                points.append(None)
                continue
            stats = self._window_stats(chunk)
            points.append({
                "steps": len(chunk),
                "change_rate": stats["change_rate"] if stats["observed"] else None,
                "dup_tap_rate": stats["dup_tap_rate"] if stats["taps"] else None,
                "avg_latency_s": stats["avg_latency_s"],
                "wait_rate": stats["wait_rate"],
                "taps": stats["taps"],
                "observed": stats["observed"],
            })
        return {"start": start, "end": end, "first": first, "latest": latest,
                "interval": interval, "points": points}

    def submit_order(self, action: str, text: str, payload: dict[str, Any]) -> dict[str, Any]:
        # One shared ledger gives both kinds the same completion and cancellation
        # semantics. Inbox notifications wake the player using the same ID.
        ledger = UserDirectiveLedger(self.control_dir)
        with self._order_lock:
            if action in ("focus_set", "nudge"):
                if self._legacy_focus():
                    self.controls.append("focus_clear", "新指令替代旧阶段目标")
                focus = action == "focus_set"
                did = ("focus-" if focus else "cmd-") + str(time.time_ns())
                directive = ledger.add(("阶段目标：" if focus else "") + text, directive_id=did)
                record = self.controls.append(
                    "instruction", "/instruct " + directive["text"], id=did,
                    created_at=directive["created_at"], ledger_managed=True,
                )
                return {"ok": True, "message": "已收到，只有此条指令生效。", "record": record,
                        "directive": directive}

            target = str(payload.get("directive_id") or "").strip()
            if action == "focus_clear" and self._legacy_focus():
                self.controls.append("focus_clear", "清除旧阶段目标")
            reason = str(payload.get("reason") or "用户取消").strip()
            cancelled = []
            for item in ledger.active():
                if target and item["id"] != target:
                    continue
                if action == "focus_clear" and not item["id"].startswith("focus-"):
                    continue
                cancelled.extend(ledger.cancel(item["id"], reason=reason))
            record = None
            for item in cancelled:
                record = self.controls.append("directive_cancel", reason, directive_id=item["id"])
            return {"ok": True, "message": "已取消" if cancelled else "当前没有匹配的指令",
                    "record": record, "cancelled": cancelled}

    def _legacy_focus(self) -> str:
        return pending_focus(self.controls.list(), UserDirectiveLedger(self.control_dir).read())

    def charter(self) -> dict[str, str]:
        result = _read_dict(self.root / "result.json") or {}
        manifest = _read_dict(self.root / "manifest.json") or {}
        base_goal = str(result.get("goal") or manifest.get("goal") or "").strip()
        focus_goal = self._legacy_focus()
        active_directives = [] if focus_goal else UserDirectiveLedger(self.control_dir).active()
        effective = compose_effective_goal(base_goal, focus_goal, active_directives)
        if active_directives and active_directives[-1]["id"].startswith("focus-"):
            focus_goal = active_directives[-1]["text"].removeprefix("阶段目标：")
        return {
            "base_goal": base_goal,
            "focus_goal": focus_goal,
            "effective_goal": effective,
        }

    def goal(self) -> str | None:
        effective = self.charter()["effective_goal"]
        return effective or None

    @staticmethod
    def _window_stats(steps: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(steps)
        if not n:
            return {
                "steps": 0,
                "change_rate": 0.0,
                "dup_tap_rate": 0.0,
                "wait_rate": 0.0,
                "avg_latency_s": 0.0,
                "max_streak": 0,
                "cache_hit_rate": 0.0,
                "avg_input_tokens": 0,
                "steps_per_hr": 0.0,
            }
        observed = sum(s.get("observed", True) for s in steps)
        changed_cnt = sum(1 for s in steps if s["changed"])
        wait_cnt = sum(1 for s in steps if s["tool"] == "wait")
        buckets = [s["bucket"] for s in steps if s["bucket"] is not None]
        dup_rate = (len(buckets) - len(set(buckets))) / len(buckets) if buckets else 0.0
        total_lat = sum(s["latency_s"] for s in steps)
        total_in = sum(s["input_tokens"] for s in steps)
        total_cached = sum(s["cached_tokens"] for s in steps)
        span_s = max(total_lat, steps[-1]["ts"] - steps[0]["ts"])
        steps_per_hr = (n * 3600.0 / span_s) if span_s >= 5.0 else 0.0
        return {
            "steps": n,
            "observed": observed,
            "taps": len(buckets),
            "change_rate": round(changed_cnt * 100.0 / observed, 1) if observed else 0.0,
            "dup_tap_rate": round(dup_rate * 100.0, 1),
            "wait_rate": round(wait_cnt * 100.0 / n, 1),
            "avg_latency_s": round(total_lat / n, 2),
            "max_streak": max((s["streak"] for s in steps), default=0),
            "cache_hit_rate": round(total_cached * 100.0 / total_in, 1) if total_in > 0 else 0.0,
            "avg_input_tokens": int(round(total_in / n)) if total_in > 0 else 0,
            "steps_per_hr": round(steps_per_hr, 1),
        }

    def _load_audits_and_todos(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        auditor_dir = self.root / "artifacts" / "auditor"
        todos_raw = _read_json(auditor_dir / "todos.json")
        todos: list[dict[str, Any]] = []
        if isinstance(todos_raw, dict) and isinstance(todos_raw.get("items"), list):
            todos = [item for item in todos_raw["items"] if isinstance(item, dict)]
        elif isinstance(todos_raw, list):
            todos = [item for item in todos_raw if isinstance(item, dict)]

        by_audit: dict[str, Counter[str]] = {}
        for item in todos:
            aid = str(item.get("audit_id") or "")
            st = str(item.get("status") or "open")
            if aid:
                by_audit.setdefault(aid, Counter())[st] += 1

        audits: list[dict[str, Any]] = []
        if auditor_dir.is_dir():
            files = sorted(auditor_dir.glob("audit_*.json"))
            for path in files[-24:]:
                data = _read_dict(path)
                if not data:
                    continue
                try:
                    mtime = path.stat().st_mtime
                except OSError:
                    mtime = 0.0
                usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                directives = data.get("directives") if isinstance(data.get("directives"), list) else []
                claims = (
                    data.get("stale_or_wrong_guide_claims")
                    if isinstance(data.get("stale_or_wrong_guide_claims"), list)
                    else []
                )
                audits.append(
                    {
                        "file": path.name,
                        "ts": round(mtime, 1),
                        "time_label": datetime.fromtimestamp(mtime, BEIJING).strftime("%H:%M:%S") if mtime else "",
                        "model": data.get("model") or "",
                        "harness": data.get("harness") or usage.get("harness") or "api",
                        "latency_s": usage.get("latency_s"),
                        "diagnosis": str(data.get("diagnosis") or ""),
                        "claims_count": len(claims),
                        "claims": [str(c) for c in claims[:4]],
                        "directives": [str(d) for d in directives],
                    }
                )
        return audits, todos

    def _build_analytics(self) -> dict[str, Any]:
        auditor_dir = self.root / "artifacts" / "auditor"
        try:
            auditor_mtime = auditor_dir.stat().st_mtime_ns
        except OSError:
            auditor_mtime = -1
        todos_path = auditor_dir / "todos.json"
        try:
            todos_mtime = todos_path.stat().st_mtime_ns
        except OSError:
            todos_mtime = -1

        with self._lock:
            cache_key = (len(self._step_metrics), len(self._update_events), auditor_mtime, todos_mtime)
            if self._analytics_cache_key == cache_key and self._analytics_cache is not None:
                return self._analytics_cache
            steps = list(self._step_metrics)
            updates = list(self._update_events)
            tool_counts = dict(self._tool_counts)
            compact_count = self._compact_count
            guide_writes = self._guide_write_count
            playbook_updates = self._playbook_update_count
            cur_streak = self._no_change_streak
            unchanged_steps = self._cur_no_change_streak

        audits, todos = self._load_audits_and_todos()
        todo_status_counts = Counter(str(t.get("status") or "open") for t in todos)

        overall = self._window_stats(steps)
        recent_n = min(40, len(steps))
        recent_steps = steps[-recent_n:] if recent_n else []
        prior_steps = steps[max(0, len(steps) - recent_n - 80) : len(steps) - recent_n] if len(steps) > recent_n else []
        recent = self._window_stats(recent_steps)
        baseline = self._window_stats(prior_steps) if len(prior_steps) >= 8 else None

        deltas: dict[str, float | None] = {
            "change_rate": round(recent["change_rate"] - baseline["change_rate"], 1) if baseline else None,
            "dup_tap_rate": round(recent["dup_tap_rate"] - baseline["dup_tap_rate"], 1) if baseline else None,
            "wait_rate": round(recent["wait_rate"] - baseline["wait_rate"], 1) if baseline else None,
            "avg_latency_s": round(recent["avg_latency_s"] - baseline["avg_latency_s"], 2) if baseline else None,
        }

        # Build 1..18 chronological buckets for SVG trend charts
        series: list[dict[str, Any]] = []
        if steps:
            target_buckets = min(16, max(1, int(math.ceil(len(steps) / 6))))
            chunk_size = max(1, int(math.ceil(len(steps) / target_buckets)))
            for idx in range(0, len(steps), chunk_size):
                chunk = steps[idx : idx + chunk_size]
                w = self._window_stats(chunk)
                t0, t1 = chunk[0]["ts"], chunk[-1]["ts"]
                c_audits = sum(1 for a in audits if t0 - 15 <= a["ts"] <= t1 + 15)
                c_updates = sum(1 for u in updates if u["kind"] in {"guide_write", "playbook"} and t0 <= u["ts"] <= t1)
                c_compacts = sum(1 for u in updates if u["kind"] == "compact" and t0 <= u["ts"] <= t1)
                series.append(
                    {
                        "label": datetime.fromtimestamp(t1, BEIJING).strftime("%H:%M") if t1 > 1_000_000 else f"#{chunk[-1]['decision']}",
                        "range": f"#{chunk[0]['decision']}–#{chunk[-1]['decision']}",
                        "steps": w["steps"],
                        "change_rate": w["change_rate"],
                        "dup_tap_rate": w["dup_tap_rate"],
                        "wait_rate": w["wait_rate"],
                        "avg_latency_s": w["avg_latency_s"],
                        "max_streak": w["max_streak"],
                        "audits": c_audits,
                        "updates": c_updates,
                        "compacts": c_compacts,
                    }
                )

        # Deterministic evolution verdict (优化 / 平稳 / 波动 / 劣化)
        reasons: list[str] = []
        if len(steps) < 10:
            level = "warming"
            headline = "启动采集中（样本积累后自动对比演进趋势）"
            reasons.append(f"已完成 {len(steps)} 步操作，持续记录画面推进与知识更新")
        else:
            bad_signals = 0
            good_signals = 0
            if cur_streak >= 4 or recent["change_rate"] < 35.0:
                bad_signals += 2
                reasons.append(f"近期有效画面变化率偏低 ({recent['change_rate']}%)")
            elif recent["change_rate"] >= 62.0:
                good_signals += 1
                reasons.append(f"近期有效画面推进率良好 ({recent['change_rate']}%)")

            if recent["dup_tap_rate"] >= 72.0:
                bad_signals += 1
                reasons.append(f"重复点击偏高 ({recent['dup_tap_rate']}%)，存在局部面板循环")
            elif deltas["dup_tap_rate"] is not None and deltas["dup_tap_rate"] <= -6.0:
                good_signals += 1
                reasons.append(f"重复点击较前序下降 {abs(deltas['dup_tap_rate'])}%")

            if deltas["change_rate"] is not None:
                if deltas["change_rate"] >= 5.0:
                    good_signals += 1
                    reasons.append(f"推进效率较前序提升 +{deltas['change_rate']}%")
                elif deltas["change_rate"] <= -12.0:
                    bad_signals += 1
                    reasons.append(f"推进效率较前序下滑 {deltas['change_rate']}%")

            if recent["wait_rate"] >= 60.0:
                bad_signals += 1
                reasons.append(f"空等比例偏高 ({recent['wait_rate']}%)")

            verified_cnt = todo_status_counts.get("verified", 0)
            if verified_cnt > 0:
                good_signals += 1
                reasons.append(f"System-2 待办累计已验收 {verified_cnt} 项")

            if bad_signals >= 2:
                level = "degrading"
                headline = "检测到局部卡滞或劣化趋势，建议关注循环/弹窗"
            elif bad_signals == 1 and good_signals == 0:
                level = "watch"
                headline = "局部存在重复点击或等待波动，持续观察"
            elif good_signals >= 2 and bad_signals == 0:
                level = "optimizing"
                headline = "系统良性演进中（画面有效推进稳定，经验持续沉淀）"
            else:
                level = "steady"
                headline = "系统平稳运行中"

        # Merge audit milestones + update events into unified reverse-chronological evolution feed
        evolution_feed: list[dict[str, Any]] = []
        for a in audits:
            evolution_feed.append(
                {
                    "ts": a["ts"],
                    "time_label": a["time_label"],
                    "kind": "system2_audit",
                    "label": f"System-2 战略巡检 ({a['harness']} · {a['model']})",
                    "detail": a["diagnosis"],
                    "claims": a["claims"],
                    "directives": a["directives"],
                    "latency_s": a["latency_s"],
                }
            )
        for u in updates:
            ts_val = float(u.get("ts") or 0)
            evolution_feed.append(
                {
                    "ts": ts_val,
                    "time_label": datetime.fromtimestamp(ts_val, BEIJING).strftime("%H:%M:%S") if ts_val > 1_000_000 else f"#{u.get('decision', 0)}",
                    "kind": u["kind"],
                    "label": u["label"],
                    "detail": u["detail"],
                }
            )
        evolution_feed.sort(key=lambda item: item.get("ts") or 0, reverse=True)

        analytics = {
            "verdict": {
                "level": level,
                "headline": headline,
                "reasons": reasons[:4],
            },
            "unchanged_steps": unchanged_steps,
            "overall": overall,
            "recent": recent,
            "baseline": baseline,
            "deltas": deltas,
            "counts": {
                "audits": len(audits),
                "todos_total": len(todos),
                "todos_verified": todo_status_counts.get("verified", 0),
                "todos_active": sum(todo_status_counts.get(k, 0) for k in ("open", "in_progress", "deferred")),
                "todos_blocked": todo_status_counts.get("blocked", 0),
                "guide_writes": guide_writes,
                "playbook_updates": playbook_updates,
                "compacts": compact_count,
                "inspects": tool_counts.get("inspect", 0),
                "long_press": tool_counts.get("long_press", 0) + tool_counts.get("long_press_drag", 0),
            },
            "series": series,
            "evolution_feed": evolution_feed[:50],
            "audits": list(reversed(audits[-10:])),
        }
        with self._lock:
            self._analytics_cache_key = cache_key
            self._analytics_cache = analytics
        return analytics

    def documents_snapshot(self) -> dict[str, Any]:
        root = self.root
        guide_text, guide_mtime = _read_text_with_mtime(
            (
                root / "transport" / "visible" / "GUIDE.md",
                root / "artifacts" / "context" / "GUIDE.md",
            )
        )
        working_text, working_mtime = _read_text_with_mtime(
            (
                root / "transport" / "visible" / "WORKING.md",
                root / "artifacts" / "context" / "WORKING.md",
            )
        )
        pb = Playbook.for_run(self.run_container)
        playbook_text = pb.read()
        playbook_mtime: float | None = None
        for candidate in pb.paths:
            try:
                if candidate.is_file():
                    playbook_mtime = candidate.stat().st_mtime
                    break
            except OSError:
                continue

        _, todos = self._load_audits_and_todos()
        return {
            "guide": {
                "content": guide_text,
                "chars": len(guide_text),
                "updated_at": guide_mtime,
            },
            "working": {
                "content": working_text,
                "chars": len(working_text),
                "updated_at": working_mtime,
            },
            "playbook": {
                "content": playbook_text,
                "chars": len(playbook_text),
                "max_chars": MAX_PLAYBOOK_CHARS,
                "updated_at": playbook_mtime,
            },
            "todos": list(reversed(todos)),
            "charter": self.charter(),
        }

    def snapshot(self, *, live_info: dict[str, Any] | None = None) -> dict[str, Any]:
        root = self.root
        self._sync_events()
        result = _read_dict(root / "result.json") or {}
        manifest = _read_dict(root / "manifest.json") or {}
        latest = self.latest_image()
        if result:
            if result.get("completed"):
                status = "completed"
            elif result.get("finished"):
                status = "finished"
            elif result.get("error"):
                status = "failed"
            else:
                status = "running"
        elif (root / "transport").exists():
            status = "running"
        else:
            status = "waiting"
        commands = self.controls.list()[-80:]
        user_directives = UserDirectiveLedger(self.control_dir).read()
        with self._lock:
            effort = self._effort or manifest.get("effort") or result.get("effort")
            effort_reason = self._effort_reason
            no_change_streak = self._no_change_streak
            decisions = result.get("decisions")
            if decisions is None:
                decisions = self._decisions
            screen_size = self._screen_size
            recent_actions = [dict(item) for item in self._recent_actions]
        timeline = self.timeline()
        if effort == "low":
            timeline = [item for item in timeline if item.get("kind") != "reasoning"]
        docs = self.documents_snapshot()
        analytics = self._build_analytics()
        return {
            "status": status,
            "run_dir": str(root),
            "goal": docs["charter"]["effective_goal"] or None,
            "charter": docs["charter"],
            "model": manifest.get("model") or result.get("model"),
            "effort": effort,
            "effort_reason": effort_reason,
            "no_change_streak": no_change_streak,
            "decisions": decisions,
            "finished": result.get("finished"),
            "completed": result.get("completed"),
            "error": result.get("error"),
            "screen_size": (
                {"width": screen_size[0], "height": screen_size[1]}
                if screen_size is not None
                else None
            ),
            "live": live_info,
            "recent_actions": recent_actions,
            "latest_image": latest.name if latest else None,
            "latest_image_mtime": latest.stat().st_mtime_ns if latest else None,
            "timeline": timeline,
            "commands": commands,
            "user_directives": user_directives,
            "guide": docs["guide"]["content"],
            "working": docs["working"]["content"],
            "playbook": docs["playbook"]["content"],
            "documents": docs,
            "analytics": analytics,
        }


class Handler(BaseHTTPRequestHandler):
    monitor: TakeoverMonitor | None = None
    state: RunState
    live: LiveCapture | None
    capture_mode: str
    auth_user = b"vista"
    auth_password = b""

    def _require_auth(self) -> bool:
        if not self.auth_password:
            return True
        # The tunnel edge appends its protocol even if the visitor supplies a header.
        forwarded = self.headers.get_all("X-Forwarded-Proto", ())
        if any(proto.strip().lower() != "https" for value in forwarded for proto in value.split(",")):
            self._send_json({"ok": False, "message": "Use HTTPS for the public console"}, HTTPStatus.FORBIDDEN)
            return False

        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() == "basic" and token:
            try:
                decoded = base64.b64decode(token.strip(), validate=True)
            except ValueError:
                pass
            else:
                user, separator, password = decoded.partition(b":")
                valid_user = hmac.compare_digest(user, self.auth_user)
                valid_password = hmac.compare_digest(password, self.auth_password)
                if separator and valid_user and valid_password:
                    return True

        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("WWW-Authenticate", 'Basic realm="VISTA Live Console", charset="UTF-8"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.close_connection = True
        self.end_headers()
        return False

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path != "/healthz" and not self._require_auth():
            return
        if re.fullmatch(r"/api/wentian/frame/[0-9a-f]{32}", parsed.path):
            image = self.state.wentian.image(parsed.path.rsplit("/", 1)[-1])
            if image is None:
                self.send_error(HTTPStatus.NOT_FOUND)
            else:
                self._send_bytes(*image)
            return
        if parsed.path == "/api/handoff":
            token = handoff(self.state.control_dir)
            paused = token.startswith("paused")
            stamp, reason = self.monitor.pause_detail if self.monitor else ("", "")
            self._send_json({"paused": paused, "reason": reason if paused and stamp == token else ""})
            return
        if parsed.path == "/api/trend":
            params = parse_qs(parsed.query)
            try:
                span = int(params.get("span", ["3600"])[0])
                end = int(params.get("end", ["0"])[0])
            except ValueError:
                span, end = 0, 0
            if span not in TREND_WINDOWS or not 0 <= end < 253402214400:
                self._send_json({"error": "时间范围无效"}, HTTPStatus.BAD_REQUEST)
                return
            self._send_json(self.state.trend(span, end))
            return
        if parsed.path == "/api/state":
            if self.live is not None:
                self.live.touch_viewer()
            live_info = {
                "mode": self.capture_mode,
                **(self.live.status() if self.live is not None else {}),
            }
            payload = json.dumps(
                self.state.snapshot(live_info=live_info),
                ensure_ascii=False,
            ).encode("utf-8")
            self._send_bytes(payload, "application/json; charset=utf-8")
            return
        if parsed.path == "/live.jpg":
            if self.live is None:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            frame, _updated, _error = self.live.latest()
            if not frame:
                self.send_error(HTTPStatus.SERVICE_UNAVAILABLE)
                return
            self._send_bytes(frame, "image/jpeg")
            return
        if parsed.path == "/stream.mjpg":
            self._stream_mjpeg()
            return
        if parsed.path.startswith("/api/frame/"):
            frame = self.state.replay_frame(parsed.path.removeprefix("/api/frame/"))
            if frame is None:
                self.send_error(HTTPStatus.NOT_FOUND)
            else:
                self._send_bytes(*frame)
            return
        if parsed.path == "/latest.png":
            latest = self.state.latest_image()
            if latest is None:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            try:
                payload = latest.read_bytes()
            except OSError:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self._send_bytes(payload, ARTIFACT_IMAGE_MIME_TYPES[latest.suffix.lower()])
            return
        if parsed.path == "/healthz":
            self._send_bytes(b"ok\n", "text/plain; charset=utf-8")
            return
        if parsed.path != "/":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self._send_bytes(INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")

    def _handle_structured_action(self, action: str, payload: dict[str, Any], raw_len: int) -> bool:
        if action in {"playbook_replace", "playbook_append", "playbook_clear"}:
            op = action.removeprefix("playbook_")
            content = str(payload.get("content") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
            if op in {"replace", "append"} and not content:
                self._send_json({"ok": False, "message": "参考攻略内容不能为空"}, HTTPStatus.BAD_REQUEST)
                return True
            if len(content) > MAX_PLAYBOOK_CHARS:
                self._send_json(
                    {"ok": False, "message": f"超过最大长度限制（最多 {MAX_PLAYBOOK_CHARS} 字符）"},
                    HTTPStatus.BAD_REQUEST,
                )
                return True
            pb = Playbook.for_run(self.state.run_container)
            try:
                updated = pb.update(op, content)  # type: ignore[arg-type]
            except (OSError, ValueError) as exc:
                self._send_json({"ok": False, "message": f"保存失败：{exc}"}, HTTPStatus.BAD_REQUEST)
                return True
            summary_text = (
                "清空参考攻略"
                if op == "clear"
                else f"{'替换' if op == 'replace' else '追加'}参考攻略（当前 {len(updated)} 字符）"
            )
            record = self.state.controls.append(
                "playbook",
                summary_text,
                operation=op,
                content=content if op != "clear" else "",
            )
            self._send_json(
                {
                    "ok": True,
                    "message": f"已立即更新 PLAYBOOK.md（{len(updated)} 字符），并将在下一回合同步给模型。",
                    "record": record,
                    "chars": len(updated),
                }
            )
            return True

        if raw_len > MAX_COMMAND_BYTES:
            self._send_json({"ok": False, "message": "输入内容过长"}, HTTPStatus.BAD_REQUEST)
            return True

        if action in ("nudge", "focus_set", "focus_clear", "directive_cancel"):
            text = str(payload.get("text") or payload.get("focus") or "").strip()
            if action in ("focus_set", "nudge") and not text:
                self._send_json({"ok": False, "message": "请输入指令内容"}, HTTPStatus.BAD_REQUEST)
                return True
            response = self.state.submit_order(action, text, payload)
            self._send_json(response)
            return True

        if action in ("pause", "resume"):
            self._send_json({"ok": False, "message": "接管状态由系统自动管理"}, HTTPStatus.BAD_REQUEST)
            return True
        if action == "stop":
            record = self.state.controls.append("stop", "用户通过控制台请求停止实例")
            self._send_json({"ok": True, "message": "停止请求已排队，当前回合完成后安全退出。", "record": record})
            return True

        return False

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path not in ("/api/command", "/api/wentian"):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if not self._require_auth():
            return
        if parsed.path == "/api/wentian" and self.headers.get("X-Wentian") != "1":
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_PLAYBOOK_REQUEST_BYTES:
            self._send_json({"ok": False, "message": "无效的请求长度"}, HTTPStatus.BAD_REQUEST)
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json({"ok": False, "message": "无法解析请求内容"}, HTTPStatus.BAD_REQUEST)
            return
        if not isinstance(payload, dict):
            self._send_json({"ok": False, "message": "请求格式无效"}, HTTPStatus.BAD_REQUEST)
            return

        if parsed.path == "/api/wentian":
            status, response = self.state.wentian.request(payload)
            if status == 200 and payload.get("stream") is True and response.get("pending"):
                self._stream_analysis(payload["session"], response)
                return
            self._send_json(response, HTTPStatus(status))
            return
        action = str(payload.get("action") or "").strip().lower()
        if action and self._handle_structured_action(action, payload, length):
            return

        # Backward-compatible text payload handling
        text = str(payload.get("text", "")).strip()
        if not text:
            self._send_json({"ok": False, "message": "内容不能为空"}, HTTPStatus.BAD_REQUEST)
            return
        try:
            playbook_command = parse_playbook_command(text)
        except ValueError:
            self._send_json(
                {"ok": False, "message": f"{PLAYBOOK_USAGE}（最多 {MAX_PLAYBOOK_CHARS} 字符）"},
                HTTPStatus.BAD_REQUEST,
            )
            return
        if playbook_command is not None:
            record = self.state.controls.append("playbook", text)
            self._send_json({"ok": True, "message": "参考攻略更新已排队，将在下一回合处理。", "record": record})
            return
        if length > MAX_COMMAND_BYTES:
            self._send_json({"ok": False, "message": "输入内容过长"}, HTTPStatus.BAD_REQUEST)
            return
        lower = text.lower()
        if lower == "/goal" or lower.startswith("/goal "):
            parsed_focus = parse_focus_goal_text(text)
            if parsed_focus is None:
                self._send_json({"ok": False, "message": "请在阶段侧重中输入具体内容"}, HTTPStatus.BAD_REQUEST)
                return
            is_clear, focus_val = parsed_focus
            self._handle_structured_action("focus_clear" if is_clear else "focus_set", {"text": focus_val}, length)
            return
        if lower == "/stop":
            record = self.state.controls.append("stop", text)
            self._send_json({"ok": True, "message": "停止请求已排队，当前回合结束后停止。", "record": record})
            return
        if lower.startswith("/instruct "):
            text = text[10:].strip()
        self._handle_structured_action("nudge", {"text": text}, length)

    def _stream_analysis(self, sid, response):
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        previous = None
        sent = 0
        try:
            while True:
                state = (response.get("draft"), response.get("waiting"))
                if not response.get("pending") or state != previous or time.monotonic() - sent > 10:
                    packet = response if previous is None or not response.get("pending") else {
                        "draft": state[0], "waiting": state[1], "pending": True}
                    self.wfile.write((json.dumps(packet) + "\n").encode())
                    self.wfile.flush()
                    previous, sent = state, time.monotonic()
                if not response.get("pending"):
                    break
                time.sleep(.12)
                _, response = self.state.wentian.request({"session": sid})
        except ConnectionError:
            pass  # The session survives a disconnected client.

    def _stream_mjpeg(self) -> None:
        if self.live is None:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        last_seq = -1
        try:
            while not self.live._stop.is_set():
                frame, seq, _updated, _error = self.live.wait_next(last_seq, timeout=1.0)
                if frame and seq != last_seq:
                    last_seq = seq
                    self.wfile.write(b"--frame\r\n")
                    self.wfile.write(b"Content-Type: image/jpeg\r\n")
                    self.wfile.write(f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii"))
                    self.wfile.write(frame)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _send_json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, payload: bytes, content_type: str) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, _format: str, *_args: Any) -> None:
        return


INDEX_HTML = r'''<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>天衍 TIANVISTA · 智能托管控制台</title>
  <link id="brandIcon" rel="icon" type="image/svg+xml">
  <style>
    :root {
      color-scheme: light;
      --bg:#f2f6fb; --panel:#ffffff; --panel2:#f4f7fb; --panel3:#eaf2ff;
      --line:#dce4ee; --line2:#bdcde0; --text:#192d48; --muted:#53667e;
      --accent:#1d61cc; --accent2:#1d61cc; --thought:#205598; --action:#975000;
      --ok:#04765b; --warn:#975000; --err:#c13251; --tap:#c13251; --purple:#7042bd;
    }
    * { box-sizing:border-box; }
    body { margin:0; background:var(--bg); color:var(--text); font:13.5px/1.55 ui-sans-serif,system-ui,-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; }
    header { position:sticky; top:0; z-index:10; display:flex; flex-wrap:wrap; gap:8px; align-items:center; padding:9px 16px; background:rgba(255,255,255,.97); border-bottom:1px solid var(--line); backdrop-filter:blur(8px); }
    header h1 { margin:0 4px 0 0; font-size:16px; font-weight:700; letter-spacing:.02em; display:flex; align-items:center; gap:7px; }
    #brand { display:flex; align-items:center; gap:8px; padding:0; background:none; border:0; color:var(--text); cursor:pointer; }
    #brand:hover { color:var(--accent); }
    #brand svg { width:34px; height:34px; }
    .wordmark { font:800 19px/1.1 system-ui,sans-serif; letter-spacing:.22em; }
    .wordmark small { display:block; font:700 9px/1.25 system-ui,sans-serif; letter-spacing:.13em; color:var(--accent); }
    #modules { width:min(448px,94vw); max-height:86vh; padding:0; border:1px solid var(--line); border-radius:16px; color:var(--text); }
    #modules::backdrop { background:#13294966; }
    #modules form { position:absolute; right:12px; top:12px; }
    .brandHero { text-align:center; padding:24px 12px 16px; background:linear-gradient(145deg,#eaf4ff,#f5faff 60%,#e7faf9); }
    .brandHero img { display:block; width:72px; height:72px; margin:0 auto 12px; }
    .brandHero h2 { font-size:24px; margin:0; }
    .brandHero p { margin:10px 0 0; color:#456080; letter-spacing:.08em; }
    #modules dl { margin:6px 20px 14px; display:grid; grid-template-columns:auto 1fr; }
    #modules :is(dt,dd) { margin:0; padding:10px 0; border-bottom:1px solid #ebf1f8; }
    #modules dt { color:var(--accent); font-weight:700; padding-right:18px; }
    #modules dd { font-size:13px; }
    #modules dd small { color:var(--muted); margin-left:6px; }
    .moduleName { color:var(--accent); font-weight:700; }
    @media(max-width:1160px) { header #model { max-width:18vw; } }
    @media(max-width:600px) { header #model { display:none; } .stripTitle small { font-size:10px; } }
    .pill { padding:3px 10px; border:1px solid var(--line); border-radius:999px; color:var(--muted); font-size:12px; max-width:34vw; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; background:var(--panel); }
    .pill.running { color:var(--accent); border-color:#b3cff5; background:#eaf2ff; }
    .pill.completed { color:var(--ok); border-color:#a9decc; }
    .pill.failed { color:var(--err); border-color:#efb3bd; }
    .pill.live { color:#04765b; border-color:#a9decc; background:#e7f8f1; }
    #handoffStatus { display:inline-flex; align-items:center; gap:5px; }
    #handoffStatus.paused { color:#87430c; border-color:#f5cf93; background:#fff6e6; }
    #handoffStatus svg { flex:none; }
    #handoffLabel { overflow:hidden; text-overflow:ellipsis; }
    .spacer { flex:1; }
    main { display:grid; grid-template-columns:minmax(360px, 48%) minmax(420px, 1fr); gap:12px; padding:12px; height:calc(100vh - 54px); }
    .panel { min-height:0; background:var(--panel); border:1px solid var(--line); border-radius:12px; overflow:hidden; display:flex; flex-direction:column; }
    .panelHead { display:flex; align-items:center; justify-content:space-between; gap:8px; padding:8px 12px; border-bottom:1px solid var(--line); background:#ffffff; }
    .panelHead h2 { margin:0; font-size:12px; font-weight:600; letter-spacing:.06em; color:var(--muted); }
    .headRight { display:flex; gap:6px; align-items:center; font-size:11.5px; color:var(--muted); }

    /* Left screen pane */
    #actionBar { display:flex; align-items:center; gap:10px; padding:8px 12px; background:#ffffff; border-bottom:1px solid var(--line); min-height:38px; }
    .actionBadge { padding:3px 9px; border-radius:6px; font-weight:700; font-size:11.5px; letter-spacing:.04em; background:#f4f7fb; color:var(--action); white-space:nowrap; }
    .actionBadge.running { background:#fff4dd; color:#975000; animation:pulseBadge 1.1s ease-in-out infinite; }
    .actionBadge.tap { background:#fff0f2; color:#c13251; }
    .actionBadge.long_press, .actionBadge.long_press_drag { background:#fff4dd; color:#975000; }
    .actionBadge.swipe { background:#eaf2ff; color:#1d61cc; }
    .actionBadge.text, .actionBadge.key { background:#f2edff; color:#7042bd; }
    .actionBadge.wait { background:#f4f7fb; color:#53667e; }
    .actionDetail { font-family:ui-monospace,SFMono-Regular,Consolas,monospace; font-size:12px; color:var(--text); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; flex:1; }
    .actionMeta { font-size:11px; color:var(--muted); white-space:nowrap; }
    @keyframes pulseBadge { 0%,100% { opacity:1; } 50% { opacity:.55; } }
    #screenWrap { position:relative; flex:1; min-height:0; display:flex; align-items:center; justify-content:center; padding:10px; background:#e6edf5; overflow:hidden; }
    #screenWrap { container-type:size; }
    #stage:not([hidden]) { position:relative; max-width:100%; display:flex; }
    #stream { display:block; max-width:100%; max-height:100cqh; width:auto; height:auto; border-radius:6px; box-shadow:0 3px 12px #1a334326; }
    #overlay { position:absolute; inset:0; width:100%; height:100%; pointer-events:none; filter:drop-shadow(0 1px 2px #11203399); }
    #frameTime { position:absolute; right:5px; bottom:4px; padding:1px 4px; color:#ffffffc9; background:#0d1a2d47; font:10.5px/1.45 system-ui; text-shadow:0 1px 2px #101b30c9; font-variant-numeric:tabular-nums; border-radius:3px; white-space:nowrap; pointer-events:none; }
    .panel { box-shadow:0 2px 8px #2a486508; }
    .stripTitle { padding:9px 12px 0; font-weight:650; display:flex; align-items:center; justify-content:space-between; }
    .stripTitle small { color:var(--muted); font-weight:400; }
    #recentStrip { display:flex; gap:8px; padding:8px 12px 12px; overflow-x:auto; flex-shrink:0; scrollbar-width:thin; }
    #recentStrip .chip { flex:0 0 138px; min-width:0; padding:8px 10px; border-radius:9px; background:var(--panel2); border:1px solid var(--line); white-space:normal; }
    #recentStrip .chip:first-child { border-color:#98bbf8; background:#f1f6ff; }
    .chip>div { display:flex; align-items:center; justify-content:space-between; color:var(--muted); font-size:11px; font-variant-numeric:tabular-nums; }
    .chip small { font-size:11px; }
    button.chip { text-align:left; font:inherit; color:var(--text); cursor:pointer; }
    button.chip:disabled { cursor:default; }
    #recentStrip button.chip:is(:enabled:hover,:focus-visible,[aria-current=true]) {
      border-color:var(--accent); box-shadow:inset 0 0 0 1px var(--accent); background:#ebf3ff;
    }
    #returnLive { background:var(--accent); color:white; border:0; border-radius:6px; padding:5px 9px; cursor:pointer; }
    #liveBadge.replay { background:#fff4dd; color:#894100; }
    .chip.failed small:last-child { color:var(--err); }
    .summary { display:block; font-size:12px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; margin:4px 0; }
    .gesture,.actionBadge { display:inline-flex; align-items:center; gap:5px; font-weight:650; font-size:12px; }
    .gesture { color:var(--accent); }
    .tap .gesture,.tap_sequence .gesture { color:var(--tap); }
    .wait .gesture { color:var(--muted); }
    .long_press .gesture,.long_press_drag .gesture { color:var(--action); }
    .key .gesture,.text .gesture { color:var(--purple); }
    .holdRing { stroke-dasharray:100; animation:hold 1s ease-out; }
    @keyframes hold { from { stroke-dashoffset:100; } }
    @keyframes pressStep { from { opacity:0; } to { opacity:1; } }
    .dynamicToolCall summary { cursor:pointer; color:var(--muted); font-size:12px; }
    .tapPulse { transform-box:fill-box; transform-origin:center; animation:tapRipple 1s ease-out 2; }
    @keyframes tapRipple { from { transform:scale(.75); opacity:.95; } to { transform:scale(2.1); opacity:0; } }
    @media(max-width:980px) { #screenWrap { container-type:normal; } #stream { max-height:62vh; } }
    @media(max-width:600px) { header { position:static; } .panelHead { flex-wrap:wrap; } #resolution { display:none; } #actionMeta { max-width:35%; overflow:hidden; text-overflow:ellipsis; } }

    /* Right workspace */
    #right, #changes { font-variant-numeric:tabular-nums; min-width:0; overflow-wrap:anywhere; }
    #right { container-type:inline-size; }
    #right h2, #changes h2 { font-size:15px; margin:0; }
    #right small, #changes small, .muted { color:var(--muted); font-size:12px; }
    .between,.docToolbar,.logRow,.mainTabs,.choices { display:flex; gap:8px; align-items:center; }
    .between,.docToolbar { justify-content:space-between; flex-wrap:wrap; }
    .mainTabs { padding:0 12px; gap:clamp(4px,1.6cqw,12px); border-bottom:1px solid var(--line); white-space:nowrap; }
    #pane-ask.active { display:flex; flex-direction:column; background:#f8fafd; }
    #askTop,#askForm { background:white; padding:10px 14px; }
    #askTop { border-bottom:1px solid var(--line); }
    #askThread { flex:1; min-height:0; overflow:auto; padding:16px; }
    #askWelcome { margin:7% auto 0; max-width:420px; }
    #askWelcome h3 { font-size:18px; margin:8px 0; }
    #askWelcome p { color:var(--muted); font-size:13px; margin:0 0 16px; }
    #askWelcome button { display:block; text-align:left; width:100%; margin:7px 0; color:#254d83; background:white; cursor:pointer; font:inherit; border:1px solid var(--line); padding:9px 12px; border-radius:9px; }
    #askWelcome button { display:flex; justify-content:space-between; align-items:center; gap:6px; }
    #askWelcome button::after { content:'↗'; color:var(--accent); }
    #askWelcome button:hover,.citation:hover { border-color:var(--accent); }
    .question { width:fit-content; max-width:92%; background:#e3efff; border-radius:12px 12px 2px; padding:8px 12px; margin:0 0 12px auto; white-space:pre-wrap; }
    .answer { background:white; border:1px solid var(--line); border-radius:2px 12px 12px; padding:12px; margin-bottom:18px; line-height:1.7; }
    .answer p { white-space:pre-wrap; margin:6px 0; }
    .citation { display:inline-flex; align-items:center; gap:5px; font:inherit; font-size:12px; cursor:pointer; margin:5px 6px 0 0; background:#f0f6ff; color:var(--accent); border:1px solid #c9dcfa; padding:4px 7px; border-radius:6px; }
    #askForm { border-top:1px solid var(--line); }
    #askInput { display:block; width:100%; padding:9px 10px; resize:vertical; min-height:48px; max-height:130px; border:1px solid var(--line2); border-radius:9px; font:inherit; margin:7px 0; }
    #askInput:focus { outline:2px solid #cbe0ff; }
    #askSpan { color:var(--accent); background:white; font:inherit; border:1px solid var(--line); border-radius:6px; padding:3px; }
    #askError { color:var(--err); font-size:12px; }
    #evidence { width:min(94vw,1000px); border:0; border-radius:14px; padding:12px; color:var(--text); }
    #evidence::backdrop { background:#0d2036b8; }
    #proofImage { width:100%; object-fit:contain; max-height:70vh; background:#13223a; border-radius:6px; display:block; margin:10px 0; }
    #proofImage[hidden] { display:none; }
    @container (max-width:380px) {
      #right .mainTabs { gap:4px; padding:0 4px; justify-content:space-between; }
      #right #newOrder { display:none; }
      #right .tabBtn { padding-inline:3px; }
    }
    .tabBtn,.choices button,.link,.subBtn,td button {
      border:0; cursor:pointer; font:inherit; font-size:13px; color:var(--muted); background:transparent; padding:4px 7px;
    }
    .tabBtn { padding:13px 3px 11px; font-weight:600; border-bottom:3px solid transparent; }
    .tabBtn.active { color:var(--accent); border-color:var(--accent); }
    .tabCount { background:#eaf2ff; color:var(--accent); padding:1px 5px; margin-left:3px; font-size:11px; border-radius:8px; }
    #newOrder { margin-left:auto; }
    .tabPane { flex:1; min-height:0; overflow:auto; display:none; }
    .tabPane.active { display:block; }
    .tabPane>section,.explain,.docView { padding:12px 16px; }
    .tabPane>section+section,.explain { border-top:1px solid var(--line); }
    .intro { background:linear-gradient(110deg,#f3f8ff,white); }
    #right .intro h2 { font-size:17px; flex:1; }
    #goalSummary,#activeFocusText { margin-top:4px; white-space:pre-line; }
    #goalSummary { display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }
    #attention { margin-top:10px; background:#fff6e6; color:#87430c; border:1px solid #f8e1b6; padding:7px 10px; border-radius:8px; font-size:13px; }
    .link { color:var(--accent); font-weight:600; font-size:12px; white-space:nowrap; }
    .choices { flex-wrap:wrap; gap:2px; }
    .choices button { font-size:12px; border-radius:6px; padding:3px 8px; }
    .choices .active, .subBtn.active, .tabBtn:hover,.link:hover,.choices button:hover,.subBtn:hover { background:#eaf2ff; color:var(--accent); }
    #right table { width:100%; border-collapse:collapse; text-align:right; margin:8px 0 12px; font-size:13px; }
    #right td,#right th { padding:5px 8px; border-bottom:1px solid #eff2f8; }
    #right th { background:#f5f8fc; color:var(--muted); font-size:11.5px; font-weight:500; }
    #right :is(th,td):first-child { text-align:left; }
    #right td:nth-child(2) { font-weight:650; }
    #right td:nth-child(3) { color:var(--muted); }
    #pane-trends .trendBlock { padding:7px 14px; }
    #metrics { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:4px; margin:4px 0; }
    #metrics button { background:#f4f7fb; border:0; border-radius:5px; padding:4px 0; color:var(--muted); cursor:pointer; font-size:12px; }
    #metrics button[aria-pressed=true] { color:var(--series); background:color-mix(in srgb,var(--series) 7%,white); }
    #metrics button::before { content:""; display:inline-block; width:7px; height:7px; border-radius:50%; border:1px solid currentColor; margin-right:4px; }
    #metrics button[aria-pressed=true]::before { background:currentColor; }
    #metrics b { margin-left:4px; }
    #period .choices button,.trendBlock .choices button { padding:2px 6px; }
    #comparison summary { color:var(--accent); }
    #comparison[open] { width:100%; }
    @container(max-width:540px) {
      #metrics b { display:block; margin:2px 0 0; }
      #metrics button { font-size:11px; }
      #pane-trends .trendBlock { padding:6px 8px; }
    }
    #plot { position:relative; cursor:crosshair; touch-action:pan-y; margin:4px 0; }
    #curve { display:block; font-size:11px; fill:var(--muted); }
    #cursor,#tip { position:absolute; pointer-events:none; }
    #cursor { top:8px; bottom:23px; border-left:1px dashed var(--accent); }
    #plot { overflow:hidden; }
    #tip { top:4px; background:#142f51ed; padding:5px 8px; border-radius:6px; color:white; font-size:11.5px; line-height:1.45; white-space:nowrap; }
    #right summary { cursor:pointer; font-size:12.5px; }
    .explain, .logDetail { color:var(--muted); font-size:12px; }
    #filters,.modeGroup { margin:9px 0; }
    .logRow { padding:9px 0; border-bottom:1px solid #edf1f7; font-size:12.5px; align-items:baseline; }
    .logRow time { color:var(--muted); font-size:11.5px; white-space:nowrap; }
    .logRow>div { flex:1; min-width:0; }
    .logRow .link { padding:0; }
    .logRow summary { display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }
    .logRow details[open] summary { display:block; }
    .logRow summary:hover { color:var(--accent); }
    .logDetail { white-space:pre-wrap; margin-top:5px; }
    .type { font-size:11px; font-weight:600; padding:2px 6px; border-radius:5px; color:#205598; background:#eaf2ff; white-space:nowrap; }
    .type[data-kind="巡检"] { color:#7042bd; background:#f1ebff; }
    .type[data-kind="系统"],.type[data-kind="已取消"] { color:var(--muted); background:#f0f3f8; }
    .type[data-kind="已完成"] { color:var(--ok); background:#e6f8f0; }
    .type[data-kind="受阻"] { color:var(--warn); background:#fff1da; }
    .type[data-kind="阶段目标"] { color:#7042bd; background:#f1ebff; }
    .type[data-kind="临时指令"] { color:#126577; background:#e6f6fa; }
    .orderTags { display:inline-flex; gap:5px; align-items:center; }
    @container(max-width:490px) {
      .orderTags { flex-direction:column; align-items:stretch; text-align:center; gap:3px; }
    }
    #commands h2:not(:first-child) { margin-top:16px; }
    #commands small { display:block; }
    #pane-docs.active { display:grid; grid-template-columns:128px minmax(0,1fr); align-items:start; }
    .docSubTabs { background:#f7faff; padding:8px; position:sticky; top:0; }
    .subBtn { text-align:left; width:100%; padding:10px; font-weight:600; color:var(--text); border-radius:6px; }
    .subBtn small { display:block; font-weight:400; }
    .docToolbar { font-size:12px; margin-bottom:10px; color:var(--muted); }
    #changes { width:min(500px,92vw); border:1px solid var(--line); border-radius:14px; color:var(--text); padding:20px; max-height:78vh; }
    #changes::backdrop { background:#15264254; }
    #changes article { padding:12px 0; border-bottom:1px solid var(--line); }
    #changes p { margin:4px 0 0; }
    #changes time { float:right; font-size:12px; color:var(--muted); }
    #changes b { color:var(--accent); }
    @container (max-width:490px) {
      .mainTabs { gap:6px; padding:0 6px; }
      .tabBtn { font-size:12px; padding-inline:1px; }
      #right #newOrder { font-size:11px; padding:5px; }
      .tabPane>section,.docView { padding:10px; }
      #right td,#right th,td button { padding:4px 2px; font-size:11.5px; }
      #pane-docs.active { display:block; }
      .docSubTabs { display:flex; padding:3px; }
      .subBtn { text-align:center; padding:6px 0; font-size:12px; }
      .choices button { font-size:11.5px; padding:3px 6px; }
    }
    .mdBody { background:#f4f7fb; border:1px solid var(--line); border-radius:10px; padding:13px 15px; overflow:auto; font-size:13px; line-height:1.65; color:#344863; }
    .mdBody h1, .mdBody h2, .mdBody h3 { color:var(--text); margin:14px 0 6px; line-height:1.35; }
    .mdBody h1 { font-size:16px; border-bottom:1px solid var(--line); padding-bottom:5px; margin-top:2px; }
    .mdBody h2 { font-size:14.5px; color:#1d61cc; }
    .mdBody h3 { font-size:13.5px; color:#975000; }
    .mdBody p { margin:6px 0; }
    .mdBody ul, .mdBody ol { margin:5px 0 8px; padding-left:20px; }
    .mdBody li { margin:3px 0; }
    .mdBody code { background:#f4f7fb; padding:1px 5px; border-radius:4px; font-family:ui-monospace,SFMono-Regular,Consolas,monospace; font-size:12px; color:#975000; }
    .mdBody strong { color:var(--text); }
    .rawPre { background:#f4f7fb; border:1px solid var(--line); border-radius:10px; padding:12px; white-space:pre-wrap; overflow-wrap:anywhere; font-family:ui-monospace,SFMono-Regular,Consolas,monospace; font-size:12px; color:#344863; margin:0; }

    .pbEditor { width:100%; min-height:280px; resize:vertical; background:#ffffff; color:var(--text); border:1px solid var(--line2); border-radius:10px; padding:12px; font:13px/1.6 ui-monospace,SFMono-Regular,Consolas,"Microsoft YaHei",monospace; outline:none; }
    .pbEditor:focus { border-color:var(--accent); box-shadow:0 0 0 2px rgba(56,189,248,.16); }
    .btnRow { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-top:9px; }

    .todoCard { background:var(--panel2); border:1px solid var(--line); border-radius:9px; padding:9px 11px; margin-bottom:7px; }
    .todoHead { display:flex; justify-content:space-between; align-items:center; gap:8px; margin-bottom:4px; font-size:12px; }
    .statusTag { padding:2px 7px; border-radius:999px; font-size:11px; font-weight:700; }
    .statusTag.verified { background:#e7f8f1; color:#04765b; }
    .statusTag.open, .statusTag.in_progress { background:#eaf2ff; color:#1d61cc; }
    .statusTag.deferred { background:#fff4dd; color:#975000; }
    .statusTag.blocked { background:#fff0f2; color:#c13251; }
    .statusTag.superseded { background:#f4f7fb; color:#53667e; }

    .empty { color:var(--muted); padding:22px; text-align:center; font-size:12.5px; }

    .modeGroup { display:flex; gap:5px; flex-wrap:wrap; }
    .modePill { background:var(--panel2); color:var(--muted); border:1px solid var(--line); border-radius:7px; padding:4px 10px; font-size:12px; font-weight:600; cursor:pointer; }
    .modePill.active { color:var(--text); background:#eaf2ff; border-color:var(--accent); }
    #composerInput { width:100%; min-height:42px; max-height:120px; resize:vertical; background:#f4f7fb; color:var(--text); border:1px solid var(--line2); border-radius:8px; padding:8px 10px; font:inherit; outline:none; }
    #composerInput:focus { border-color:var(--accent); box-shadow:0 0 0 2px rgba(56,189,248,.16); }
    .composerFoot { display:flex; justify-content:space-between; align-items:center; gap:8px; margin-top:7px; flex-wrap:wrap; }
    .safeTag { font-size:11px; color:var(--muted); display:flex; align-items:center; gap:5px; }
    button.primary { background:var(--accent2); color:#fff; border:0; border-radius:8px; padding:6px 14px; cursor:pointer; font:inherit; font-size:12px; font-weight:600; }
    button.primary:hover { background:#0369a1; }
    button.secondary { background:var(--panel3); color:var(--text); border:1px solid var(--line2); border-radius:8px; padding:6px 12px; cursor:pointer; font:inherit; font-size:12px; }
    button.ghost { background:var(--panel2); border:1px solid var(--line); color:var(--muted); border-radius:7px; padding:4px 9px; font-size:11.5px; cursor:pointer; }
    button.ghost.active { color:var(--accent); border-color:#b3cff5; }
    button.danger { background:#fff0f2; border:1px solid #efb3bd; color:#c13251; border-radius:7px; padding:4px 10px; font-size:11.5px; cursor:pointer; }
    button.danger.confirming { background:#b91c1c; color:#fff; font-weight:700; }
    button:disabled { opacity:.45; cursor:default; }
    #toast { font-size:11.5px; color:var(--ok); min-height:17px; margin-top:4px; }
    #toast:empty { display:none; }
    #toast { padding:4px 12px; }
    #toast.err { color:var(--err); }

    @media (max-width: 980px) {
      main { grid-template-columns:1fr; height:auto; }
      #screenWrap { flex:auto; min-height:180px; }
      #right { height:72vh; }
    }
  </style>
</head>
<body>
<header>
  <h1><button id="brand" aria-haspopup="dialog" title="查看控制台功能说明">
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <defs>
    <linearGradient id="sky" x1="0" y1="0" x2=".85" y2="1">
      <stop stop-color="#102855"/><stop offset="1" stop-color="#185ad5"/>
    </linearGradient>
  </defs>
  <rect width="64" height="64" rx="17" fill="url(#sky)"/>
  <path d="M8 32Q27 6 51 24L46 25Q27 15 12 35Z" fill="#fff"/>
  <path d="M56 32Q37 58 13 40L18 39Q37 49 52 29Z" fill="#60e8ec"/>
  <path d="M17 51C5 46 40 6 49 13S28 56 17 51Z" fill="none" stroke="#fff" stroke-width="2" opacity=".8"/>
  <path d="M32 18Q34 30 46 32Q34 34 32 46Q30 34 18 32Q30 30 32 18" fill="white"/>
  <circle cx="48" cy="13" r="3.5" fill="#60e8ec"/>
</svg>
    <span class="wordmark">天衍<small>TIANVISTA</small></span>
  </button></h1>
  <span class="pill" id="instance" hidden></span>
  <span id="handoffStatus" class="pill" role="status">
    <svg aria-hidden="true" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round">
      <rect x="4" y="7" width="16" height="13" rx="4"/><path d="M12 7V3m-2 0h4M2 12v3m20-3v3M9 12v2m6-2v2M10 17h4"/>
    </svg><span id="handoffLabel">正在确认控制状态</span>
  </span>
  <span id="status" class="pill" hidden></span>
  <span id="liveBadge" class="pill">artifacts</span>
  <button id="version" class="ghost" aria-haspopup="dialog">版本与更新</button>
  <span id="model" class="pill">model</span>
  <span id="decisions" class="pill">0 步</span>
  <span class="spacer"></span>
  <span id="updated" style="color:var(--muted);font-size:12px;"></span>
</header>

<dialog id="modules" aria-labelledby="brandTitle">
  <form method="dialog"><button class="ghost">关闭</button></form>
  <div class="brandHero">
    <img id="brandMark" alt="">
    <h2 class="wordmark" id="brandTitle">天衍<small>TIANVISTA</small></h2>
    <p>云手机托管控制台</p>
  </div>
  <dl>
    <dt>画面识别</dt><dd>识别游戏界面和画面变化</dd>
    <dt>自动操作</dt><dd>决定下一步并执行操作<small>System 1</small></dd>
    <dt>定时巡检</dt><dd>检查任务进度并安排待办<small>System 2</small></dd>
    <dt>文档</dt><dd>编辑攻略，查看游戏经验和近期记忆</dd>
    <dt>血量保护</dt><dd>监测血量，必要时触发紧急撤离</dd>
    <dt>云手机</dt><dd>每台设备独立运行，顶部显示当前设备编号</dd>
    <dt>运行分析</dt><dd>查攻略、复盘操作，支持回看截图</dd>
  </dl>
</dialog>
<dialog id="changes" aria-labelledby="versionTitle">
  <div class="between"><h2 id="versionTitle">系统版本与更新日志</h2><form method="dialog"><button class="ghost">关闭</button></form></div>
  <small>按代码更新时间排列 · 北京时间</small>
  <!-- Newest version first. Keep the time and a short user-facing summary together. -->
  <article><b>v26.12.20.10</b><time>2026-12-20 22:15</time>
    <p>菜单和记录改用功能名称。点击「运行分析」可以提问，点击「文档」可以查看攻略和经验。</p></article>
  <article><b>v26.12.20.9</b><time>2026-12-20 14:56</time>
    <p>新增「运行分析」。选择时间范围，分析操作记录和巡检结果，连续追问并点击证据回看画面。</p></article>
  <article><b>v26.12.20.8</b><time>2026-12-20 14:05</time>
    <p>控制台更名为天衍 TIANVISTA。点击左上角标志可查看六个模块的名称和职责。</p></article>
  <article><b>v26.12.20.7</b><time>2026-12-20 13:53</time>
    <p>进行中和已结束的记录分别标注「临时指令」或「阶段目标」，同时显示处理状态。</p></article>
  <article><b>v26.12.20.6</b><time>2026-12-20 13:45</time>
    <p>顶部徽标明确显示 AI 是否在操作。自动暂停时展示已确认的暂停原因。</p></article>
  <article><b>v26.12.20.5</b><time>2026-12-20 13:16</time>
    <p>趋势图改用紧凑图例，点击对比可展开明细。阶段目标和临时指令共用一个位置，新指令自动取消旧指令。</p></article>
  <article><b>v26.12.20.4</b><time>2026-12-20 13:02</time>
    <p>四项指标共用时间轴，左侧看百分比，右侧看耗时。点击指标可独立显示或隐藏，悬停可对比同一时段的读数。</p></article>
  <article><b>v26.12.20.3</b><time>2026-12-20 12:40</time>
    <p>运行变化支持按时间查看。指令、运行记录和文档各有独立入口。画面时钟移到右下角。</p></article>
  <article><b>543120a</b><time>2026-12-20 12:13</time>
    <p>点击操作轨迹可回看当时画面，最多再播放后续 10 步，然后自动回到直播。</p></article>
  <article><b>1fb1b68</b><time>2026-12-20 12:09</time>
    <p>控制台改为浅色。点击、滑动和长按增加图形提示，操作时间统一按北京时间显示。</p></article>
  <article><b>286eef2</b><time>2026-12-20 11:33</time>
    <p>重新连接 M3 前会先关闭每日公告。检查失败时会重试。</p></article>
  <article><b>820ab42</b><time>2026-12-20 11:00</time>
    <p>取消手动暂停。其他客户端接管或播放器不可用时自动暂停，确认画面恢复后继续。</p></article>
  <article><b>f9dd0b8</b><time>2026-12-19 22:48</time>
    <p>复活或换区后清除撤离状态。判断持续掉血时排除仅由模型估计的血量。</p></article>
  <article><b>31658fd</b><time>2026-12-19 22:44</time>
    <p>保存只读检查点时允许前台继续决策。治疗无效时优先撤离。</p></article>
</dialog>
<main>
  <!-- Left: Real-time game stream & overlay -->
  <section class="panel">
    <div class="panelHead">
      <h2><span class="moduleName">云手机直播</span></h2>
      <div class="headRight">
        <button id="returnLive" type="button" hidden>返回直播</button>
        <span id="resolution"></span>
        <button id="toggleOverlay" class="ghost active" type="button">轨迹标注: 开</button>
      </div>
    </div>
    <div id="actionBar">
      <span id="actionBadge" class="actionBadge">待命</span>
      <span id="actionDetail" class="actionDetail">等待模型操作…</span>
      <span id="actionMeta" class="actionMeta"></span>
    </div>
    <div id="screenWrap">
      <div id="screenEmpty" class="empty">等待画面流…</div>
      <div id="stage" hidden>
        <img id="stream" alt="云手机画面">
        <svg id="overlay" preserveAspectRatio="none"></svg>
        <time id="frameTime"></time>
      </div>
    </div>
    <div class="stripTitle"><span><span class="moduleName">操作轨迹</span></span><small>点击回放 · 北京时间 · 最新在左</small></div>
    <div id="recentStrip"><span class="chip">暂无操作记录</span></div>
  </section>

  <section class="panel" id="right">
    <nav class="mainTabs" aria-label="工作区">
      <button class="tabBtn active" data-tab="trends">概览</button>
      <button class="tabBtn" data-tab="orders">我的指令<span class="tabCount" id="orderCount" hidden></span></button>
      <button class="tabBtn" data-tab="stream">运行记录</button>
      <button class="tabBtn" data-tab="docs">文档</button>
      <button class="tabBtn" data-tab="ask" title="查阅攻略和经验，对照操作记录与截图">运行分析</button>
      <button class="primary" id="newOrder">＋ 发指令</button>
    </nav>
    <div id="toast" role="status"></div>
    <div id="pane-ask" class="tabPane">
      <div id="askTop" class="between">
        <h2>运行分析</h2><button id="newChat" class="ghost">＋ 新对话</button>
      </div>
      <div id="askThread" role="log" aria-live="polite">
        <div id="askWelcome">
          <span class="type">本设备 · 只读</span>
          <h3>想问攻略，还是复盘操作？</h3>
          <p>可以查阅这台设备的全部运行文件，包括攻略、游戏经验、近期记忆和历史记录。所选时段用于复盘操作、截图和巡检结果。支持追问，不会执行游戏操作。</p>
          <button>按我的攻略，刚才应该怎么做？哪一步偏离了？</button>
          <button>刚才为什么回城？有画面依据吗？</button>
          <button>最近有没有反复点击却没进展的情况？</button>
          <button>最近一次巡检发现了什么？后面做了哪些操作？</button>
        </div>
        <div id="askMessages"></div>
      </div>
      <form id="askForm">
        <div class="between"><label>记录范围 <select id="askSpan">
          <option value="900">近 15 分钟</option><option value="3600" selected>近 1 小时</option>
          <option value="21600">近 6 小时</option><option value="86400">近 24 小时</option>
        </select></label><small>北京时间 · 只读</small></div>
        <textarea id="askInput" aria-label="输入运行分析问题" rows="2" maxlength="800" placeholder="输入问题，Enter 发送，Shift + Enter 换行"></textarea>
        <div id="askError" role="alert"></div>
        <div class="between"><small>保留最近 12 轮 · 闲置 1 小时后清空</small><button class="primary" id="askSend">提问</button></div>
      </form>
    </div>
    <div class="tabPane active" id="pane-trends">
      <section class="intro">
        <div class="between"><h2 id="currentAction">等待操作</h2><button class="link" data-open="orders">查看指令 ›</button></div>
        <div id="goalSummary" class="muted"></div>
        <div id="attention" hidden><div class="between">
          <b id="streak"></b><button class="link" id="checkSteps">查看操作 ›</button>
        </div></div>
      </section>
      <section class="trendBlock">
        <div class="between" id="period">
          <h2>运行变化</h2>
          <div class="choices">
            <button data-span="900">15 分钟</button><button data-span="3600" class="active">1 小时</button>
            <button data-span="21600">6 小时</button><button data-span="86400">24 小时</button>
          </div>
        </div>
        <div id="metrics"></div>
        <div id="plot" tabindex="0" role="group" aria-label="北京时间走势，左右方向键逐段查看">
          <svg id="curve" width="100%" height="116"></svg>
          <div id="cursor" hidden></div><div id="tip" hidden></div>
        </div>
        <div class="between"><details id="comparison"><summary>对比明细</summary>
          <small id="compare"></small>
          <table><thead><tr><th>指标</th><th>最近</th><th>此前</th><th>变化</th></tr></thead><tbody id="metricRows"></tbody></table>
        </details><small id="timeSpan"></small>
          <div class="choices"><button id="prev" aria-label="上一时段">‹</button><button id="now">最新</button><button id="next" aria-label="下一时段">›</button></div>
        </div>
      </section>
      <section>
        <div class="between"><h2>刚才发生了什么</h2><button class="link" data-open="stream">全部记录 ›</button></div>
        <div id="recentLog"></div>
      </section>
      <details class="explain"><summary>统计口径与技术指标</summary>
        <p>画面变化率仅统计有对比结果的步骤。画面改变不代表任务完成。同区域重复点击按 20 像素网格统计点击和长按，包含不连续的操作。单步耗时包含等待。</p>
        <p>表格对比最近最多 40 步与此前最多 80 步，此前不足 8 步不做比较。图表独立按北京时间分段，最新一段可能还未结束。空白表示缺少样本。</p>
        <p id="technical"></p>
      </details>
    </div>
    <div class="tabPane" id="pane-orders">
      <section class="intro">
        <div class="between"><h2>阶段目标</h2><button class="link" id="clearFocusBtn">清除目标</button></div>
        <div id="activeFocusText"></div>
      </section>
      <section>
        <div class="modeGroup">
          <button class="modePill active" data-mode="nudge">临时指令</button>
          <button class="modePill" data-mode="focus">阶段目标</button>
        </div>
        <textarea id="composerInput" rows="2" aria-label="指令内容" placeholder="希望它接下来做什么？例如，先整理背包。"></textarea>
        <div class="composerFoot"><small id="modeSafetyHint">发送后替换当前目标或指令，完成、受阻或取消后结束。</small>
          <button id="sendBtn" class="primary">发送指令</button></div>
      </section>
      <section id="commands"></section>
    </div>
    <div class="tabPane" id="pane-stream">
      <section>
        <div class="between"><h2>运行记录</h2><small>北京时间 · 最新在前</small></div>
        <div id="filters" class="choices">
          <button class="active" data-filter="全部">全部</button><button data-filter="操作">操作</button>
          <button data-filter="巡检">巡检</button><button data-filter="系统">系统</button><button data-filter="解说">解说</button>
        </div>
        <div id="timeline"></div>
      </section>
    </div>
    <div id="pane-docs" class="tabPane">
      <div class="docSubTabs">
        <button class="subBtn active" data-doc="playbook">我的攻略<small>可编辑</small></button>
        <button class="subBtn" data-doc="guide">游戏经验<small>只读</small></button>
        <button class="subBtn" data-doc="working">近期记忆<small>只读</small></button>
        <button class="subBtn" data-doc="todos">巡检待办<small>只读</small></button>
        <button class="subBtn" data-doc="charter">运行规则<small>只读</small></button>
      </div>
      <!-- GUIDE.md viewer -->
      <div id="doc-guide" class="docView" hidden>
        <div class="docToolbar">
          <span>游戏经验 · GUIDE.md · 只读</span>
          <div>
            <span id="guideMeta"></span>
            <button id="toggleGuideRaw" class="ghost" type="button" style="margin-left:6px;">切换源码视图</button>
          </div>
        </div>
        <div id="guideBody" class="mdBody">暂无 GUIDE.md 内容</div>
      </div>

      <!-- WORKING.md viewer -->
      <div id="doc-working" class="docView" hidden>
        <div class="docToolbar">
          <span>近期记忆 · WORKING.md · 只读</span>
          <span id="workingMeta"></span>
        </div>
        <div id="workingBody" class="mdBody">暂无 WORKING.md 内容</div>
      </div>

      <!-- PLAYBOOK.md viewer + pure-UI editor -->
      <div id="doc-playbook" class="docView">
        <h2>我的攻略 · PLAYBOOK.md</h2>
        <p class="muted">可编辑的长期参考资料。临时任务请到「我的指令」发送。</p>
        <div class="docToolbar">
          <span id="playbookMeta">当前 0 / 16384 字符</span>
          <div style="display:flex;gap:6px;">
            <button id="pbModeRead" class="ghost active" type="button">阅读视图</button>
            <button id="pbModeEdit" class="ghost" type="button">编辑全文</button><button id="pbModeAppend" class="ghost">追加段落</button>
          </div>
        </div>
        <div id="pbReadWrap">
          <div id="playbookBody" class="mdBody">还没有攻略。点击「编辑全文」添加。</div>
        </div>
        <div id="pbEditWrap" hidden>
          <textarea id="pbTextarea" class="pbEditor" placeholder="在此粘贴或编辑参考攻略 Markdown 内容（支持整篇替换保存或追加）…"></textarea>
          <div class="btnRow">
            <button id="pbReplaceBtn" class="primary" type="button">整篇替换保存</button>
            <button id="pbAppendBtn" class="secondary" type="button">作为新段落追加到末尾</button>
            <span class="spacer"></span>
            <span id="pbEditCount" style="font-size:11.5px;color:var(--muted);">0 / 16384</span>
            <button id="pbClearBtn" class="danger" type="button">清空参考攻略</button>
          </div>
        </div>
      </div>

      <!-- TODOS viewer -->
      <div id="doc-todos" class="docView" hidden>
        <div class="docToolbar">
          <span>巡检待办 · System 2 · 只读</span>
          <span id="todosMeta"></span>
        </div>
        <div id="todosBody"><div class="empty">暂无战略待办记录</div></div>
      </div>

      <div id="doc-charter" class="docView" hidden>
        <h2>运行规则 · 只读</h2>
        <p class="muted"><b class="moduleName">血量保护</b> · 监测血量，必要时触发紧急撤离。</p>
        <p class="muted">启动时设定的规则。阶段目标和指令不能覆盖这些规则。</p>
        <pre id="baseGoalBox" class="rawPre"></pre>
      </div>
    </div>
  </section>
</main>
<dialog id="evidence" aria-label="画面证据">
  <div class="between"><b id="proofTitle"></b><form method="dialog"><button class="ghost">关闭</button></form></div>
  <img id="proofImage" alt="历史操作截图">
  <div class="between"><div class="choices"><button id="proofBefore">操作前</button><button id="proofAfter">操作后</button></div>
    <small id="proofInfo"></small><div class="choices"><button id="proofPlay">▶ 回放这一步</button><button id="proofPrev">‹ 上一条</button><button id="proofNext">下一条 ›</button></div>
  </div>
</dialog>

<!-- Legacy API compatibility note: backend also accepts /playbook for automated tests -->
<script>
const $ = (id) => document.getElementById(id);
let lastArtifactImage = null;
let lastTimelineSig = '';
let activeTab = 'trends';
let logFilter = '全部';
let lastDocSignature = '';
let appendMode = false;
let showOverlay = true;
let guideRawMode = false;
let pbEditing = false;
let pbDirty = false;
let controlMode = 'nudge';
let latestActions = [];
let replay = null;
let latestState = null;
let screenSize = { width: 1280, height: 720 };
let liveLoopTimer = null;
let liveMode = 'artifacts';
let liveStreamId = '';
let liveFps = 1.0;

function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function fmtTime(epochSec) {
  if (!epochSec) return '—';
  return clockTime.format(epochSec * 1000);
}

function renderMarkdown(md) {
  const src = String(md || '').trim();
  if (!src) return '<div class="empty">暂无内容</div>';
  const lines = src.replace(/\r\n/g, '\n').split('\n');
  const out = [];
  let inList = false;
  const inline = (s) => esc(s)
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  for (const raw of lines) {
    const line = raw.trimEnd();
    const trimmed = line.trim();
    if (!trimmed) {
      if (inList) { out.push('</ul>'); inList = false; }
      continue;
    }
    if (trimmed.startsWith('### ')) {
      if (inList) { out.push('</ul>'); inList = false; }
      out.push(`<h3>${inline(trimmed.slice(4))}</h3>`);
    } else if (trimmed.startsWith('## ')) {
      if (inList) { out.push('</ul>'); inList = false; }
      out.push(`<h2>${inline(trimmed.slice(3))}</h2>`);
    } else if (trimmed.startsWith('# ')) {
      if (inList) { out.push('</ul>'); inList = false; }
      out.push(`<h1>${inline(trimmed.slice(2))}</h1>`);
    } else if (/^([-*•]|\d+\.)\s+/.test(trimmed)) {
      if (!inList) { out.push('<ul>'); inList = true; }
      out.push(`<li>${inline(trimmed.replace(/^([-*•]|\d+\.)\s+/, ''))}</li>`);
    } else {
      if (inList) { out.push('</ul>'); inList = false; }
      out.push(`<p>${inline(trimmed)}</p>`);
    }
  }
  if (inList) out.push('</ul>');
  return out.join('');
}

const brandImage = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(document.querySelector('#brand svg').outerHTML);
$('brandIcon').href = $('brandMark').src = brandImage;
$('brand').onclick = () => $('modules').showModal();
$('version').textContent = document.querySelector('#changes b').textContent + ' · 更新日志';
$('version').onclick = () => $('changes').showModal();
function openTab(name) {
  activeTab = name;
  document.querySelectorAll('.tabBtn').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  document.querySelectorAll('.tabPane').forEach(p => p.classList.toggle('active', p.id === 'pane-' + name));
  $('newOrder').hidden = name === 'orders' || name === 'ask';
  if (name === 'ask') openAsk();
  if (latestState) renderWorkspace(latestState);
}
document.querySelectorAll('[data-tab],[data-open]').forEach(btn => {
  btn.onclick = () => openTab(btn.dataset.tab || btn.dataset.open);
});
$('newOrder').onclick = () => {
  openTab('orders');
  document.querySelector('[data-mode=nudge]').click();
};
function openDocSubTab(docName) {
  document.querySelectorAll('.subBtn').forEach((b) => b.classList.toggle('active', b.dataset.doc === docName));
  document.querySelectorAll('.docView').forEach((v) => { v.hidden = v.id !== `doc-${docName}`; });
}

document.querySelectorAll('.subBtn').forEach((btn) => {
  btn.addEventListener('click', () => openDocSubTab(btn.dataset.doc));
});

$('toggleGuideRaw').addEventListener('click', () => {
  guideRawMode = !guideRawMode;
  $('toggleGuideRaw').textContent = guideRawMode ? '切换渲染视图' : '切换源码视图';
  lastDocSignature = '';
  if (latestState) renderDocuments(latestState);
});

function setPlaybookEditMode(editing, append = false) {
  if (editing && appendMode !== append && pbDirty) {
    if (!confirm('切换编辑方式会放弃未保存的内容，确定继续吗？')) return;
    pbDirty = false;
  }
  if (editing) appendMode = append;
  pbEditing = editing;
  $('pbModeRead').classList.toggle('active', !editing);
  $('pbModeEdit').classList.toggle('active', editing && !appendMode);
  $('pbModeAppend').classList.toggle('active', editing && appendMode);
  $('pbReadWrap').hidden = editing;
  $('pbEditWrap').hidden = !editing;
  $('pbReplaceBtn').hidden = appendMode;
  $('pbAppendBtn').hidden = !appendMode;
  $('pbClearBtn').hidden = appendMode;
  if (editing && !pbDirty) {
    $('pbTextarea').value = appendMode ? '' : (latestState?.documents?.playbook?.content || '');
    $('pbTextarea').placeholder = appendMode ? '输入要追加的内容' : '编辑攻略全文';
    updatePbCounter();
  }
}
$('pbModeRead').onclick = () => setPlaybookEditMode(false);
$('pbModeEdit').onclick = () => setPlaybookEditMode(true);
$('pbModeAppend').onclick = () => setPlaybookEditMode(true, true);

function updatePbCounter() {
  const len = $('pbTextarea').value.length;
  const max = latestState?.documents?.playbook?.max_chars || 16384;
  $('pbEditCount').textContent = `${len} / ${max}`;
  $('pbEditCount').style.color = len > max ? 'var(--err)' : 'var(--muted)';
}
$('pbTextarea').addEventListener('input', () => { pbDirty = true; updatePbCounter(); });

async function postAction(payload) {
  const res = await fetch('/api/command', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  return await res.json();
}

function showToast(msg, isError = false) {
  const el = $('toast');
  el.textContent = msg || '';
  el.className = isError ? 'err' : '';
  clearTimeout(showToast.timer);
  showToast.timer = setTimeout(() => el.textContent = '', 6000);
}

$('pbReplaceBtn').addEventListener('click', async () => {
  const content = $('pbTextarea').value.trim();
  if (!content) { showToast('替换内容不能为空；如需清空请点右侧「清空参考攻略」', true); return; }
  $('pbReplaceBtn').disabled = true;
  try {
    const res = await postAction({ action: 'playbook_replace', content });
    showToast(res.message, !res.ok);
    if (res.ok) { pbDirty = false; setPlaybookEditMode(false); await tick(); }
  } catch (e) { showToast('保存失败：' + e, true); }
  finally { $('pbReplaceBtn').disabled = false; }
});

$('pbAppendBtn').addEventListener('click', async () => {
  const content = $('pbTextarea').value.trim();
  if (!content) { showToast('请输入要追加的段落内容', true); return; }
  $('pbAppendBtn').disabled = true;
  try {
    const res = await postAction({ action: 'playbook_append', content });
    showToast(res.message, !res.ok);
    if (res.ok) { pbDirty = false; setPlaybookEditMode(false); await tick(); }
  } catch (e) { showToast('追加失败：' + e, true); }
  finally { $('pbAppendBtn').disabled = false; }
});

$('pbClearBtn').addEventListener('click', async () => {
  if (!confirm('确认清空 PLAYBOOK.md 参考攻略吗？（不影响顶层安全总纲和 GUIDE.md 实机经验）')) return;
  $('pbClearBtn').disabled = true;
  try {
    const res = await postAction({ action: 'playbook_clear' });
    showToast(res.message, !res.ok);
    if (res.ok) { $('pbTextarea').value = ''; pbDirty = false; updatePbCounter(); setPlaybookEditMode(false); await tick(); }
  } catch (e) { showToast('清空失败：' + e, true); }
  finally { $('pbClearBtn').disabled = false; }
});

const drafts = {nudge:'', focus:''};
document.querySelectorAll('.modePill').forEach(btn => {
  btn.onclick = () => {
    const input = $('composerInput');
    drafts[controlMode] = input.value;
    controlMode = btn.dataset.mode;
    const focus = controlMode === 'focus';
    document.querySelectorAll('.modePill').forEach(b => b.classList.toggle('active', b === btn));
    input.value = drafts[controlMode];
    input.placeholder = focus ? '接下来优先做什么？' : '希望它接下来做什么？例如，先整理背包。';
    $('modeSafetyHint').textContent = focus ? '阶段目标和临时指令只保留最新一条。' : '发送后替换当前目标或指令，完成、受阻或取消后结束。';
    $('sendBtn').textContent = focus ? '保存目标' : '发送指令';
    input.focus();
  };
});

async function clearFocus() {
  try {
    const res = await postAction({ action: 'focus_clear', directive_id: $('clearFocusBtn').dataset.id });
    showToast(res.message, !res.ok);
    await tick();
  } catch (e) { showToast('操作失败：' + e, true); }
}
$('clearFocusBtn').addEventListener('click', clearFocus);


const handoffStatus = $('handoffStatus');
let lastPaused;
let pauseReason = '', handoffKnown = false, stateKnown = false;
function renderHandoff() {
  const running = latestState?.status === 'running';
  const active = stateKnown && handoffKnown && running && !lastPaused;
  const paused = handoffKnown && lastPaused;
  const reason = {'other client':'其他客户端占用','player unavailable':'播放器不可用'}[pauseReason];
  const label = paused ? 'AI 已暂停' + (reason ? ' · '+reason : '')
    : active ? 'AI 自动操作中' : stateKnown && !running ? 'AI 未运行' : '控制状态未知';
  if ($('handoffLabel').textContent !== label) $('handoffLabel').textContent = label;
  handoffStatus.className = 'pill' + (active ? ' running' : paused ? ' paused' : '');
  handoffStatus.title = paused ? label+'。每 5 分钟检查，画面恢复后自动继续。'
    : active ? '当前由 AI 控制云手机，包括操作之间的等待时间。' : label;
  $('status').hidden = !stateKnown || running;
}
let handoffVersion = 0;
async function updateHandoff() {
  const version = ++handoffVersion;
  try {
    const data = await (await fetch('/api/handoff', {cache:'no-store'})).json();
    if (version !== handoffVersion) return;
    if (typeof data.paused !== 'boolean') throw Error('无法确认状态');
    pauseReason = data.reason || '';
    handoffKnown = true;
    if (lastPaused !== undefined && lastPaused !== data.paused && liveMode === 'live') {
      if (liveFps > 2) startMjpegStream();
      else refreshLiveFrame();
    }
    lastPaused = data.paused;
    renderHandoff();
  } catch (e) {
    if (version === handoffVersion) { handoffKnown = false; renderHandoff(); }
  }
}
updateHandoff();
setInterval(updateHandoff, 3000);

async function sendControl() {
  const input = $('composerInput');
  const text = input.value.trim();
  if (!text || $('sendBtn').disabled) return;
  const mode = controlMode;
  $('sendBtn').disabled = true;
  try {
    const action = controlMode === 'focus' ? 'focus_set' : 'nudge';
    const res = await postAction({ action, text });
    showToast(res.message || (res.ok ? '已发送' : '发送失败'), !res.ok);
    if (res.ok) {
      if (mode === controlMode && input.value.trim() === text) input.value = '';
      if (drafts[mode].trim() === text) drafts[mode] = '';
      await tick();
    }
  } catch (e) { showToast('发送失败：' + e, true); }
  finally { $('sendBtn').disabled = false; }
}
$('sendBtn').addEventListener('click', sendControl);
$('composerInput').addEventListener('keydown', (e) => {
  if (!e.isComposing && e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendControl(); }
});
$('composerInput').addEventListener('input', () => {
  const el = $('composerInput');
  el.style.height = '42px';
  el.style.height = Math.min(el.scrollHeight, 120) + 'px';
});

/* Left screen overlay */
$('toggleOverlay').addEventListener('click', () => {
  showOverlay = !showOverlay;
  $('toggleOverlay').textContent = showOverlay ? '轨迹标注: 开' : '轨迹标注: 关';
  $('toggleOverlay').classList.toggle('active', showOverlay);
  renderOverlay(replay ? [replay.current] : latestActions);
});

const gestures = {
  tap: ['点击', 'M10 9a5 5 0 1 1 7 0 M12 17V7a1.5 1.5 0 0 1 3 0v6l5 1v4l-2 4h-7l-5-7 2-1 4 3'],
  long_press: ['长按', 'M12 2a10 10 0 1 1-8 4 M12 7v5l4 2'],
  tap_sequence: ['连点', 'M8 6a6 6 0 1 0 .1 12A6 6 0 0 0 8 6 M16 6a6 6 0 1 1 0 12 M6 12h4 M8 10v4'],
  swipe: ['滑动', 'M3 12h18m-6-6 6 6-6 6'],
  long_press_drag: ['长按拖动', 'M9 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0 M10 12h11m-5-5 5 5-5 5'],
  key: ['按键', 'M2 5h20v14H2z M6 10h1m4 0h1m4 0h1M8 15h8'],
  text: ['输入', 'M4 8V4h16v4M12 4v16m-4 0h8'],
  wait: ['等待', 'M12 2a10 10 0 1 1-.01 0 M9 9v6m6-6v6'],
  reload: ['刷新', 'M20 10a8 8 0 1 0-2 8 M20 4v6h-6']
};
function gestureIcon(act) {
  const a = act.arguments || {};
  const angle = ['swipe','long_press_drag'].includes(act.tool)
    ? Math.atan2(a.y2-a.y1,a.x2-a.x1)*180/Math.PI : 0;
  return `<svg aria-hidden="true" viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path transform="rotate(${angle || 0} 12 12)" d="${gestures[act.tool][1]}"/></svg>`;
}
function formatAction({tool, arguments:a}) {
  const seconds = ms => Number((Number(ms)/1000).toFixed(2)) + ' 秒';
  const pos = (x,y) => '(' + x + ', ' + y + ')';
  const direction = ['向右','右下','向下','左下','向左','左上','向上','右上'][
    (Math.round(Math.atan2(a.y2-a.y1,a.x2-a.x1)*4/Math.PI)+8)%8];
  switch(tool) {
    case 'tap': return [a.topic, pos(a.x,a.y)].filter(Boolean).join(' · ');
    case 'long_press': return seconds(a.duration_ms ?? 900) + ' · ' + pos(a.x,a.y);
    case 'tap_sequence': return (a.steps || []).length + ' 次';
    case 'long_press_drag':
    case 'swipe': return (tool === 'swipe' ? '' : seconds(a.hold_ms ?? 500) + ' · ') +
      direction + ' ' + pos(a.x1,a.y1) + ' → ' + pos(a.x2,a.y2);
    case 'key': return ({Back:'返回',Home:'主页',Enter:'确认'})[a.key] || a.key;
    case 'text': return (a.text || '').length + ' 个字符' + (a.press_enter ? ' · 回车' : '');
    case 'wait': return '请求 ' + seconds(a.ms ?? 1000);
    case 'reload': return '重新加载画面';
    default: return tool;
  }
}

let actionSignature = '';
function renderActionBar(actions, state) {
  const cur = actions.at(-1);
  if (!cur) return;
  const signature = [cur.call_id, cur.status, state.no_change_streak, replay?.current?.seq].join('/');
  if (signature === actionSignature) return;
  actionSignature = signature;
  const shown = replay?.current || cur;
  const badge = $('actionBadge');
  badge.className = 'actionBadge ' + shown.tool;
  badge.innerHTML = gestureIcon(shown) + gestures[shown.tool][0];
  $('actionDetail').textContent = formatAction(shown);
  $('actionDetail').title = $('actionDetail').textContent;
  const status = shown.status === 'running' ? '执行中' : shown.success === false ? '未执行' : '完成';
  $('actionMeta').textContent = '#' + shown.seq + ' · ' + status +
    (!replay && state.no_change_streak >= 2 ? ' · 连续' + state.no_change_streak + '步无变化' : '');
  $('recentStrip').innerHTML = actions.slice().reverse().map(act =>
    `<button type="button" data-seq="${act.seq}" aria-current="${act.seq === replay?.current?.seq}"
       ${canReplay(act) ? '' : 'disabled'} class="chip ${act.tool} ${act.success === false ? 'failed' : ''}"
       title="${canReplay(act) ? '回放此步和后续最多 10 步' : '暂无完整画面'} · ${esc(formatAction(act))}">
       <div><span class="gesture">${gestureIcon(act)}${gestures[act.tool][0]}</span><small>#${act.seq}</small></div>
       <span class="summary">${esc(formatAction(act))}</span>
       <div><time>${fmtTime(act.timestamp)}</time><small>${act.success === false ? '未执行' : act.status === 'running' ? '执行中' : '完成'}</small></div>
     </button>`).join('');
}

function canReplay(act) {
  return act.before && act.after && act.timestamp && act.status === 'completed';
}

function returnLive() {
  if (!replay) return;
  replay.abort.abort();
  replay = null;
  $('returnLive').hidden = true;
  $('stage').hidden = true;
  $('stream').removeAttribute('src');
  lastArtifactImage = null;
  latestActions = latestState.recent_actions || [];
  showLive(latestState);
  updateStreamClock();
  actionSignature = '';
  renderActionBar(latestActions, latestState);
  renderOverlay(latestActions);
}

async function playFrom(seq) {
  const start = latestActions.findIndex(a => a.seq === seq);
  if (start < 0 || !canReplay(latestActions[start])) return;
  const steps = latestActions.slice(start, start + 11).filter(canReplay);
  replay?.abort.abort();
  const session = replay = {current:steps[0], after:false, abort:new AbortController()};
  const img = $('stream');
  ensureLiveLoop('replay', 1);
  img.onload = img.onerror = null;
  img.removeAttribute('src');
  $('stage').hidden = true;
  $('screenEmpty').hidden = false;
  $('screenEmpty').textContent = '正在读取历史画面…';
  updateStreamClock();
  $('returnLive').hidden = false;
  $('liveBadge').className = 'pill replay';
  $('liveBadge').textContent = '回放加载中';
  drawnAction = '';
  let previous;
  async function frame(id) {
    if (session !== replay) throw Error('cancelled');
    if (previous === id) return;
    const timer = setTimeout(() => session.abort.abort(), 8000);
    try {
      const response = await fetch('/api/frame/' + id, {signal:session.abort.signal});
      if (!response.ok) throw Error('missing');
      const blob = await response.blob();
      if (session !== replay) throw Error('cancelled');
      const url = URL.createObjectURL(blob);
      try {
        img.src = url;
        await img.decode();
      } finally { URL.revokeObjectURL(url); }
      if (session !== replay) throw Error('cancelled');
      previous = id;
    } finally { clearTimeout(timer); }
  }
  try {
    for (const [index, act] of steps.entries()) {
      await frame(act.before);
      if (session !== replay) return;
      session.current = act;
      session.after = false;
      $('stage').hidden = false;
      $('screenEmpty').hidden = true;
      $('liveBadge').textContent = '回放 ' + (index + 1) + ' / ' + steps.length;
      updateStreamClock();
      renderActionBar(latestActions, latestState);
      renderOverlay([act]);
      $('recentStrip').querySelector('[aria-current=true]')?.scrollIntoView({block:'nearest',inline:'nearest'});
      await new Promise(resolve => setTimeout(resolve, act.tool === 'wait' ? 550 : 1200));
      if (session !== replay) return;
      session.after = true;
      renderOverlay([]);
      await frame(act.after);
      if (session !== replay) return;
      $('actionMeta').textContent = '#' + act.seq + (act.success ? ' · 操作后' : ' · 未执行');
      await new Promise(resolve => setTimeout(resolve, index === steps.length-1 ? 1000 : 450));
    }
  } catch (error) {
    if (session === replay) showToast('历史画面不可用，已退出回放', true);
  } finally {
    if (session === replay) returnLive();
  }
}

$('recentStrip').addEventListener('click', event => {
  const chip = event.target.closest('button[data-seq]');
  if (chip) playFrom(Number(chip.dataset.seq));
});
$('returnLive').addEventListener('click', returnLive);
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && replay) returnLive();
});

let drawnAction = '';
function renderOverlay(actions) {
  const svg = $('overlay');
  const act = actions.at(-1);
  if (!showOverlay || !act || act.success === false || act.tool === 'wait' ||
      (replay ? replay.after : !act.timestamp || Date.now()/1000 - act.timestamp > 3)) {
    drawnAction = '';
    svg.replaceChildren();
    return;
  }
  if (drawnAction === act.call_id) return;
  drawnAction = act.call_id;
  const {width:w, height:h, arguments:a, tool} = act;
  svg.setAttribute('viewBox', '0 0 ' + w + ' ' + h);
  const size = Math.min(w,h)/600;
  const parts = [];
  function point(x,y,hold=false,number='') {
    if (![x,y].every(Number.isFinite)) return;
    const tone = hold ? '#ffbd38' : '#ff4268';
    parts.push(`<g transform="translate(${x} ${y}) scale(${size})">
      <circle class="tapPulse" r="19" fill="none" stroke="${tone}" stroke-width="4"/>
      <circle r="15" fill="${tone}" stroke="white" stroke-width="3"/>
      ${hold ? '<circle class="holdRing" r="24" pathLength="100" transform="rotate(-90)" fill="none" stroke="#ffbd38" stroke-width="5"/>' : ''}
      ${number ? '<text y="6" text-anchor="middle" fill="white" font-size="18" font-weight="700">'+number+'</text>' :
         '<circle r="5" fill="white"/>'}</g>`);
  }
  if (tool === 'tap' || tool === 'long_press') point(a.x,a.y,tool === 'long_press');
  if (tool === 'tap_sequence' && Array.isArray(a.steps)) {
    a.steps.forEach((s,i) => {
      if (!s) return;
      parts.push(`<g style="animation:pressStep .3s ${i*.32}s backwards">`);
      point(s.x,s.y,false,i+1);
      parts.push('</g>');
    });
  }
  if (['swipe','long_press_drag'].includes(tool) && [a.x1,a.y1,a.x2,a.y2].every(Number.isFinite)) {
    const dx = a.x2-a.x1, dy = a.y2-a.y1;
    const len = Math.hypot(dx,dy)/size;
    const angle = Math.atan2(dy,dx)*180/Math.PI;
    parts.push(`<g transform="translate(${a.x1} ${a.y1}) rotate(${angle}) scale(${size})">
      <path d="M0 0H${len}" stroke="white" stroke-width="9"/>
      <path d="M0 0H${len}" stroke="#009eee" stroke-width="5"/>
      <path d="M-18 -12L0 0 -18 12" transform="translate(${len} 0)" fill="none" stroke="#00caff" stroke-width="7" stroke-linejoin="round"/>
      <circle r="8" fill="white" stroke="#007abb" stroke-width="3"><animate attributeName="cx" from="0" to="${len}" dur="1s" repeatCount="2"/></circle></g>`);
    point(a.x1,a.y1,tool === 'long_press_drag');
  }
  svg.innerHTML = parts.join('');
  const ring = svg.querySelector('.holdRing');
  if (ring) ring.style.animationDuration = Math.min(2500, Number(a.hold_ms ?? a.duration_ms ?? 900)) + 'ms';
}

const measures = {
  avg_latency_s:['单步耗时',' 秒','steps'],
  change_rate:['画面变化率','%','observed'],
  dup_tap_rate:['同区域重复点击','%','taps'],
  wait_rate:['等待占比','%','steps']
};
const colors = {avg_latency_s:'#205fd0',change_rate:'#008165',dup_tap_rate:'#c15508',wait_rate:'#8740be'};
const visibleMetrics = new Set(Object.keys(measures));
let span = 3600, end = 0, trend = null, trendRequest = 0, refreshAt = 0;
let pinned = null, plottedWidth = 0;
const shortDate = new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit'});
const atDate = ts => shortDate.format(ts*1000);
const timeLabel = ts => span===900 ? fmtTime(ts) : fmtTime(ts).slice(0,5);

function renderMetrics(state) {
  const a = state.analytics || {}, r = a.recent, b = a.baseline;
  $('compare').textContent = '最近 ' + (r?.steps || 0) + ' 步' + (b ? ' 对比此前 ' + b.steps + ' 步' : ' · 此前样本不足');
  const names = ['耗时','画面变化','重复点击','等待'];
  const buttons = Object.entries(measures).map(([key,[label,unit,count]],i) => {
    const value = r?.[count] ? r[key]+unit.trim() : '—';
    return `<button data-key="${key}" style="--series:${colors[key]}" title="${label} · 最近 ${r?.steps||0} 步 · 点击切换" aria-pressed="${visibleMetrics.has(key)}">${names[i]}<b>${value}</b></button>`;
  }).join('');
  if ($('metrics').dataset.last !== buttons) {
    $('metrics').innerHTML = buttons;
    $('metrics').dataset.last = buttons;
  }
  const html = Object.entries(measures).map(([key,[label,unit,count]]) => {
    const val = w => w?.[count] ? w[key] : null;
    const cur = val(r), old = val(b);
    const diff = cur == null || old == null ? null : Number((cur-old).toFixed(2));
    const delta = diff == null ? '—' : (diff>0?'+':'') + diff + (unit==='%' ? ' 个百分点' : unit);
    return `<tr><td>${label}</td>
      <td>${cur==null?'—':cur+unit}</td><td>${old==null?'—':old+unit}</td><td>${delta}</td></tr>`;
  }).join('');
  if ($('metricRows').dataset.last !== html) {
    $('metricRows').innerHTML = html;
    $('metricRows').dataset.last = html;
  }
  $('technical').textContent = `最近 ${r?.steps || 0} 步 · 平均输入 ${r?.avg_input_tokens ?? '—'} tokens · 缓存命中 ${r?.cache_hit_rate ?? '—'}% · 巡检 ${a.counts?.audits ?? 0} 次 · 待办 ${a.counts?.todos_active ?? 0} 项`;
  if (Date.now() >= refreshAt && (!end || !trend)) loadTrend();
}

async function loadTrend(reset=false) {
  const request = ++trendRequest;
  refreshAt = Infinity;
  if (reset) {
    trend = null;
    pinned = null;
    drawTrend();
  }
  try {
    const res = await fetch('/api/trend?span='+span+'&end='+end, {cache:'no-store'});
    if (!res.ok) throw Error();
    const data = await res.json();
    if (request !== trendRequest) return;
    if (trend?.end !== data.end) pinned = null;
    trend = data;
    drawTrend();
  } catch {
    if (request === trendRequest) $('timeSpan').textContent = '走势暂不可用，正在重试';
  } finally {
    if (request === trendRequest) refreshAt = Date.now()+10000;
  }
}
$('period').onclick = e => {
  if (!e.target.dataset.span) return;
  span = Number(e.target.dataset.span);
  document.querySelectorAll('[data-span]').forEach(b => b.classList.toggle('active', +b.dataset.span===span));
  loadTrend(true);
};
$('prev').onclick = () => { end = trend.start; loadTrend(true); };
$('next').onclick = () => { end = trend.end + span >= trend.latest ? 0 : trend.end + span; loadTrend(true); };
$('now').onclick = () => { end = 0; loadTrend(true); };
$('metrics').onclick = e => {
  const row = e.target.closest('[data-key]');
  if (!row) return;
  const key = row.dataset.key;
  if (visibleMetrics.has(key)) visibleMetrics.delete(key);
  else visibleMetrics.add(key);
  renderMetrics(latestState);
  document.querySelector('#metrics [data-key='+key+']').focus({preventScroll:true});
  drawTrend();
};

const leftPad = 40, rightPad = 42;
function drawTrend() {
  const w = plottedWidth = $('plot').clientWidth;
  if (!w) return;

  $('prev').disabled = !trend?.points?.length || trend.start<=trend.first;
  $('next').disabled = !trend?.points?.length || !end || trend.end>=trend.latest;
  $('now').classList.toggle('active', !end);
  $('cursor').hidden = $('tip').hidden = true;
  if (!trend?.points?.length) {
    $('curve').innerHTML = '<text x="50%" y="50%" text-anchor="middle">'+(trend?'暂无带时间的操作记录':'正在加载…')+'</text>';
    $('timeSpan').textContent = '';
    return;
  }
  const {interval,points,start} = trend;
  const duration = interval<60 ? interval+'秒' : interval/60+'分钟';
  $('timeSpan').textContent = atDate(start)+(atDate(start)!==atDate(trend.end)?' – '+atDate(trend.end):'')+' · '+duration+'/格';
  const seconds = points.map(p => p?.avg_latency_s).filter(Number.isFinite);
  const high = Math.max(2, 2*Math.ceil(Math.max(...seconds)/2));
  const x = i => leftPad+(w-leftPad-rightPad)*i/points.length;
  let svg = '';
  for (let i=0;i<=2;i++) {
    const y = 92-40*i;
    svg += `<path d="M${leftPad} ${y}H${w-rightPad}" stroke="#dce6f2" stroke-dasharray="3 3"/>
      <text x="${leftPad-6}" y="${y+4}" text-anchor="end">${50*i}%</text>
      <text x="${w-rightPad+6}" y="${y+4}" fill="${colors.avg_latency_s}">${high*i/2}s</text>`;
  }
  const ticks = w<420?3:5;
  for (let i=0;i<ticks;i++) {
    const f = i/(ticks-1);
    svg += `<text x="${x(f*points.length)}" y="111" text-anchor="${i===0?'start':i===ticks-1?'end':'middle'}">${timeLabel(start+span*f)}</text>`;
  }
  let lines = '';
  for (const key of visibleMetrics) {
    const max = key==='avg_latency_s' ? high : 100;
    const values = points.map(p=>p?.[key]);
    let path='', dots='';
    values.forEach((v,i)=>{
      if (!Number.isFinite(v)) return;
      const px=x(i+.5), py=92-80*v/max;
      const first=!Number.isFinite(values[i-1]);
      path += (first?'M':'L')+px+' '+py;
      if (first || !Number.isFinite(values[i+1]))
        dots += `<circle cx="${px}" cy="${py}" r="2.4"/>`;
    });
    if (path) lines += `<g data-series="${key}" fill="${colors[key]}">
      <path d="${path}" fill="none" stroke="${colors[key]}" stroke-width="2" stroke-linejoin="round"/>${dots}</g>`;
  }
  $('curve').innerHTML = svg + (lines || '<text x="50%" y="55%" text-anchor="middle">'+
    (visibleMetrics.size?'这段时间没有可用样本':'点击上方指标显示曲线')+'</text>');
  if (pinned!=null) inspectPoint(pinned);
}
function inspectPoint(i) {
  if (!trend?.points?.length) return;
  const {points,interval,start} = trend;
  const p=points[i], t=start+interval*i;
  const x=leftPad+(plottedWidth-leftPad-rightPad)*(i+.5)/points.length;
  if (!visibleMetrics.size) return;
  $('cursor').hidden = $('tip').hidden = false;
  $('cursor').style.left = x+'px';
  $('tip').innerHTML = `${atDate(t)} ${fmtTime(t)} – ${fmtTime(t+interval)}`+
    [...visibleMetrics].map(key=>{
      const [label, unit, count] = measures[key];
      const value = p?.[key];
      const sample = p ? ' · '+p[count]+(count==='taps'?' 次':' 步') : '';
      return `<br>${label}　<b>${value==null?'无数据':value+unit}</b>${sample}`;
    }).join('');
  $('tip').style.left = Math.max(0,Math.min(plottedWidth-$('tip').offsetWidth, x>plottedWidth/2?x-$('tip').offsetWidth-8:x+8))+'px';
}
function indexAt(e) {
  const offset = e.clientX-$('plot').getBoundingClientRect().left-leftPad;
  return Math.min(59,Math.max(0,Math.floor(offset*60/(plottedWidth-leftPad-rightPad))));
}
$('plot').onpointermove = e => { if (pinned==null) inspectPoint(indexAt(e)); };
$('plot').onclick = e => {
  const i=indexAt(e);
  pinned=pinned===i?null:i;
  inspectPoint(i);
};
$('plot').onpointerleave = () => { if (pinned==null) $('cursor').hidden=$('tip').hidden=true; };
$('plot').onkeydown = e => {
  if (e.key==='Escape') { pinned=null; $('plot').onpointerleave(); }
  if (!['ArrowLeft','ArrowRight'].includes(e.key)) return;
  e.preventDefault();
  pinned = Math.max(0,Math.min(59,(pinned??59)+(e.key==='ArrowLeft'?-1:1)));
  inspectPoint(pinned);
};
new ResizeObserver(drawTrend).observe($('plot'));

function renderDocuments(state) {
  const docs = state.documents || {};
  const g = docs.guide || { content: state.guide || '', chars: (state.guide || '').length };
  const w = docs.working || { content: state.working || '', chars: (state.working || '').length };
  const p = docs.playbook || { content: state.playbook || '', chars: (state.playbook || '').length, max_chars: 16384 };
  const todos = docs.todos || [];
  const charter = docs.charter || state.charter || {};

  $('guideMeta').textContent = `${g.chars} 字符 · 更新于 ${fmtTime(g.updated_at)}`;
  $('guideBody').outerHTML = guideRawMode
    ? `<pre id="guideBody" class="rawPre">${esc(g.content || '暂无 GUIDE.md')}</pre>`
    : `<div id="guideBody" class="mdBody">${renderMarkdown(g.content)}</div>`;

  $('workingMeta').textContent = `${w.chars} 字符 · 更新于 ${fmtTime(w.updated_at)}`;
  $('workingBody').innerHTML = renderMarkdown(w.content);

  $('playbookMeta').textContent = `当前 ${p.chars} / ${p.max_chars || 16384} 字符 · 更新于 ${fmtTime(p.updated_at)}`;
  $('playbookBody').innerHTML = p.content
    ? renderMarkdown(p.content)
    : '<div class="empty">还没有攻略。点击「编辑全文」添加。</div>';
  if (!pbEditing && !pbDirty) {
    $('pbTextarea').value = p.content || '';
    updatePbCounter();
  }

  const activeTodos = todos.filter((t) => ['open', 'in_progress', 'deferred'].includes(t.status));
  $('todosMeta').textContent = `共 ${todos.length} 条记录（活跃 ${activeTodos.length} 条）`;
  if (!todos.length) {
    $('todosBody').innerHTML = '<div class="empty">暂无巡检待办</div>';
  } else {
    const statusLabels = {
      verified: '✅ 已验收',
      in_progress: '⏳ 进行中',
      open: '⭕ 待处理',
      deferred: '⏸ 已延期',
      blocked: '⛔ 受阻',
      superseded: '已归档',
    };
    $('todosBody').innerHTML = todos.map((t) => {
      const st = t.status || 'open';
      const ev = t.evidence ? `<div style="margin-top:5px;font-size:11.5px;color:#205598;">回执证据：${esc(t.evidence)}</div>` : '';
      const def = t.defer_count ? ` · 延期 ${t.defer_count}/${t.max_defers ?? 3}` : '';
      return `<div class="todoCard">
        <div class="todoHead">
          <b>[${esc(t.id)}] 优先级 P${esc(t.priority ?? 1)}${esc(def)}</b>
          <span class="statusTag ${esc(st)}">${statusLabels[st] || esc(st)}</span>
        </div>
        <div style="font-size:12.5px;">${esc(t.text || '')}</div>
        ${ev}
      </div>`;
    }).join('');
  }

  $('baseGoalBox').textContent = charter.base_goal || '（未设置启动总纲）';
}

const clockTime = new Intl.DateTimeFormat('zh-CN', {
  timeZone:'Asia/Shanghai', hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23'
});
const streamTime = new Intl.DateTimeFormat('zh-CN', {
  timeZone:'Asia/Shanghai', month:'2-digit', day:'2-digit',
  hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23'
});
function updateStreamClock() {

  const when = replay ? replay.current.timestamp * 1000 :
    liveMode === 'live' ? (latestState?.live?.updated * 1000 || Date.now()) : lastArtifactImage / 1e6;
  $('frameTime').textContent = when ? '北京时间 ' + clockTime.format(when) : '';
}
updateStreamClock();
setInterval(updateStreamClock, 1000);
function describeAction(a) {
  const args = a.arguments || {};
  const detail = formatAction({...a, arguments:args});
  const verb = gestures[a.tool]?.[0] || '操作';
  if (a.tool==='wait') return '等待 '+detail.replace('请求 ','');
  if (a.tool==='tap' && args.topic) return '点击「'+args.topic+'」';
  if (a.tool==='reload') return '重新加载画面';
  return verb+' '+detail;
}
function buildRows(state) {
  const rows = [];
  const actions = state.recent_actions || [];
  const earliest = actions.find(a=>a.timestamp)?.timestamp;
  const addAction = (a,ts,approx,seq) => {
    const outcome = a.success===false?'未执行':a.status==='completed'?'已执行':'执行中';
    rows.push({kind:'操作', ts, approx, seq, text:describeAction(a)+(outcome==='已执行'?'':' · '+outcome),
      detail:'自动操作 · System 1 · '+outcome+'\n'+JSON.stringify(a.arguments || {})});
  };
  for (const a of actions) addAction(a,a.timestamp,false,canReplay(a)?a.seq:null);
  for (const item of state.timeline || []) {
    const ts = item.logged_at || item.segment_time;
    if (item.kind === 'dynamicToolCall') {
      if (Object.hasOwn(gestures,item.tool)) {
        if (!actions.length || (ts && ts<earliest && !actions.some(a=>item.id?.endsWith(':'+a.call_id)))) {
          addAction(item,ts,!item.logged_at,null);
        }
      } else if (!['update_user_directive','write_guide','update_audit_todo'].includes(item.tool)) {
        const title = {inspect:'查看画面细节',save_compact_checkpoint:'保存交接记录',read_guide:'查阅游戏经验'};
        rows.push({kind:'系统',ts,approx:!item.logged_at,text:title[item.tool] || '调用辅助工具',
          detail:(item.tool || '')+' '+JSON.stringify(item.arguments || {})});
      }
    } else if (item.text) {
      rows.push({kind:'解说',ts,approx:!item.logged_at,text:item.text,detail:item.kind==='reasoning'?'思考摘要':'行动说明'});
    }
  }
  for (const e of state.analytics?.evolution_feed || []) {
    const audit = e.kind==='system2_audit';
    const label = {compact:'恢复压缩前的工作进度',guide_write:'更新游戏经验',playbook:'更新我的攻略',todo_receipt:'更新巡检待办'};
    rows.push({kind:audit?'巡检':'系统',ts:e.ts,text:audit?(e.detail||'已完成巡检'):(label[e.kind]||e.label),
      detail:audit?'定时巡检 · System 2 · 耗时 '+(e.latency_s??'—')+' 秒':e.detail});
  }
  return rows.sort((a,b)=>(b.ts||0)-(a.ts||0));
}
function badge(label) {
  return `<span class="type" data-kind="${esc(label)}">${esc(label)}</span>`;
}
function rowHTML(r) {
  const replayBtn = r.seq && !replay ? `<button class="link" data-replay="${Number(r.seq)}">回看</button>` : '';
  return `<div class="logRow"><time title="${r.ts?streamTime.format(r.ts*1000):''}">${r.approx?'约 ':''}${fmtTime(r.ts)}</time>
    ${badge(r.kind)}<div><details><summary>${esc(r.text)}</summary><div class="logDetail">${esc(r.detail)}</div></details></div>${replayBtn}</div>`;
}
$('right').addEventListener('click', e => {
  const btn = e.target.closest('[data-replay]');
  if (btn && !replay) playFrom(Number(btn.dataset.replay));
});
$('filters').onclick = e => {
  if (!e.target.dataset.filter) return;
  logFilter = e.target.dataset.filter;
  document.querySelectorAll('[data-filter]').forEach(b=>b.classList.toggle('active',b.dataset.filter===logFilter));
  if (latestState) renderLog(latestState);
};
function renderLog(state) {
  const sig = JSON.stringify([activeTab,logFilter,!!replay,state.recent_actions,state.timeline,state.analytics?.evolution_feed]);
  if (lastTimelineSig===sig) return;
  lastTimelineSig = sig;
  let rows = buildRows(state);
  const overview = activeTab==='trends';
  const container = $(overview?'recentLog':'timeline');
  if (overview) {
    // Keep the latest inspection visible even during a burst of taps.
    const audit = rows.find(r=>r.kind==='巡检');
    rows = rows.slice(0,3);
    if (audit && !rows.includes(audit)) rows[2] = audit;
  }
  else if (logFilter!=='全部') rows = rows.filter(r=>r.kind===logFilter);
  const opened = new Set([...container.querySelectorAll('details[open]')].map(d=>d.closest('.logRow').textContent));
  container.innerHTML = rows.map(rowHTML).join('') || '<div class="empty">暂无记录</div>';
  if (opened.size) container.querySelectorAll('.logRow').forEach(row=>{
    if (opened.has(row.textContent)) row.querySelector('details').open = true;
  });
}
function renderCommands(commands, directives) {
  const status = {active:'处理中',verified:'已完成',blocked:'受阻',cancelled:'已取消'};
  const record = d => {
    const active = d.status==='active';
    const evidence = d.evidence || (active ? d.injected_count ? '已带入 '+d.injected_count+' 次决策，尚未确认完成' : '已收到，等待处理' : '');
    const focus = d.id.startsWith('focus-');
    const text = focus ? d.text.replace(/^阶段目标：/, '') : d.text;
    return `<div class="logRow"><span class="orderTags">${badge(focus?'阶段目标':'临时指令')}${badge(status[d.status]||'未知')}</span><div>${esc(text)}
      <small>${d.updated_at?streamTime.format(d.updated_at*1000):''}　${esc(evidence)}</small></div>
      ${active?'<button class="link" data-cancel="'+esc(d.id)+'">取消</button>':''}</div>`;
  };
  const all = [...directives].reverse();
  const active = all.filter(d=>d.status==='active');
  const ended = all.filter(d=>d.status!=='active');
  const past = commands.filter(c=>['focus_goal','focus_clear','goal'].includes(c.kind)).slice(-8).reverse();
  const html = `<div class="between"><h2>进行中</h2>${active.length>1?'<button class="link" data-cancel="">全部取消</button>':''}</div>
    ${active.map(record).join('')||'<p class="muted">暂无进行中的指令</p>'}
    <h2>已结束</h2>${ended.map(record).join('')||'<p class="muted">暂无记录</p>'}
    ${past.length?'<h2>阶段目标变更</h2>'+past.map(c=>'<div class="logRow"><time>'+fmtTime(c.created_at)+'</time>'+esc(c.kind==='focus_clear'?'清除目标':c.text)+'</div>').join(''):''}`;
  if ($('commands').dataset.last !== html) {
    $('commands').innerHTML = html;
    $('commands').dataset.last = html;
  }
}
$('commands').onclick = e => {
  const id=e.target.dataset.cancel;
  if (id!==undefined && (id || confirm('取消所有进行中的临时指令？'))) cancelUserDirective(id);
};
$('checkSteps').onclick = () => {
  openTab('stream');
  document.querySelector('[data-filter="操作"]').click();
  $('pane-stream').scrollTop=0;
};
function renderWorkspace(state) {
  const directives = state.user_directives || [];
  const count = directives.filter(d=>d.status==='active').length;
  $('orderCount').hidden=!count;
  $('orderCount').textContent=String(count);
  if (activeTab==='ask') return;
  const focus = state.charter?.focus_goal || state.documents?.charter?.focus_goal;
  if (activeTab==='orders') {
    $('activeFocusText').textContent=focus || '暂未设置，按默认目标运行。';
    $('clearFocusBtn').dataset.id = directives.find(d=>d.status==='active' && d.id.startsWith('focus-'))?.id || '';
    $('clearFocusBtn').closest('section').hidden = !focus || !!$('clearFocusBtn').dataset.id;
    renderCommands(state.commands || [],directives);
  } else if (activeTab==='docs') {
    const sig = JSON.stringify(state.documents || [state.guide,state.working,state.playbook]);
    if (lastDocSignature!==sig) {
      renderDocuments(state);
      lastDocSignature=sig;
    }
  } else {
    if (activeTab==='trends') {
      const act = state.recent_actions?.at(-1);
      const title = act ? (act.status==='running'?'正在':act.success===false?'未执行 · ':'上一步 · ')+describeAction(act) : '等待操作';
      $('currentAction').textContent = lastPaused ? '已自动暂停' : state.status==='running'?title:$('status').textContent;
      $('goalSummary').textContent = focus ? '阶段目标　'+focus : count?'进行中　'+directives.find(d=>d.status==='active').text:'未设置阶段目标';
      const n = state.analytics?.unchanged_steps || 0;
      $('attention').hidden = n<3 || lastPaused===true || state.status!=='running';
      $('streak').textContent = '连续 '+n+' 步画面没变';
      renderMetrics(state);
    }
    renderLog(state);
  }
}

async function cancelUserDirective(directiveId) {
  try {
    const res = await postAction({ action: 'directive_cancel', directive_id: directiveId || '' });
    showToast(res.message || (res.ok ? '已取消' : '取消失败'), !res.ok);
    if (res.ok) await tick();
  } catch (e) { showToast('取消失败：' + e, true); }
}

function refreshLiveFrame() {
  if (liveMode !== 'live') return;
  const img = $('stream');
  const stage = $('stage');
  const empty = $('screenEmpty');
  const probe = new Image();
  probe.onload = () => {
    if (liveMode !== 'live' || liveFps > 2) return;
    img.src = probe.src;
    stage.hidden = false;
    empty.hidden = true;
  };
  probe.onerror = () => {
    if (liveMode !== 'live' || liveFps > 2) return;
    if (lastArtifactImage) {
      img.src = '/latest.png?t=' + encodeURIComponent(lastArtifactImage);
      stage.hidden = false;
      empty.hidden = true;
    }
  };
  probe.src = '/live.jpg?t=' + Date.now();
}

let mjpegActive = false;
let mjpegRetryTimer = null;

function stopMjpegStream() {
  mjpegActive = false;
  if (mjpegRetryTimer !== null) {
    clearTimeout(mjpegRetryTimer);
    mjpegRetryTimer = null;
  }
}

function startMjpegStream() {
  if (document.hidden || liveMode !== 'live') return;
  stopMjpegStream();
  const img = $('stream');
  const stage = $('stage');
  const empty = $('screenEmpty');
  mjpegActive = true;
  // Reveal the <img> immediately: browsers may skip decoding or omit onload
  // for hidden multipart/x-mixed-replace MJPEG streams.
  stage.hidden = false;
  empty.hidden = true;
  img.onload = () => {
    stage.hidden = false;
    empty.hidden = true;
  };
  img.onerror = () => {
    if (!mjpegActive || document.hidden || liveMode !== 'live') return;
    if (mjpegRetryTimer !== null) clearTimeout(mjpegRetryTimer);
    mjpegRetryTimer = setTimeout(() => {
      mjpegRetryTimer = null;
      if (mjpegActive && !document.hidden && liveMode === 'live') {
        img.src = '/stream.mjpg?t=' + Date.now();
      }
    }, 1500);
  };
  img.src = '/stream.mjpg?t=' + Date.now();
}

document.addEventListener('visibilitychange', () => {
  if (liveMode !== 'live' || liveFps <= 2) return;
  const img = $('stream');
  if (document.hidden) {
    stopMjpegStream();
    img.src = '';
  } else {
    startMjpegStream();
  }
});

function ensureLiveLoop(mode, fps) {
  const targetFps = Math.max(0.2, Number(fps) || 1.0);
  const useMjpeg = mode === 'live' && targetFps > 2;
  if (mode === liveMode && targetFps === liveFps && (useMjpeg ? mjpegActive : liveLoopTimer !== null)) return;
  liveMode = mode;
  liveFps = targetFps;
  if (liveLoopTimer !== null) {
    clearInterval(liveLoopTimer);
    liveLoopTimer = null;
  }
  stopMjpegStream();
  if (liveMode === 'live') {
    if (useMjpeg) {
      startMjpegStream();
    } else {
      refreshLiveFrame();
      liveLoopTimer = setInterval(refreshLiveFrame, Math.round(1000 / liveFps));
    }
  }
}

async function tick() {
  try {
    const state = await (await fetch('/api/state', { cache: 'no-store' })).json();
    latestState = state;
    const pad = state.run_dir?.match(/cloudphone-(m\d+)-/i)?.[1];
    $('instance').hidden = !pad;
    $('instance').textContent = pad ? '云手机 '+pad.toUpperCase() : '';
    stateKnown = !!state.status;
    renderHandoff();
    $('status').textContent = ({running:'运行中',waiting:'等待中',completed:'已完成',finished:'已结束',failed:'异常'})[state.status] || state.status;
    $('status').className = 'pill ' + state.status;
    const effortTag = state.effort_reason === 'no_change_streak'
      ? `${state.effort} (卡滞诊断)`
      : (state.effort || '');
    $('model').textContent = [state.model, effortTag].filter(Boolean).join(' · ') || 'model';
    $('decisions').textContent = `${state.decisions ?? 0} 步`;
    $('updated').textContent = '北京时间 ' + clockTime.format(Date.now());

    if (state.screen_size) {
      screenSize = state.screen_size;
      $('resolution').textContent = `${screenSize.width}×${screenSize.height}`;
    }

    if (!replay) showLive(state);
    if (!replay) latestActions = state.recent_actions || [];
    updateStreamClock();
    renderActionBar(latestActions, state);
    if (!replay) renderOverlay(latestActions);
    renderWorkspace(state);
  } catch (error) {
    stateKnown = false;
    renderHandoff();
    $('updated').textContent = '连接中断';
  }
}

function showLive(state) {
    const liveInfo = state.live || {};
    const streaming = liveInfo.mode === 'live' || liveInfo.mode === 'mjpeg';
    const mode = !streaming ? 'artifacts' : liveInfo.has_frame ? 'live'
      : liveInfo.error ? 'offline' : 'artifacts';
    // Only one source may own #stream. Starting MJPEG before the first frame
    // lets the fallback screenshot replace its URL while mjpegActive stays true.
    // The player can be replaced between polls, leaving a closed MJPEG
    // connection even though the mode and reported FPS never changed.
    if (mode === 'live' && liveInfo.stream_id !== liveStreamId) {
      liveStreamId = liveInfo.stream_id;
      stopMjpegStream();
    }
    ensureLiveLoop(mode, streaming ? liveInfo.fps || 15 : 1);
    const badge = $('liveBadge');
    if (streaming) {
      const fpsLabel = liveInfo.actual_fps ? `${liveInfo.actual_fps}/${liveInfo.fps || 15} FPS` : `${liveInfo.fps || 15} FPS`;
      badge.textContent = liveInfo.has_frame ? `LIVE ${fpsLabel}` : mode === 'offline' ? '直播中断' : 'LIVE 连接中';
      badge.className = liveInfo.has_frame ? 'pill live' : 'pill';
    } else {
      badge.textContent = '截图流';
      badge.className = 'pill';
    }

    const img = $('stream');
    const stage = $('stage');
    const empty = $('screenEmpty');
    if (mode === 'offline') {
      img.onload = img.onerror = null;
      img.removeAttribute('src');
      stage.hidden = true;
      empty.textContent = '未收到云手机画面，正在等待视频恢复。请检查是否有其他客户端接管。';
      empty.hidden = false;
    } else if (state.latest_image_mtime && state.latest_image_mtime !== lastArtifactImage) {
      lastArtifactImage = state.latest_image_mtime;
      if (mode !== 'live') {
        img.src = '/latest.png?t=' + encodeURIComponent(lastArtifactImage);
        stage.hidden = false;
        empty.hidden = true;
      }
    } else if (!state.latest_image_mtime && mode !== 'live') {
      stage.hidden = true;
      empty.hidden = false;
    }

}

// Wentian stays independent of the player, its stream and control commands.
let askSession, askTimer, askTurns = [], askBusy = false, askLoaded = false;
const sessionKey = 'wentian:' + location.pathname;
function changeSession() {
  askSession = Array.from(crypto.getRandomValues(new Uint8Array(16)),x=>x.toString(16).padStart(2,'0')).join('');
  try { sessionStorage.setItem(sessionKey,askSession); } catch {}
}
function openAsk() {
  if (askLoaded) return;
  askLoaded = true;
  try { askSession = sessionStorage.getItem(sessionKey); } catch {}
  if (!askSession) changeSession();
  queryAsk({});
}
function setAsking(busy) {
  askBusy = busy;
  $('askSend').disabled = $('askSpan').disabled = $('newChat').disabled = busy;
  $('askSend').textContent = busy ? '分析中…' : askTurns.length ? '追问' : '提问';
}
function actionText(c) {
  return Object.hasOwn(gestures,c.tool) ? gestures[c.tool][0] : '操作';
}
function drawAsk(data) {
  askTurns = data.turns || [];
  if (data.span) $('askSpan').value = String(data.span);
  $('askWelcome').hidden = !!(askTurns.length || data.pending);
  $('askMessages').innerHTML = askTurns.map((t,i)=>{
    const range = [...$('askSpan').options].find(o=>Number(o.value)===t.span)?.textContent || '';
    const links = t.clips.map((c,j)=>`<button class="citation" data-turn="${i}" data-clip="${j}">▶ ${fmtTime(c.ts)} · ${esc(actionText(c))}${c.phase==='before'?'前':'后'}</button>`).join('');
    return `<div class="question">${esc(t.question)}</div>
      <div class="answer"><div class="between"><b class="moduleName">分析结果</b><small>${range} · ${streamTime.format(t.at*1000)}</small></div>
      <p>${esc(t.answer)}</p>${links}</div>`;
  }).join('') + (data.pending ? `<div class="question">${esc(data.pending)}</div><div class="answer"><b id="askProgress"></b><p id="askDraft"></p><small>可以切换到其他标签，分析会继续。</small></div>` : '');
  $('askThread').scrollTop = $('askThread').scrollHeight;
}
async function queryAsk(payload, polling=false) {
  clearTimeout(askTimer);
  setAsking(true);
  $('askError').textContent = '';
  try {
    const response = await fetch('/api/wentian',{method:'POST', headers:{'Content-Type':'application/json','X-Wentian':'1'},
      body:JSON.stringify({session:askSession,stream:true,...payload})});
    if (response.headers.get('Content-Type')?.includes('application/x-ndjson')) {
      polling = true;
      if (payload.question) $('askInput').value = '';
      const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
      let buffer = '', finished = false;
      while (!finished) {
        const {done,value} = await reader.read();
        if (done) throw Error('连接中断，正在恢复…');
        buffer += value;
        const lines = buffer.split('\n');
        buffer = lines.pop();
        for (const line of lines) {
          const part = JSON.parse(line);
          if (part.turns) drawAsk(part);
          if (!part.pending) {
            finished = true;
            $('askError').textContent = part.error || '';
            if (part.retry && !$('askInput').value) $('askInput').value = part.retry;
            break;
          }
          $('askProgress').textContent = part.waiting ? '正在定时巡检，结束后自动分析…' :
            part.draft ? '正在回答…' : '正在查阅相关资料…';
          const thread = $('askThread');
          const bottom = thread.scrollHeight - thread.scrollTop - thread.clientHeight < 60;
          $('askDraft').textContent = part.draft || '';
          if (bottom) thread.scrollTop = thread.scrollHeight;
        }
      }
      setAsking(false);
      return;
    }
    const data = await response.json();
    if (!response.ok) throw Error(data.error || '请求失败');
    if (payload.reset) changeSession();
    if (payload.question || payload.reset) $('askInput').value='';
    if (!polling || !data.pending) drawAsk(data);
    if (data.error) {
      $('askError').textContent = data.error;
      if (!$('askInput').value) $('askInput').value = data.retry || '';
    }
    if (data.pending) {
      $('askProgress').textContent = data.waiting ? '正在定时巡检，结束后自动分析…' : '正在查阅相关资料…';
      askTimer = setTimeout(()=>queryAsk({},true),1800);
      return;
    }
  } catch (err) {
    $('askError').textContent = '运行分析暂不可用。'+err.message;
    if (polling) {
      askTimer = setTimeout(()=>queryAsk({},true),5000);
      return;
    }
  }
  setAsking(false);
}
$('askWelcome').onclick = e=>{
  if (e.target.tagName==='BUTTON') {
    $('askInput').value = e.target.textContent;
    $('askInput').focus();
  }
};
$('newChat').onclick = ()=>queryAsk({reset:true});
$('askForm').onsubmit = e=>{
  e.preventDefault();
  const question = $('askInput').value.trim();
  if (!question || askBusy) return;
  queryAsk({question,span:Number($('askSpan').value)});
};
$('askInput').onkeydown = e=>{
  if (e.key==='Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    $('askForm').requestSubmit();
  }
};
let proofTurn, proofIndex, proofTimer;
function showProof(i, side, play=false) {
  clearTimeout(proofTimer);
  const clips = askTurns[proofTurn].clips;
  const clip = clips[i];
  if (!clip) return;
  proofIndex = i;
  side = side || clip.phase;
  $('proofTitle').textContent = streamTime.format(clip.ts*1000)+' · '+actionText(clip)+' · 北京时间';
  $('proofPrev').disabled = !i;
  $('proofNext').disabled = i===clips.length-1;
  $('proofBefore').disabled = !clip.pair.before;
  $('proofAfter').disabled = !clip.pair.after;
  $('proofPlay').disabled = !clip.pair.before || !clip.pair.after;
  $('proofBefore').classList.toggle('active',side==='before');
  $('proofAfter').classList.toggle('active',side==='after');
  const img = $('proofImage');
  img.hidden = true;
  $('proofInfo').textContent = '读取画面…';
  img.onload = ()=>{
    img.hidden = false;
    $('proofInfo').textContent = '证据 '+(i+1)+' / '+clips.length+' · '+(side==='before'?'操作前':'操作后');
    if (play && $('evidence').open) proofTimer = setTimeout(()=>showProof(i,'after'),1200);
  };
  img.onerror = ()=>{ $('proofInfo').textContent='画面已过期或不可用'; };
  img.src = '/api/wentian/frame/'+clip.pair[side];
  if (!$('evidence').open) $('evidence').showModal();
}
$('askMessages').onclick = e=>{
  const btn = e.target.closest('button[data-turn]');
  if (!btn) return;
  proofTurn = +btn.dataset.turn;
  showProof(+btn.dataset.clip);
};
$('proofPrev').onclick = ()=>showProof(proofIndex-1);
$('proofNext').onclick = ()=>showProof(proofIndex+1);
$('proofBefore').onclick = ()=>showProof(proofIndex,'before');
$('proofAfter').onclick = ()=>showProof(proofIndex,'after');
$('proofPlay').onclick = ()=>showProof(proofIndex,'before',true);
$('evidence').onclose = ()=>{ clearTimeout(proofTimer); $('proofImage').removeAttribute('src'); };
tick();
setInterval(tick, 1000);
</script>
</body>
</html>
'''


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--control-dir", type=Path)
    parser.add_argument("--cdp-url", default="http://127.0.0.1:9222")
    parser.add_argument("--fps", type=float, default=15.0)
    parser.add_argument("--jpeg-quality", type=int, default=62)
    parser.add_argument("--capture-selector", default="video")
    parser.add_argument("--capture-target", choices=("element", "page"), default="element")
    parser.add_argument("--page-url-match", default=os.getenv("VISTA_PAGE_URL_MATCH", ""))
    parser.add_argument("--pad-name", default=os.getenv("VISTA_REDFINGER_PAD_NAME", ""))
    parser.add_argument(
        "--capture-mode",
        choices=("live", "artifacts", "mjpeg"),
        default="live",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--auth-user",
        default=os.getenv("VISTA_LIVE_AUTH_USER", "vista"),
        help="Basic Auth username (default: vista or VISTA_LIVE_AUTH_USER)",
    )
    parser.add_argument(
        "--auth-password",
        default=os.getenv("VISTA_LIVE_AUTH_PASSWORD", ""),
        help="Basic Auth password (default: VISTA_LIVE_AUTH_PASSWORD; empty disables auth)",
    )
    args = parser.parse_args()
    if args.auth_password and (not args.auth_user or ":" in args.auth_user):
        parser.error("Basic Auth requires a nonempty username without ':'")
    control_dir = args.control_dir or (args.run_dir / "control")
    state = RunState(args.run_dir, control_dir)
    live = (
        LiveCapture(
            args.cdp_url,
            fps=args.fps,
            quality=args.jpeg_quality,
            capture_selector=args.capture_selector,
            capture_target=args.capture_target,
            page_url_match=args.page_url_match,
        )
        if args.capture_mode in {"live", "mjpeg"}
        else None
    )
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    Handler.state = state
    Handler.live = live
    Handler.capture_mode = args.capture_mode
    Handler.auth_user = args.auth_user.encode("utf-8")
    Handler.auth_password = args.auth_password.encode("utf-8")
    monitor = None
    pad_id = args.page_url_match.removeprefix("padId=")
    if live and args.pad_name.lower() == "m3" and args.page_url_match.startswith("padId=") and pad_id.isdigit():
        monitor = TakeoverMonitor(control_dir, pad_id, confirm_stream=live.confirm_stream)
        Handler.monitor = monitor
        threading.Thread(target=monitor.run, args=(args.cdp_url,), daemon=True).start()
    print(
        f"VISTA Live Console running on http://{args.host}:{args.port} "
        f"(mode={args.capture_mode}, fps={args.fps}) for {args.run_dir}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 0
    finally:
        if monitor:
            monitor.stopped.set()
        if live is not None:
            live.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
