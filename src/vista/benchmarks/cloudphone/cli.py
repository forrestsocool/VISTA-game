"""Plan or run a browser-hosted cloud-phone game with VISTA."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from vista.backends.launch import (
    add_backend_arguments,
    prepare_backend,
    transport_for,
    validate_backend_arguments,
)
from vista.backends.preflight import check_transport

from .environment import (
    DEFAULT_FRAME_INTERVAL_MS,
    DEFAULT_MAX_DECISIONS,
    DEFAULT_SETTLE_MS,
    DEFAULT_TIMEOUT_MS,
    DEFAULT_VIEWPORT,
    MAX_FRAMES_PER_DECISION,
    redact_url,
)
from .profiles import action_specs, make_experiment, make_profile
from .run import run_task


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("command", choices=("plan", "run"))
    root.add_argument(
        "--url",
        help="Cloud-phone web-client URL. Required unless --cdp-url is supplied.",
    )
    root.add_argument(
        "--cdp-url",
        help="Attach to an existing Chromium over CDP instead of launching one.",
    )
    root.add_argument(
        "--game-id",
        default="cloudphone",
        help="Stable identifier written to the run manifest (default: cloudphone).",
    )
    root.add_argument(
        "--goal",
        default="Play the cloud-phone game shown in the browser and make progress.",
        help="Natural-language objective for the agent.",
    )
    root.add_argument(
        "--max-decisions",
        type=int,
        default=DEFAULT_MAX_DECISIONS,
        help="Maximum browser actions in this run; 0 means unlimited.",
    )
    root.add_argument(
        "--viewport-width",
        type=int,
        default=DEFAULT_VIEWPORT[0],
        help="Browser viewport width in CSS pixels.",
    )
    root.add_argument(
        "--viewport-height",
        type=int,
        default=DEFAULT_VIEWPORT[1],
        help="Browser viewport height in CSS pixels.",
    )
    root.add_argument(
        "--device-scale-factor",
        type=float,
        default=1.0,
        help="Browser device scale factor; coordinates remain screenshot pixels.",
    )
    root.add_argument(
        "--desktop",
        action="store_false",
        dest="mobile",
        help="Disable mobile emulation (mobile is the default).",
    )
    root.add_argument(
        "--input-mode",
        choices=("touch", "mouse"),
        default="touch",
        help="Send touch gestures or mouse gestures (default: touch).",
    )
    root.add_argument(
        "--capture-mode",
        choices=("auto", "page", "element"),
        default="auto",
        help="Capture the page, a selected element, or auto-detect canvas/video.",
    )
    root.add_argument(
        "--capture-selector",
        help="CSS selector for the cloud-phone canvas/video/container.",
    )
    root.add_argument(
        "--settle-ms",
        type=int,
        default=DEFAULT_SETTLE_MS,
        help="Wait after page load/actions before capturing.",
    )
    root.add_argument(
        "--login-wait-ms",
        type=int,
        default=0,
        help="Pause after navigation so you can log in/start the cloud device.",
    )
    root.add_argument(
        "--frame-count",
        type=int,
        default=1,
        help=f"Frames captured after each action (1..{MAX_FRAMES_PER_DECISION}).",
    )
    root.add_argument(
        "--frame-interval-ms",
        type=int,
        default=DEFAULT_FRAME_INTERVAL_MS,
        help="Delay between captured frames.",
    )
    root.add_argument(
        "--done-selector",
        help="Optional CSS selector whose visibility marks task completion.",
    )
    root.add_argument(
        "--score-selector",
        help="Optional CSS selector whose text is stored as a host-side score.",
    )
    root.add_argument(
        "--storage-state",
        type=Path,
        help="Playwright storage-state JSON for authenticated sessions.",
    )
    root.add_argument(
        "--user-data-dir",
        type=Path,
        help="Persistent Chromium profile directory, useful for cloud-phone login.",
    )
    root.add_argument(
        "--ignore-https-errors",
        action="store_true",
        help="Ignore certificate errors for a private cloud-phone endpoint.",
    )
    root.add_argument(
        "--timeout-ms",
        type=int,
        default=DEFAULT_TIMEOUT_MS,
        help="Navigation and locator timeout in milliseconds.",
    )
    root.add_argument("--headed", action="store_true", help="Show the browser window.")
    root.add_argument("--output", type=Path, help="New output directory for a run.")
    add_backend_arguments(root, backends=("codex", "claude"))
    root.add_argument("--model")
    root.add_argument("--effort")
    root.add_argument("--backend-segments", type=int)
    root.add_argument("--tool-calls", type=int)
    return root


def _validate(cli: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if not args.url and not args.cdp_url:
        cli.error("--url or --cdp-url is required")
    if args.url and not args.url.startswith(("http://", "https://")):
        cli.error("--url must use http:// or https://")
    if args.cdp_url and not args.cdp_url.startswith(
        ("http://", "https://", "ws://", "wss://")
    ):
        cli.error("--cdp-url must be an http(s) or ws(s) URL")
    if args.capture_mode == "element" and not args.capture_selector:
        cli.error("--capture-mode element requires --capture-selector")
    if args.cdp_url and args.user_data_dir:
        cli.error("--cdp-url and --user-data-dir are mutually exclusive")
    if args.storage_state and args.user_data_dir:
        cli.error("--storage-state and --user-data-dir are mutually exclusive")
    if args.storage_state and not args.storage_state.is_file():
        cli.error("--storage-state must name an existing file")
    if not all((args.backend, args.model, args.effort)):
        cli.error("plan/run require --backend, --model, and --effort")
    if args.max_decisions is not None and args.max_decisions < 0:
        cli.error("--max-decisions must be >= 0")
    if any(
        value is not None and value < 1
        for value in (
            args.viewport_width,
            args.viewport_height,
            args.frame_count,
            args.timeout_ms,
            args.backend_segments,
            args.tool_calls,
            args.task_timeout,
        )
    ):
        cli.error("Counts, viewports, and timeouts must be positive")
    if not 1 <= args.frame_count <= MAX_FRAMES_PER_DECISION:
        cli.error(f"--frame-count must be in 1..{MAX_FRAMES_PER_DECISION}")
    if args.settle_ms < 0 or args.frame_interval_ms < 0 or args.login_wait_ms < 0:
        cli.error("Wait durations must be non-negative")
    if args.device_scale_factor <= 0:
        cli.error("--device-scale-factor must be positive")
    validate_backend_arguments(args, cli.error)


def main(argv: list[str] | None = None) -> int:
    cli = parser()
    args = cli.parse_args(argv)
    _validate(cli, args)
    transport = transport_for(args.backend) if args.backend else None
    profile = make_profile(
        goal=args.goal,
        backend=transport or "codex",
        max_decisions=args.max_decisions,
        viewport_width=args.viewport_width,
        viewport_height=args.viewport_height,
        input_mode=args.input_mode,
    )
    experiment = make_experiment(
        profile,
        backend=transport or "codex",
        model=args.model or "unplanned",
        effort=args.effort or "unplanned",
        url=args.url,
        game_id=args.game_id,
        goal=args.goal,
        viewport_width=args.viewport_width,
        viewport_height=args.viewport_height,
        input_mode=args.input_mode,
        capture_mode=args.capture_mode,
        capture_selector=args.capture_selector,
        max_decisions=args.max_decisions,
        settle_ms=args.settle_ms,
        login_wait_ms=args.login_wait_ms,
        timeout_ms=args.timeout_ms,
        done_selector=args.done_selector,
        score_selector=args.score_selector,
        backend_segments=args.backend_segments,
        tool_calls=args.tool_calls,
    )
    plan = {
        "runs": [
            {
                **experiment.manifest(),
                "url": redact_url(args.url),
                "cdp_url": redact_url(args.cdp_url),
                "game_id": args.game_id,
                "goal": args.goal,
                "headless": not args.headed,
                "input_mode": args.input_mode,
                "capture_mode": args.capture_mode,
                "capture_selector": args.capture_selector,
                "login_wait_ms": args.login_wait_ms,
                "frame_count": args.frame_count,
                "action_tools": [spec.public_definition() for spec in action_specs()],
            }
        ]
    }
    if args.command == "plan":
        print(json.dumps(plan, indent=2))
        return 0
    if args.output is None:
        cli.error("run requires a new --output directory")
    backend_factory, provenance = prepare_backend(
        args, cli.error, check=check_transport
    )
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    plan_file = args.output / "plan.json"
    plan_file.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    plan_file.chmod(0o600)
    result = run_task(
        directory=args.output / "run",
        backend=transport,
        model=args.model,
        effort=args.effort,
        backend_factory=backend_factory,
        game_id=args.game_id,
        goal=args.goal,
        url=args.url,
        cdp_url=args.cdp_url,
        headless=not args.headed,
        viewport_width=args.viewport_width,
        viewport_height=args.viewport_height,
        device_scale_factor=args.device_scale_factor,
        mobile=args.mobile,
        input_mode=args.input_mode,
        capture_mode=args.capture_mode,
        capture_selector=args.capture_selector,
        settle_ms=args.settle_ms,
        login_wait_ms=args.login_wait_ms,
        frame_count=args.frame_count,
        frame_interval_ms=args.frame_interval_ms,
        done_selector=args.done_selector,
        score_selector=args.score_selector,
        storage_state=args.storage_state,
        user_data_dir=args.user_data_dir,
        ignore_https_errors=args.ignore_https_errors,
        timeout_ms=args.timeout_ms,
        max_decisions=args.max_decisions,
        backend_segments=args.backend_segments,
        tool_calls=args.tool_calls,
        transport_provenance=provenance,
    )
    print(
        json.dumps(
            {
                key: result.get(key)
                for key in (
                    "game_id",
                    "completed",
                    "decisions",
                    "finished",
                    "ended_by_completion",
                    "score_text",
                    "final_url",
                    "error",
                )
            }
        ),
        flush=True,
    )
    return 0 if result.get("completed") else 1
