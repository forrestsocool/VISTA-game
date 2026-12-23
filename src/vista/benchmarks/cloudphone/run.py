"""Run one browser cloud-phone game through the shared VISTA backend."""

from __future__ import annotations

import importlib.metadata
import json
import os
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

from vista.backends.preflight import source_fingerprint
from vista.backends.session import BackendSession
from vista.core.artifacts import ArtifactStore
from vista.core.audit_todos import AuditTodoLedger, active_todos, focus_todo, format_active_todos
from vista.core.contracts import ObservationBundle
from vista.core.json import canonical
from vista.core.playbook import parse_playbook_command, playbook_prompt
from vista.core.profiles import Phase
from vista.core.runtime import BudgetExhausted, TaskRuntime
from vista.core.user_directives import UserDirectiveLedger, format_user_directives

from .auditor import parse_focus_goal_text
from .liveness import auto_handoff, handoff, set_paused
from .environment import (
    DEFAULT_FRAME_INTERVAL_MS,
    DEFAULT_MAX_DECISIONS,
    DEFAULT_SETTLE_MS,
    DEFAULT_TIMEOUT_MS,
    DEFAULT_VIEWPORT,
    PROTOCOL,
    CloudPhoneBrowser,
    redact_url,
)
from .layouts import LAYOUTS
from .profiles import REVISION, make_experiment, make_profile
from .session import SCREEN_PROMPT, CloudPhoneSession
from .survival_monitor import Monitor
from .escape import Escape

_DEFAULT_TODO_REMIND_INTERVAL = 6
_WAIT_REMINDER_THRESHOLD = 3


def _todo_remind_interval() -> int:
    try:
        value = int(os.getenv("VISTA_TODO_REMIND_INTERVAL", ""))
    except ValueError:
        return _DEFAULT_TODO_REMIND_INTERVAL
    return value if value > 0 else _DEFAULT_TODO_REMIND_INTERVAL


def _unseen_controls(control_dir: Path, seen: set[str]) -> list[tuple[str, dict[str, Any]]]:
    path = control_dir / "inbox.jsonl"
    if not path.is_file():
        return []
    pending: list[tuple[str, dict[str, Any]]] = []
    try:
        with path.open("r", encoding="utf-8") as stream:
            for index, line in enumerate(stream):
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                key = str(record.get("id") or f"{path}:{index}")
                if key in seen:
                    continue
                pending.append((key, record))
    except OSError:
        return []
    return pending


