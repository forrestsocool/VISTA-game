"""Run one browser cloud-phone game through the shared VISTA backend."""

from __future__ import annotations

import importlib.metadata
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

from vista.backends.preflight import source_fingerprint
from vista.backends.session import BackendSession
from vista.core.artifacts import ArtifactStore
from vista.core.contracts import ObservationBundle
from vista.core.json import canonical
from vista.core.profiles import Phase
from vista.core.runtime import BudgetExhausted, TaskRuntime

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
from .profiles import REVISION, make_experiment, make_profile
from .session import SCREEN_PROMPT, CloudPhoneSession


def play_loop(
    session: CloudPhoneSession,
    runtime: TaskRuntime,
    backend: BackendSession,
) -> None:
    """Drive one action at a time and redirect non-action final responses."""

    started = False
    delivered: ObservationBundle | None = None
    redirect = ""
    try:
        while not session.finished and not runtime.terminal:
            phase = Phase.STEP if started else Phase.INITIAL
            observation = (
                ObservationBundle()
                if phase == Phase.STEP and delivered == session.current
                else session.current
            )
            blocks: tuple[str | ObservationBundle, ...] = ()
            if redirect and observation.observations:
                blocks = (SCREEN_PROMPT, observation)
            if redirect:
                blocks = (redirect + "\n", *blocks)
            task_input = runtime.prepare_input(
                phase,
                observation=observation,
                public_text=redirect,
                blocks=blocks,
            )
            before = session.decisions
            result = backend.run(task_input)
            started = True
            delivered = session.current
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
            session = CloudPhoneSession(
                browser,
                game_id=game_id,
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
            backend=backend,
            max_decisions=max_decisions,
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            input_mode=input_mode,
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
        play_loop(session, runtime, backend_session)
        result = session.result()
        error = runtime.failure
    except Exception:
        error = "run_exception"
        artifacts.record("private_failure", {"traceback": traceback.format_exc()})
        if session is not None:
            result = session.result()
    finally:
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
