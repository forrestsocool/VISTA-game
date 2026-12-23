"""Temporary per-device diagnostics. Remove runs/.hp-trace-<device> to stop."""

import hashlib
import json
import logging
import os
import queue
import threading
import time
from contextvars import ContextVar
from functools import wraps
from logging.handlers import RotatingFileHandler

_current = ContextVar("hp_probe", default=None)
_FIELDS = frozenset(
    "x y x1 y1 x2 y2 ms duration_ms hold_ms delay_ms intent key hp hp_confidence rescue event zone status safe in_safe_zone supply auto activity power".split()
)


def fields(args):
    if not hasattr(args, "items"):
        return {}
    data = {k: v for k, v in args.items() if k in _FIELDS}
    if isinstance(args.get("steps"), list):
        data["steps"] = [fields(s) for s in args["steps"] if isinstance(s, dict)]
    elif isinstance(args.get("steps"), int):
        data["steps"] = args["steps"]
    return data


def emit(kind, **data):
    probe = _current.get()
    if probe:
        probe.record(kind, **data)


def traced(fn):
    @wraps(fn)
    def call(self, *args, **kwargs):
        probe = getattr(getattr(self, "survival", self), "probe", None)
        if not probe or not probe.enabled:
            return fn(self, *args, **kwargs)
        token = _current.set(probe)
        try:
            return fn(self, *args, **kwargs)
        except Exception as exc:
            probe.record("error", where=fn.__name__, error=type(exc).__name__)
            raise
        finally:
            _current.reset(token)

    return call


class Probe:
    def __init__(self, run):
        self.enabled = False
        self.run = run
        device = os.getenv("VISTA_REDFINGER_PAD_NAME", "")
        if (
            not device
            or not device.isalnum()
            or not run.name.startswith(f"cloudphone-{device}-")
        ):
            return
        self.flag = run.parent / f".hp-trace-{device}"
        try:
            if not self.flag.is_file():
                return
            self.q = queue.Queue(96)
            self.lost = 0
            self.worker = threading.Thread(
                target=self._write, name="hp-trace", daemon=True
            )
            self.enabled = True
            self.worker.start()
        except Exception:
            self.enabled = False

    def record(self, kind, **data):
        if not self.enabled:
            return
        try:
            self.q.put_nowait(
                dict(
                    ts=time.time(),
                    mono=time.monotonic(),
                    thread=threading.get_ident(),
                    kind=kind,
                    dropped=self.lost,
                    **data,
                )
            )
        except Exception:
            self.lost += 1

    def close(self):
        if self.enabled:
            self.enabled = False
            try:
                self.q.put(None, timeout=0.2)
                self.worker.join(timeout=1)
            except queue.Full:
                pass

    def _write(self):
        try:
            with_trace = RotatingFileHandler(
                self.run / "hp-trace.jsonl",
                maxBytes=32 * 1024**2,
                backupCount=5,
                encoding="utf-8",
            )
            try:
                while self.enabled or not self.q.empty():
                    if not self.flag.is_file():
                        break
                    try:
                        row = self.q.get(timeout=1)
                    except queue.Empty:
                        continue
                    if row is None:
                        break
                    frame = row.pop("frame", None)
                    if frame:
                        row["sha256"] = hashlib.sha256(frame).hexdigest()
                    msg = json.dumps(
                        row, ensure_ascii=False, default=str, separators=(",", ":")
                    )
                    with_trace.emit(logging.LogRecord("hp", 20, "", 0, msg, (), None))
            finally:
                with_trace.close()
        except Exception:
            logging.getLogger(__name__).warning("HP trace stopped", exc_info=True)
        finally:
            self.enabled = False