def _pending_controls(control_dir: Path, seen: set[str]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for key, record in _unseen_controls(control_dir, seen):
        seen.add(key)
        records.append(record)
    return records


def _handoff(game_id: str) -> str:
    previous = Path(os.getenv("VISTA_PREVIOUS_RUN", ""))
    if not game_id.startswith("redfinger-") or not previous.name.startswith(
        f"cloudphone-{game_id.removeprefix('redfinger-')}-"
    ):
        return ""
    ledger = AuditTodoLedger(previous / "run/artifacts")
    try:
        if time.time() - ledger.path.stat().st_mtime > 3 * 3600:
            return ""
        pending = active_todos(ledger.read())
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    if not pending:
        return ""
    return (
        "Previous session hints only. Recheck current time, eligibility and balances. "
        "Old actions, event IDs and spending permissions do not carry over. "
        "Resume only if still relevant and safe.\n"
        + "\n".join(t["text"][:350] for t in pending[:3] if not t.get("after"))
    )


def play_loop(
    session: CloudPhoneSession,
    runtime: TaskRuntime,
    backend: BackendSession,
    *,
    control_dir: Path | None = None,
) -> None:
    """Drive one action at a time and redirect non-action final responses."""

    turns = 0
    delivered: ObservationBundle | None = None
    redirect = _handoff(session.game_id)
    seen_controls: set[str] = set()
    audit_controls: dict[str, tuple[str, float | None]] = {}
    ledger = runtime.context.audit_todos
    playbook = runtime.context.playbook
    directive_ledger: UserDirectiveLedger | None = None
    if control_dir is not None:
        directive_ledger = runtime.context.user_directives or UserDirectiveLedger(control_dir)
        runtime.context.user_directives = directive_ledger
        previous_run = os.getenv("VISTA_PREVIOUS_RUN", "").strip()
        if previous_run:
            try:
                directive_ledger.carry_over_from(Path(previous_run) / "control")
            except (OSError, TimeoutError):
                pass
    remind_interval = _todo_remind_interval()
    last_todo_check = 0
    next_schedule_check = 0
    wait_streak = 0
    remind_after_wait = False
    retry_user_directive = False
    step_started = time.monotonic()
    try:
        while not session.finished and not runtime.terminal:
            if control_dir is not None and control_dir.is_dir():
                while handoff(control_dir).startswith("paused"):
                    time.sleep(0.25)
                    step_started = time.monotonic()
            control_redirects: list[str] = []
            user_cancelled = False
            recall_sources: list[str] = []
            playbook_redirect = ""
            fresh_user_directive = False
            if control_dir is not None:
                stop_requested = False
                for key, control in _unseen_controls(control_dir, seen_controls):
                    kind = str(control.get("kind") or "").strip().lower()
                    text = str(control.get("text", "")).strip()
                    source = str(control.get("source") or "").strip().lower()
                    if kind == "instruction" and control.get("ledger_managed"):
                        # The UI has already committed this order. Never recreate it
                        # from a notification after cancellation or history expiry.
                        seen_controls.add(key)
                        runtime.artifacts.record("user_control", control)
                        fresh_user_directive = True
                        continue
                    if kind == "strategic_audit":
                        seen_controls.add(key)
                        runtime.artifacts.record("user_control", control)
                        if text:
                            audit_controls[str(control.get("id", ""))] = (text, control.get("closed_at"))
                        continue
                    if kind == "directive_cancel":
                        if directive_ledger is not None:
                            try:
                                user_cancelled = True
                                directive_ledger.cancel(
                                    control.get("directive_id"),
                                    reason=text or "Cancelled by user",
                                )
                            except (OSError, TimeoutError):
                                continue
                        seen_controls.add(key)
                        runtime.artifacts.record("user_control", control)
                        continue
                    if kind == "playbook":
                        try:
                            raw_op = control.get("operation")
                            if raw_op in {"append", "replace", "clear"}:
                                command = (
                                    raw_op,
                                    "" if raw_op == "clear" else str(control.get("content", "")).strip(),
                                )
                            else:
                                command = parse_playbook_command(text)
                            if command is None or playbook is None:
                                raise ValueError("Invalid Playbook control.")
                            content = playbook.update(*command)
                        except (OSError, ValueError) as exc:
                            seen_controls.add(key)
                            runtime.artifacts.record("user_control", control)
                            runtime.artifacts.record(
                                "playbook_update_failed",
                                {"control_id": control.get("id"), "error": str(exc), "ts": round(time.time(), 3)},
                            )
                            continue
                        seen_controls.add(key)
                        runtime.artifacts.record("user_control", control)
                        runtime.artifacts.record(
                            "playbook_updated",
                            {
                                "control_id": control.get("id"),
                                "operation": command[0],
                                "chars": len(content),
                                "ts": round(time.time(), 3),
                            },
                        )
                        playbook_redirect = (
                            playbook_prompt(content)
                            if content
                            else (
                                "The human cleared PLAYBOOK.md. Discard earlier playbook "
                                "reference tips and continue under the top-level goal and verified live UI."
                            )
                        )
                        continue
                    # Legacy stage commands also use the one completion ledger.
                    focus = parse_focus_goal_text(text)
                    if kind == "focus_goal":
                        focus = (False, str(control.get("focus") or text).strip())
                    elif kind == "focus_clear":
                        focus = (True, "")
                    if focus is not None and directive_ledger is not None:
                        clear, value = focus
                        try:
                            if clear:
                                for item in directive_ledger.active():
                                    if item["id"].startswith("focus-") and (
                                        not control.get("created_at") or item["created_at"] <= control["created_at"]
                                    ):
                                        directive_ledger.cancel(item["id"], reason="用户清除阶段目标")
                                        user_cancelled = True
                            elif value:
                                directive_ledger.add(
                                    "阶段目标：" + value, directive_id="focus-" + key,
                                    created_at=control.get("created_at"),
                                )
                                fresh_user_directive = True
                        except (OSError, TimeoutError):
                            continue
                        seen_controls.add(key)
                        runtime.artifacts.record("user_control", control)
                        continue
                    if kind == "stop":
                        seen_controls.add(key)
                        runtime.artifacts.record("user_control", control)
                        stop_requested = True
                        break
                    if not text:
                        seen_controls.add(key)
                        continue
                    lower = text.lower()
                    if lower == "/goal":
                        seen_controls.add(key)
                        continue
                    if lower == "/stop":
                        seen_controls.add(key)
                        runtime.artifacts.record("user_control", control)
                        stop_requested = True
                        break
                    else:
                        message = text[10:].strip() if lower.startswith("/instruct ") else text
                        if message and source != "system2_auditor" and directive_ledger is not None:
                            try:
                                directive_ledger.add(
                                    message,
                                    directive_id=str(control.get("id") or "").strip() or None,
                                    created_at=control.get("created_at"),
                                )
                                fresh_user_directive = True
                            except (OSError, TimeoutError):
                                continue
                        elif message:
                            control_redirects.append(message)
                            recall_sources.append(message)
                        seen_controls.add(key)
                        runtime.artifacts.record("user_control", control)
                if stop_requested:
                    session.finished = True
                    runtime.stop("user_stop")
                    break
            active_directive_items = directive_ledger.active() if directive_ledger is not None else []
            active_directive_ids = [item["id"] for item in active_directive_items]
            inject_directive_exclusive = bool(
                active_directive_items
                and (fresh_user_directive or retry_user_directive or not turns)
            )
            if inject_directive_exclusive:
                control_redirects.insert(0, format_user_directives(active_directive_items))
            elif user_cancelled and not active_directive_items and turns:
                control_redirects.append("The human cancelled the prior order. Resume the base goal.")
            if not turns and ledger is not None and (memory := getattr(runtime.context, "game_memory", None)):
                memory.agenda.reconcile(ledger, promote=True)
            periodic_due = bool(remind_after_wait or turns - last_todo_check >= remind_interval)
            if not control_redirects and (
                audit_controls
                or not turns
                or periodic_due
            ):
                items = ledger.read() if ledger is not None else []
                if audit_controls:
                    active = active_todos(items)
                    text = ""
                    if active:
                        text, _ = audit_controls.get(active[0]["audit_id"], ("", None))
                    else:
                        note, closed_at = next(reversed(audit_controls.values()))
                        if not items or closed_at == max(t["updated_at"] for t in items):
                            text = note
                    if text:
                        cleaned_audit = text.removeprefix("/instruct ")
                        control_redirects.append(cleaned_audit)
                        recall_sources.append(cleaned_audit)
                    audit_controls.clear()
                if not control_redirects and (focus := focus_todo(items)):
                    # Recovery includes the full queue. Keep ordinary reminders narrow.
                    todo_text = format_active_todos([focus] if turns else items, reminder=bool(turns))
                    control_redirects.append(todo_text)
                    recall_sources.append(todo_text)
                if active_directive_items and periodic_due:
                    control_redirects.insert(0, format_user_directives(active_directive_items))
                last_todo_check = turns
                remind_after_wait = False
            if (not control_redirects and not active_directive_items
                    and turns >= next_schedule_check
                    and (memory := getattr(runtime.context, "game_memory", None))):
                next_schedule_check = turns + 12
                try:
                    if due := memory.agenda.reminder():
                        control_redirects.append(due)
                        recall_sources.append(due)
                except OSError:
                    pass  # A busy archive must not terminate the current action loop.
            # Only recall historical notes for autonomous audit/schedule reminders,
            # never for fresh human directives (avoids stale negative warnings overriding human intent).
            if recall_sources and getattr(runtime.context, "game_memory", None):
                if history := runtime.context.recall("\n".join(recall_sources)):
                    control_redirects.append(history)
            injected_directives_this_turn = bool(
                active_directive_items
                and (inject_directive_exclusive or (periodic_due and not audit_controls))
            )
            if not turns and not playbook_redirect and playbook is not None:
                if content := playbook.read():
                    playbook_redirect = playbook_prompt(content)
            if playbook_redirect:
                control_redirects.insert(0, playbook_redirect)
            if not turns and (memory := getattr(runtime.context, "game_memory", None)):
                control_redirects.append(memory.hot(runtime.context.guide_path.read_text(encoding="utf-8")))
            if session.action_warning:
                control_redirects.append(session.action_warning)
                session.action_warning = ""
            if control_redirects:
                if redirect:
                    control_redirects.append(redirect)
                redirect = "\n".join(control_redirects)
            phase = Phase.STEP if turns else Phase.INITIAL
            observation = (
                ObservationBundle()
                if phase == Phase.STEP and delivered == session.current
                else session.current
            )
            if redirect and not observation.observations and session.current.observations:
                observation = session.current
            blocks: tuple[str | ObservationBundle, ...] = ()
            if redirect and observation.observations:
                blocks = (SCREEN_PROMPT, observation)
            if redirect:
                blocks = (redirect + "\n", *blocks)
            delivered_this_turn = session.current
            before = session.decisions
            task_input = runtime.prepare_input(
                phase,
                observation=observation,
                public_text=redirect,
                blocks=blocks,
            )
            result = backend.run(task_input)
            if injected_directives_this_turn:
                if directive_ledger is not None and result.returncode == 0 and session.decisions > before:
                    try:
                        directive_ledger.mark_injected(active_directive_ids)
                    except (OSError, TimeoutError):
                        pass
                    retry_user_directive = False
                else:
                    retry_user_directive = True
            else:
                retry_user_directive = False
            if session.decisions > before:
                for entry in session.private[before + 1 : session.decisions + 1]:
                    action_name = entry["action"]["name"]
                    wait_streak = wait_streak + 1 if action_name == "wait" else 0
                    if wait_streak == _WAIT_REMINDER_THRESHOLD:
                        remind_after_wait = True
                    if wait_streak and wait_streak % 5 == 0:
                        session.action_warning += (
                            " Check the latest task counter, rewards and new badges against prior frames. "
                            "Keep productive auto combat running. If progress stopped, inspect and recover."
                        )
                now = time.monotonic()
                runtime.artifacts.record(
                    "cloudphone_step",
                    {
                        "decision": session.decisions,
                        "latency_s": now - step_started,
                        "changed": session.last_action_changed,
                        "skipped": session.private[-1]["state"].get("skipped"),
                        "hud": session.hud,
                        "progress_alert": session.private[-1]["state"].get("progress_alert"),
                        "ts": round(time.time(), 3),
                        "viewport": session.private[-1]["state"].get("viewport"),
                        "capture_box": session.private[-1]["state"].get("capture_box"),
                        "geometry": session.private[-1]["state"].get("geometry"),
                    },
                )
                step_started = now
            if session.no_change_streak >= 2:
                # Keep effort pinned to "low": switching to "high" busts provider prompt cache
                # (19x higher uncached input tokens) without improving reasoning depth.
                runtime.artifacts.record(
                    "reasoning_effort_changed",
                    {
                        "effort": "low",
                        "reason": "no_change_streak",
                        "streak": session.no_change_streak,
                    },
                )
            elif session.decisions > before:
                backend.set_reasoning_effort("low")
                runtime.artifacts.record(
                    "reasoning_effort_changed",
                    {"effort": "low", "reason": "simple_action"},
                )
            turns += 1
            delivered = delivered_this_turn
            failed = runtime.terminal or result.returncode != 0 or runtime.failure
            redirect = ""
            if not failed and session.decisions == before:
                reply = runtime.submit(result.final_message)
                if not runtime.terminal:
                    redirect = reply.text
            if failed:
                return
    except BudgetExhausted:
        return


def run_task(
    *,
    directory: Path,
    backend: str,
    model: str,
    effort: str,
    backend_factory: Callable[[TaskRuntime, Path], BackendSession],
    game_id: str,
    goal: str,
    url: str | None,
    cdp_url: str | None = None,
    headless: bool = True,
    viewport_width: int = DEFAULT_VIEWPORT[0],
    viewport_height: int = DEFAULT_VIEWPORT[1],
    device_scale_factor: float = 1.0,
    mobile: bool = True,
    input_mode: str = "touch",
    capture_mode: str = "auto",
    capture_selector: str | None = None,
    settle_ms: int = DEFAULT_SETTLE_MS,
    login_wait_ms: int = 0,
    frame_count: int = 1,
    frame_interval_ms: int = DEFAULT_FRAME_INTERVAL_MS,
    done_selector: str | None = None,
    score_selector: str | None = None,
    storage_state: Path | None = None,
    user_data_dir: Path | None = None,
    ignore_https_errors: bool = False,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    max_decisions: int = DEFAULT_MAX_DECISIONS,
    backend_segments: int | None = None,
    tool_calls: int | None = None,
    transport_provenance: dict[str, Any] | None = None,
    browser_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    root = directory.resolve()
    artifacts = ArtifactStore(root)
    artifacts.manifest(
        {
            "benchmark": "Browser Cloud Phone",
            "protocol": PROTOCOL,
            "benchmark_revision": REVISION,
            "game_id": game_id,
            "goal": goal,
            "url": redact_url(url),
            "cdp_url": redact_url(cdp_url),
            "backend": backend,
            "model": model,
            "effort": effort,
            "headless": headless,
            "viewport": {"width": viewport_width, "height": viewport_height},
            "device_scale_factor": device_scale_factor,
            "mobile": mobile,
            "input_mode": input_mode,
            "capture_mode": capture_mode,
            "capture_selector": capture_selector,
            "settle_ms": settle_ms,
            "login_wait_ms": login_wait_ms,
            "frame_count": frame_count,
            "frame_interval_ms": frame_interval_ms,
            "done_selector": done_selector,
            "score_selector": score_selector,
            "storage_state": str(storage_state) if storage_state else None,
            "user_data_dir": str(user_data_dir) if user_data_dir else None,
            "ignore_https_errors": ignore_https_errors,
            "timeout_ms": timeout_ms,
            "max_decisions": max_decisions,
            "transport": transport_provenance
            or {"validation": "caller-supplied-backend"},
            "source_files": source_fingerprint(),
            "dependencies": {
                name: importlib.metadata.version(name)
                for name in ("playwright", "Pillow")
            },
        }
    )

    browser = None
    session = None
    runtime = None
    backend_session = None
    error = None
    result: dict[str, Any] = {}
    started = time.monotonic()
    try:
        browser_class = browser_factory or CloudPhoneBrowser
        browser = browser_class(
            url=url,
            headless=headless,
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            device_scale_factor=device_scale_factor,
            mobile=mobile,
            input_mode=input_mode,
            capture_mode=capture_mode,
            capture_selector=capture_selector,
            settle_ms=settle_ms,
            login_wait_ms=login_wait_ms,
            frame_count=frame_count,
            frame_interval_ms=frame_interval_ms,
            done_selector=done_selector,
            score_selector=score_selector,
            storage_state=storage_state,
            user_data_dir=user_data_dir,
            cdp_url=cdp_url,
            ignore_https_errors=ignore_https_errors,
            timeout_ms=timeout_ms,
        )
        try:
            mode = os.getenv("VISTA_SURVIVAL", "off")
            monitor = None
            if mode in ("guard", "shadow"):
                directory = Path(os.getenv("VISTA_MEMORY_DIR") or root.parent)
                monitor = Monitor(mode, directory, root.parent)
                route = os.getenv("VISTA_FREE_ESCAPE")
                if monitor.active and route:
                    try:
                        monitor.escape = Escape.load(Path(route), game_id, directory.name)
                    except (OSError, TypeError, ValueError, KeyError):
                        monitor.write(origin="config", result="auto escape disabled: invalid route")
            session = CloudPhoneSession(
                browser,
                survival=monitor,
                game_id=game_id,
                layout=LAYOUTS[os.getenv("VISTA_HUD_LAYOUT", "")],
                goal=goal,
                max_decisions=max_decisions,
                url=url,
                viewport=(viewport_width, viewport_height),
                input_mode=input_mode,
                capture_mode=capture_mode,
            )
        except BaseException:
            browser.close()
            browser = None
            raise
        profile = make_profile(
            goal=goal,
            survival=bool(monitor and monitor.active),
            backend=backend,
            max_decisions=max_decisions,
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            input_mode=input_mode,
            allow_reload=session.allow_reload,
        )
        experiment = make_experiment(
            profile,
            backend=backend,
            model=model,
            effort=effort,
            url=url,
            game_id=game_id,
            goal=goal,
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            input_mode=input_mode,
            capture_mode=capture_mode,
            capture_selector=capture_selector,
            max_decisions=max_decisions,
            settle_ms=settle_ms,
            login_wait_ms=login_wait_ms,
            timeout_ms=timeout_ms,
            done_selector=done_selector,
            score_selector=score_selector,
            backend_segments=backend_segments,
            tool_calls=tool_calls,
        )
        runtime = TaskRuntime(session, experiment, artifact_dir=root / "artifacts")
        backend_session = backend_factory(runtime, root / "transport")
        control_dir = root.parent / "control"
        control_dir.mkdir(parents=True, exist_ok=True)
        previous = os.getenv("VISTA_PREVIOUS_RUN")
        prior = auto_handoff(Path(previous) / "control") if previous else ""
        if prior.startswith("paused"):
            set_paused(control_dir, True, expected="")
        session.control_dir = control_dir
        if isinstance(browser, CloudPhoneBrowser):
            def input_allowed():
                current = handoff(control_dir)
                return not current.startswith("paused") and current == session._handoff_token

            browser.input_allowed = input_allowed
        if monitor:
            monitor.current_event = lambda: runtime.context.current_event
            session.start_survival()
        play_loop(session, runtime, backend_session, control_dir=control_dir)
        result = session.result()
        error = runtime.failure
    except Exception:
        error = "run_exception"
        artifacts.record("private_failure", {"traceback": traceback.format_exc()})
        if session is not None:
            result = session.result()
    finally:
        if backend_session is not None:
            try:
                backend_session.close()
            except Exception:
                pass
        if runtime is not None:
            try:
                runtime.close()
            except Exception:
                error = "cleanup_failure"
                artifacts.record(
                    "private_failure", {"traceback": traceback.format_exc()}
                )
        elif session is not None:
            try:
                session.close()
            except Exception:
                error = "cleanup_failure"
                artifacts.record(
                    "private_failure", {"traceback": traceback.format_exc()}
                )
        elif browser is not None:
            try:
                browser.close()
            except Exception:
                error = "cleanup_failure"
                artifacts.record(
                    "private_failure", {"traceback": traceback.format_exc()}
                )

    for key in (
        "game_id",
        "goal",
        "decisions",
        "finished",
        "ended_by_completion",
        "score_text",
        "final_url",
        "title",
        "capture",
        "input_mode",
        "capture_mode",
        "browser_errors",
    ):
        result.setdefault(key, None)
    completed = bool(result.get("finished")) and error is None
    result.update(
        {
            "benchmark_revision": REVISION,
            "protocol": PROTOCOL,
            "backend": backend,
            "model": model,
            "effort": effort,
            "url": redact_url(url),
            "cdp_url": redact_url(cdp_url),
            "max_decisions": max_decisions,
            "completed": completed,
            "error": error,
            "usage": runtime.usage if runtime is not None else {},
            "checkpoints": runtime.context.checkpoints if runtime is not None else 0,
            "backend_usage": backend_session.usage_reports
            if backend_session is not None
            else [],
            "elapsed_seconds": time.monotonic() - started,
        }
    )
    path = root / "result.json"
    path.write_text(canonical(result) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return result
