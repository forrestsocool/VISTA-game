#!/usr/bin/env python3
"""Run the System-2 Strategic Auditor for a VISTA cloud phone."""

from __future__ import annotations

import argparse
import logging
import math
import os
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _non_negative_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a number of seconds") from None
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("expected a finite, non-negative number of seconds")
    return seconds


def _positive_seconds(value: str) -> float:
    seconds = _non_negative_seconds(value)
    if not seconds:
        raise argparse.ArgumentTypeError("expected an interval greater than zero")
    return seconds


def main(argv: list[str] | None = None) -> int:
    from vista.benchmarks.cloudphone import auditor

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, help="Directory containing current_run")
    parser.add_argument("--run-dir", type=Path, help="Review this run instead of following current_run")
    parser.add_argument("--playbook-path", type=Path, help="Read human SOPs from this PLAYBOOK.md")
    parser.add_argument("--workspace-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--cdp-url", help="Optional Chromium DevTools endpoint")
    parser.add_argument("--page-url-match", help="Live page URL substring, such as padId=...")
    parser.add_argument("--model", default=os.getenv("VISTA_AUDITOR_MODEL") or auditor.DEFAULT_AUDITOR_MODEL)
    parser.add_argument("--effort", default=os.getenv("VISTA_AUDITOR_EFFORT") or auditor.DEFAULT_AUDITOR_EFFORT)
    parser.add_argument(
        "--timeout-sec",
        type=int,
        default=int(os.getenv("VISTA_AUDITOR_TIMEOUT_SEC") or auditor.DEFAULT_AUDITOR_TIMEOUT_SEC),
    )
    parser.add_argument(
        "--interval-sec",
        type=_positive_seconds,
        default=os.getenv("VISTA_AUDITOR_INTERVAL_SEC") or auditor.DEFAULT_AUDITOR_INTERVAL_SEC,
    )
    parser.add_argument("--initial-delay-sec", type=_non_negative_seconds)
    parser.add_argument("--once", action="store_true", help="Perform one review and exit")
    parser.add_argument("--dry-run", action="store_true", help="Review without writing files or controls")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="[%(asctime)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logger = logging.getLogger(__name__)
    workspace = args.workspace_root.expanduser().resolve()
    state_dir = args.state_dir
    if state_dir is None and args.run_dir is None:
        state_dir = workspace / "runs/vista-watchdog"
    options = {
        "cdp_url": args.cdp_url,
        "page_url_match": args.page_url_match,
        "model": args.model,
        "effort": args.effort,
        "timeout_sec": args.timeout_sec,
        "seed_guide_path": (Path(os.environ["VISTA_MEMORY_DIR"]) / "GUIDE.md"
                            if os.environ.get("VISTA_MEMORY_DIR") else
                            state_dir.expanduser() / "GUIDE.md" if state_dir is not None else None),
        "playbook_path": args.playbook_path,
        "dry_run": args.dry_run,
    }
    delay = args.initial_delay_sec
    if delay is None:
        delay = 0 if args.once else auditor.DEFAULT_AUDITOR_INTERVAL_SEC

    try:
        if args.once:
            if delay:
                logger.info("First review in %gs", delay)
                time.sleep(delay)
            run_dir = auditor.resolve_run_dir(args.run_dir, state_dir, workspace)
            if state_dir is not None:
                stack = Path(os.getenv("VISTA_STACK_STATE", workspace / "runs/vista-watchdog"))
                options["guard"] = auditor.ReviewGuard(
                    run_dir, state_dir, threading.Event(), stack / "audit-quota", workspace
                )
            logger.info("Reviewing %s", run_dir.name)
            result = auditor.run_audit_once(run_dir, **options)
            logger.info("Audit %s", result["audit_path"] or "completed (dry run)")
        else:
            auditor.run_audit_loop(
                run_dir=args.run_dir,
                state_dir=state_dir,
                workspace_root=workspace,
                interval_sec=args.interval_sec,
                initial_delay_sec=delay,
                **options,
            )
    except auditor.ReviewSkipped as exc:
        logger.info("Review skipped (%s)", exc)
        return 0
    except KeyboardInterrupt:
        logger.info("Auditor stopped")
        return 130
    except Exception as exc:
        logger.error("Audit failed (%s): %s", type(exc).__name__, exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(REPO_ROOT / "src"))
    raise SystemExit(main())
