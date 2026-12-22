"""Per-run derived index. One writer, short WAL readers and immutable HTTP snapshots."""
import logging
import os
import queue
import re
import sqlite3
import threading
import time
from collections import Counter, deque
from contextlib import closing
from pathlib import Path

import orjson

if __package__:
    from . import console_metrics
else:
    import console_metrics
from watchfiles import watch

SEGMENT = re.compile(r"segment_(\d+)\.stdout\.jsonl")
FIELDS = """_events_inode _events_offset _decisions _effort _effort_reason _no_change_streak
_screen_size _action_seq _current_frame _sim_ts _last_action_tool _last_tap_bucket _last_usage
_cur_no_change_streak _compact_count _guide_write_count _playbook_update_count
_tool_counts _recent_actions _update_events _inflight_actions""".split()


def unpack_step(raw):
    step = orjson.loads(raw)
    if step["bucket"] is not None:
        step["bucket"] = tuple(step["bucket"])
    return step


class ConsoleIndex:
    def __init__(self, state):
        self.state = state
        self.root = state.root
        run = state.run_container
        device = re.fullmatch(r"cloudphone-(m[0-9]+)-[\w-]+-\d{8}-\d{6}", run.name)
        cache = run.parent / ("vista-watchdog-" + device[1]) if device else run
        self.path = cache / "console" / (run.name + ".sqlite3")
        self.latest = None
        self.published = None
        self.stop = threading.Event()
        self.pending = {}
        self.updated = 0
        self.scanned = 0
        self.dirty = True
        self.thread = threading.Thread(target=self.supervise, daemon=True, name="console-index")
        self.ready = False
        self.revision = 0
        self.overall = None

    def reader(self):
        return closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=.5))

    def prepare(self, db):
        db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=NORMAL;
            CREATE TABLE IF NOT EXISTS checkpoint(id INTEGER PRIMARY KEY, payload BLOB);
            CREATE TABLE IF NOT EXISTS steps(seq INTEGER PRIMARY KEY, ts REAL, data BLOB);
            CREATE INDEX IF NOT EXISTS by_ts ON steps(ts);
            CREATE TABLE IF NOT EXISTS frames(digest TEXT PRIMARY KEY, mime TEXT);
            CREATE TABLE IF NOT EXISTS segments(num INTEGER PRIMARY KEY, size INTEGER, modified INTEGER);
            CREATE TABLE IF NOT EXISTS timeline(num INTEGER, pos INTEGER, data BLOB, PRIMARY KEY(num,pos));
        """)
        db.executescript(console_metrics.SCHEMA)
        if db.execute("PRAGMA user_version").fetchone()[0] == 0:
            # Roll forward existing c458175 indexes atomically, in bounded batches.
            with db:
                db.execute("DELETE FROM bins")
                db.execute("DELETE FROM tap_keys")
                source = db.execute("SELECT data FROM steps ORDER BY seq")
                while batch := source.fetchmany(2048):
                    console_metrics.aggregate(db, [unpack_step(raw) for raw, in batch])
                db.execute("PRAGMA user_version=1")
        s = self.state
        row = db.execute("SELECT payload FROM checkpoint WHERE id=1").fetchone()
        if row:
            data = orjson.loads(row[0])
            for key in FIELDS:
                value = data[key]
                if isinstance(getattr(s, key), deque):
                    value = deque(value, maxlen=getattr(s, key).maxlen)
                elif key == "_tool_counts":
                    value = Counter(value)
                elif key == "_last_tap_bucket" and value:
                    value = tuple(value)
                setattr(s, key, value)
            for action in s._recent_actions:
                if action["call_id"] in s._inflight_actions:
                    s._inflight_actions[action["call_id"]] = action
            s._events_path = self.root / "artifacts/events.jsonl"
            s._step_count = db.execute("SELECT coalesce(max(seq)+1,0) FROM steps").fetchone()[0]
            tail = db.execute("SELECT data FROM steps ORDER BY seq DESC LIMIT 120").fetchall()
            s._step_metrics[:] = [unpack_step(raw) for raw, in reversed(tail)]
        self.overall = console_metrics.lifetime(db)
        s.index = self
        self.revision += 1

    def events(self, db):
        s = self.state
        changed = False
        while not self.stop.is_set():
            before = s._events_offset
            generation = s._generation
            count = len(s._step_metrics)
            more = s._sync_events(batch_limit=8192)
            reset = generation != s._generation
            if not reset and s._events_offset == before:
                break
            changed = True
            with db:
                if reset:
                    for table in ("steps", "frames", "bins", "tap_keys"):
                        db.execute("DELETE FROM "+table)
                    count = 0
                new = s._step_metrics[count:]
                db.executemany("INSERT INTO steps VALUES(?,?,?)", (
                    (seq, step["ts"] if step.get("recorded") else None, orjson.dumps(step))
                    for seq, step in enumerate(new, s._step_count-len(new))))
                console_metrics.aggregate(db, new)
                db.executemany("INSERT OR REPLACE INTO frames VALUES(?,?)", s._new_frames.items())
                data = {k: list(getattr(s, k)) if isinstance(getattr(s, k), deque) else getattr(s, k) for k in FIELDS}
                db.execute("INSERT OR REPLACE INTO checkpoint VALUES(1,?)", (orjson.dumps(data),))
            # Only the latest 40 steps and the preceding 80 are needed for comparisons.
            del s._step_metrics[:-120]
            s._new_frames.clear()
            if reset or new:
                self.revision += 1
            if not more:
                break
        if changed:
            self.overall = console_metrics.lifetime(db)
        return changed

    def frame_mime(self, digest):
        if self.ready:
            with self.reader() as db:
                row = db.execute("SELECT mime FROM frames WHERE digest=?", (digest,)).fetchone()
                return row[0] if row else None

    def trend(self, span, end):
        if not self.ready:
            return {"points": []}
        with self.reader() as db:
            db.execute("BEGIN")
            return console_metrics.trend(db, span, end)

    def page(self, cursor=None, limit=120):
        if not self.ready:
            return {"items": [], "next": None}
        num, pos = map(int, cursor.split("-")) if cursor else (2**63-1, 0)
        with self.reader() as db:
            rows = db.execute("SELECT num,pos,data FROM timeline WHERE (num,pos)<(?,?) "
                              "ORDER BY num DESC,pos DESC LIMIT ?", (num, pos, limit+1)).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        items = [orjson.loads(row[2]) for row in reversed(rows)]
        if self.state._effort == "low":
            items = [x for x in items if x["kind"] != "reasoning"]
        return {"items": items, "next": f"{rows[-1][0]}-{rows[-1][1]}" if more else None}

    def scan(self, db):
        # Reconcile missed notifications on startup and infrequently thereafter.
        known = {n: (size, stamp) for n, size, stamp in db.execute("SELECT * FROM segments")}
        directory = self.root / "transport/io"
        if directory.is_dir():
            with os.scandir(directory) as entries:
                for entry in entries:
                    if match := SEGMENT.fullmatch(entry.name):
                        num = int(match[1])
                        info = entry.stat()
                        if known.pop(num, None) != (info.st_size, info.st_mtime_ns):
                            self.pending[num] = entry.name
        for num in known:
            self.pending[num] = None
        self.pending = dict(sorted(self.pending.items()))
        self.latest = self.state.scan_image()
        self.scanned = time.monotonic()

    def batch(self, db):
        # Newest first. Never hold a write transaction while parsing a segment.
        start = time.monotonic()
        updates = []
        while self.pending and len(updates) < 100 and time.monotonic()-start < .06:
            num, name = self.pending.popitem()
            path = self.root / "transport/io" / name if name else None
            if path is None or not path.is_file():
                updates.append((num, None, []))
                continue
            info = path.stat()
            items = self.state._parse_segment(path)
            updates.append((num, info, items))
        if updates and not self.pending:
            self.pending.clear()  # Release the large cold-start dictionary after draining it.
        with db:
            for num, info, items in updates:
                db.execute("DELETE FROM timeline WHERE num=?", (num,))
                if info is None:
                    db.execute("DELETE FROM segments WHERE num=?", (num,))
                    continue
                db.execute("INSERT OR REPLACE INTO segments VALUES(?,?,?)", (num, info.st_size, info.st_mtime_ns))
                db.executemany("INSERT INTO timeline VALUES(?,?,?)",
                               ((num, i, orjson.dumps(item)) for i, item in enumerate(items)))
        return bool(updates)

    def changes(self, changes):
        for _, name in changes:
            p = Path(name)
            if p.parent == self.root / "transport/io" and (m := SEGMENT.fullmatch(p.name)):
                num = int(m[1])
                self.pending.pop(num, None)
                self.pending[num] = p.name
            elif p.parent.name in ("visuals","screenshots") and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp") and p.is_file():
                if not self.latest or not self.latest.exists() or p.stat().st_mtime_ns >= self.latest.stat().st_mtime_ns:
                    self.latest = p

    def publish(self):
        full = self.state.snapshot()
        a = full["analytics"]
        light = {k: full[k] for k in ("status","run_dir","model","effort","effort_reason","no_change_streak",
                                      "decisions","screen_size","latest_image","latest_image_mtime")}
        light["recent_actions"] = [{k:v for k,v in action.items() if k != "text"} for action in full["recent_actions"]]
        light["analytics"] = {k:a[k] for k in ("recent","baseline","counts","unchanged_steps")}
        light["analytics"]["evolution_feed"] = [dict(e, detail=e.get("detail","")[:360]) for e in a["evolution_feed"][:3]]
        light["charter"] = {"focus_goal": full["charter"].get("focus_goal")}
        light["user_directives"] = [u for u in full["user_directives"] if u.get("status")=="active"]
        detail = {"docs": full["documents"], "orders": {k:full[k] for k in ("commands","user_directives","charter")},
                  "stream": {"timeline": full["timeline"], "next": self.page()["next"], "evolution_feed": a["evolution_feed"]}}
        parts = {k:orjson.dumps(v) for k,v in detail.items()}
        prev = self.published
        versions = {k:prev["versions"][k] if prev and prev[k]==v else time.time_ns()//1000 for k,v in parts.items()}
        light["versions"] = versions
        full.pop("live",None)
        self.published = dict(parts, versions=versions, light=light, full=orjson.dumps(full))
        self.updated = time.monotonic()

    def watch_inputs(self, done, notifications):
        targets = ()
        root = None
        while not done.is_set():
            previous = root, targets
            root = self.state.root
            directories = [root / d for d in ("transport/io","transport/visible/screenshots","artifacts/context/visuals")]
            targets = tuple(d for d in directories if d.is_dir())
            if previous != (root, targets):
                notifications.put(None)
            if not targets:
                done.wait(.5)
                continue
            try:
                for changes in watch(*targets, recursive=False, stop_event=done, debounce=120,
                                     step=40, rust_timeout=250, yield_on_timeout=True):
                    if changes:
                        notifications.put(changes)
                    if root != self.state.root or targets != tuple(d for d in directories if d.is_dir()):
                        break
            except OSError:
                done.wait(1)
                notifications.put(None)

    def batches(self):
        done = threading.Event()
        notifications = queue.Queue(maxsize=32)
        watcher = threading.Thread(target=self.watch_inputs, args=(done, notifications), daemon=True)
        watcher.start()
        try:
            while not self.stop.is_set():
                try:
                    changes = notifications.get(timeout=0 if self.pending else .25)
                except queue.Empty:
                    changes = ()
                if changes is None:
                    self.root = self.state.root
                    self.scanned = 0
                    changes = ()
                yield changes
        finally:
            done.set()
            if notifications.full():
                notifications.get_nowait()
            watcher.join(2)

    def supervise(self):
        while not self.stop.is_set():
            try:
                self.run()
                return
            except (sqlite3.Error, OSError, ValueError, KeyError) as exc:
                if self.stop.is_set() or not self.state.run_container.is_dir():
                    return
                logging.exception("Console index refresh failed")
                self.ready = False
                if self.stop.wait(2):
                    return
                # Never touch the source logs. Preserve a corrupt derived DB for diagnosis.
                if getattr(exc, "sqlite_errorcode", None) in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                    suffix = f".bad-{time.time_ns()}"
                    for ending in ("", "-wal", "-shm"):
                        file = Path(str(self.path)+ending)
                        if file.is_file():
                            file.rename(str(file)+suffix)
                self.state._reset_event_state(self.root/"artifacts/events.jsonl")
                self.state._events_inode = None
                self.scanned = 0
                self.pending.clear()

    def run(self):
        # The game launcher must create its own run directory with exist_ok=False.
        while not self.state.run_container.is_dir():
            if self.stop.wait(.25):
                return
        self.root = self.state.root
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with closing(sqlite3.connect(self.path)) as db:
            self.prepare(db)
            self.events(db)
            self.ready = True
            self.publish()
            last = time.monotonic()
            for changes in self.batches():
                if self.stop.is_set() or not self.state.run_container.is_dir():
                    return
                try:
                    self.changes(changes)
                    now = time.monotonic()
                    if not self.scanned or now-self.scanned > 300:
                        self.scan(db)
                        self.dirty = True
                    changed = self.events(db)
                    indexed = self.batch(db)
                    if changed or self.dirty or now-last >= 2 or (indexed and now-last >= .8):
                        self.dirty = False
                        self.publish()
                        last = now
                except FileNotFoundError:
                    # An input was rotated while reading. Reconcile on the next tick.
                    self.scanned = 0
