"""Local-only player readiness, shared by the launcher, healthcheck and auditor."""
from __future__ import annotations

import argparse
import json
import os
import re
import threading
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

STALE_SECONDS = 300
AUTO_PAUSE = "paused:auto:"


def auto_handoff(directory: Path) -> str:
    try:
        return (directory / "handoff").read_text().strip()
    except FileNotFoundError:
        return ""


def manual_directory(directory: Path) -> Path:
    """Launcher runs rotate; an operator's choice belongs to the device."""
    run = directory.parent
    match = re.fullmatch(r"cloudphone-(.+)-[^-]+-\d{8}-\d{6}", run.name)
    if directory.name == "control" and match:
        state = run.parent / ("vista-watchdog-" + match[1])
        if state.is_dir():
            return state / "manual-control"
    return directory / "manual-control"


def manual_handoff(directory: Path) -> str:
    target = manual_directory(directory)
    try:
        token = (target / "state").read_text().strip()
    except FileNotFoundError:
        # Managed players require an explicit first start. Standalone CLI
        # sessions without a dashboard retain their existing start behavior.
        return "" if target.parent == directory else "paused:initial"
    return token if token.startswith(("running:", "paused:")) else "paused:invalid"


def handoff(directory: Path) -> str:
    """A change to either generation invalidates in-flight actions and reviews."""
    auto = auto_handoff(directory)
    manual = manual_handoff(directory)
    if not manual:
        return auto
    prefix = "paused" if manual.startswith("paused") or auto.startswith("paused") else "running"
    return f"{prefix}|{manual}|{auto}"


_manual_lock = threading.Lock()


def set_manual_paused(directory: Path, paused: bool, *, expected: str) -> bool:
    """Compare only the operator generation. Never queue behind a long game wait."""
    from vista.core.session import atomic_write_text

    target = manual_directory(directory)
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _manual_lock, publication_lock(target):
        current = manual_handoff(directory)
        if current != expected:
            return False
        if current.startswith("paused") != paused:
            prefix = "paused:" if paused else "running:"
            atomic_write_text(target / "state", prefix + str(time.time_ns()), mode=0o600)
        return True


def set_paused(directory: Path, paused: bool, *, expected: str) -> bool:
    """Only the probe which observed this generation may change it."""
    from vista.core.session import atomic_write_text

    directory.mkdir(parents=True, exist_ok=True)
    with publication_lock(directory):
        current = auto_handoff(directory)
        if current != expected or current.startswith("paused") == paused:
            return current.startswith("paused")
        prefix = AUTO_PAUSE if paused else "running"
        atomic_write_text(directory / "handoff", prefix + str(time.time_ns()), mode=0o600)
        return paused


@dataclass(frozen=True)
class Player:
    status: str
    decision: int = 0


def player(run: Path, state: Path | None = None, root: Path | None = None) -> Player:
    """Only trust completed records. A new process must prove its own first turn."""
    if state is not None:
        try:
            pointer = (state / "current_run").read_text().strip()
            if not pointer or ((root or state.parent.parent) / pointer).resolve() != run.resolve():
                return Player("replaced")
        except OSError:
            return Player("missing")
    log = run / "run/artifacts/events.jsonl"
    try:
        with log.open("rb") as stream:
            length = stream.seek(0, 2)
            stream.seek(max(0, length - 131072))
            if length > 131072:
                stream.readline()
            records = stream.readlines()
    except FileNotFoundError:
        records = []
    terminal = backend_ok = False
    action = None
    for line in reversed(records):
        if not line.endswith(b"\n"):
            continue
        try:
            entry = json.loads(line)
        except (UnicodeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        kind = entry.get("event")
        if kind in ("closed", "stopped"):
            terminal = True
        elif kind == "backend_result":
            if entry.get("failure_kind") in ("usageLimitExceeded", "insufficient_quota"):
                return Player("quota")
            backend_ok |= entry.get("returncode") == 0
        elif kind == "cloudphone_step" and not entry.get("skipped") and action is None:
            action = entry
        if action and backend_ok:
            break
    if terminal:
        return Player("stopped")
    if state is not None:
        try:
            pid = int((state / "vista.pid").read_text())
            # A stale pidfile from a prior container can point to a different process.
            argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            output = argv[argv.index(b"--output") + 1]
            if os.path.basename(output) != os.fsencode(run.name):
                return Player("down")
        except (OSError, IndexError, ValueError):
            return Player("down")
    if handoff(run / "control").startswith("paused"):
        return Player("paused")
    if not backend_ok or not action or not isinstance(action.get("decision"), int):
        return Player("starting")
    if not isinstance(action.get("ts"), (int, float)) or time.time() - action["ts"] > STALE_SECONDS:
        return Player("stale")
    return Player("ready", action["decision"])


@contextmanager
def publication_lock(state: Path | None):
    """Serialize managed pointer changes with the short final audit commit."""
    if state is None or os.name != "posix":
        yield
        return
    import fcntl

    with (state / ".publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def switch(state: Path, run: str) -> None:
    with publication_lock(state):
        pending = state / ".current_run.tmp"
        pending.write_text(run + "\n")
        pending.replace(state / "current_run")


def configured() -> list[str]:
    specs = os.getenv("VISTA_INSTANCES")
    names = ([s.split(":")[0] for s in specs.split(",") if s] if specs else
             [n for n in ("m2", "m3") if os.getenv(f"VISTA_{n.upper()}_PAD_ID")])
    target = os.getenv("VISTA_TARGET") or "all"
    return [n for n in names if target in ("all", n)]


def instance(root: Path, name: str) -> Player:
    state = root / "runs" / f"vista-watchdog-{name}"
    try:
        pointer = state / "current_run"
        # Persisted runs belong to the previous container until this boot
        # publishes a new one. Never attribute an old quota error to a new boot.
        boot = Path(os.getenv("VISTA_STACK_STATE", "/run/vista")) / "boot"
        if boot.exists() and pointer.stat().st_mtime_ns < boot.stat().st_mtime_ns:
            return Player("pending")
        run = pointer.read_text().strip()
        return player(root / run, state, root)
    except (OSError, ValueError, TypeError):
        return Player("missing")


def wait_for_player(root: Path, name: str, seconds: int = 180) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        current = instance(root, name)
        if current.status in ("ready", "paused"):
            print(f"[startup] {name} confirmed at decision {current.decision}")
            return True
        if current.status not in ("starting", "missing"):
            break
        time.sleep(1)
    print(f"[startup] {name} not ready, holding other instances")
    return False


def watch_status(states: dict[str, str], previous: dict[str, str] | None) -> None:
    if "quota" in states.values():
        # Multiple workers can fail seconds apart. One alert per incident,
        # with current per-instance detail still available in Docker health.
        if not previous or "quota" not in previous.values():
            print("[alert] quota exhausted, retries suspended", json.dumps(states), flush=True)
    elif states != previous:
        print("[health]", json.dumps(states), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--switch", nargs=2)
    parser.add_argument("--wait")
    parser.add_argument("--watch", action="store_true")
    args = parser.parse_args()
    if args.switch:
        switch(Path(args.switch[0]), args.switch[1])
        return 0
    root = Path(os.getenv("VISTA_ROOT", ".")).resolve()
    if args.wait:
        return int(not wait_for_player(root, args.wait))
    previous = None
    while True:
        states = {name: instance(root, name).status for name in configured()}
        if Path("/run/vista/audit-quota").exists():
            states["auditor"] = "quota"
        if not args.watch:
            print(json.dumps(states))
            return int(not states or any(s not in ("ready", "paused") for s in states.values()))
        watch_status(states, previous)
        previous = states
        time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
