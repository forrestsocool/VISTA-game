"""Per-run derived index. One writer, short WAL readers and immutable HTTP snapshots."""
import logging
import re
import sqlite3
import threading
import time
from collections import Counter, deque
from contextlib import closing
from pathlib import Path

import orjson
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
        self.targets = ()
        self.updated = 0
        self.scanned = 0
        self.dirty = True
        self.thread = threading.Thread(target=self.supervise, daemon=True, name="console-index")
        self.ready = False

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
            s._frames = dict(db.execute("SELECT digest,mime FROM frames"))
            for ts, raw in db.execute("SELECT ts,data FROM steps ORDER BY seq"):
                step = unpack_step(raw)
                s._step_metrics.append(step)
                if ts is not None:
                    s._timed_steps.append(step)
            s._timed_steps.sort(key=lambda step: step["ts"])
        s.index = self

    def events(self, db):
        s = self.state
        before = s._events_offset
        generation = s._generation
        count = len(s._step_metrics)
        s._sync_events()
        reset = generation != s._generation
        if not reset and s._events_offset == before:
            return False
        with db:
            if reset:
                db.execute("DELETE FROM steps")
                db.execute("DELETE FROM frames")
                count = 0
            for seq, step in enumerate(s._step_metrics[count:], count):
                ts = step["ts"] if step.get("recorded") else None
                db.execute("INSERT INTO steps VALUES(?,?,?)", (seq, ts, orjson.dumps(step)))
            db.executemany("INSERT OR REPLACE INTO frames VALUES(?,?)", s._new_frames.items())
            data = {k: list(getattr(s, k)) if isinstance(getattr(s, k), deque) else getattr(s, k) for k in FIELDS}
            db.execute("INSERT OR REPLACE INTO checkpoint VALUES(1,?)", (orjson.dumps(data),))
        s._new_frames.clear()
        return True

    def trend(self, span, end):
        if not self.ready:
            return {"points": []}
        interval = span // 60
        with self.reader() as db:
            db.execute("BEGIN")
            first = db.execute("SELECT min(ts) FROM steps").fetchone()[0]
            last = db.execute("SELECT max(ts) FROM steps").fetchone()[0]
            if last is None:
                return {"points": []}
            latest = (int(last) // interval + 1) * interval
            end = min(end or latest, latest)
            start = end - span
            steps = [unpack_step(row[0]) for row in db.execute(
                "SELECT data FROM steps WHERE ts>=? AND ts<? ORDER BY ts,seq", (start, end))]
        return self.state.trend_points(steps, first, latest, start, end, interval)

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
        for path in (self.root / "transport/io").glob("segment_*.stdout.jsonl"):
            if match := SEGMENT.fullmatch(path.name):
                num = int(match[1])
                info = path.stat()
                if known.pop(num, None) != (info.st_size, info.st_mtime_ns):
                    self.pending[num] = path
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
            num, path = self.pending.popitem()
            if path is None or not path.is_file():
                updates.append((num, None, []))
                continue
            info = path.stat()
            items = self.state._parse_segment(path)
            updates.append((num, info, items))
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
                self.pending[num] = p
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

    def watch_inputs(self):
        while not self.stop.is_set():
            root = self.state.root
            directories = [root / d for d in ("transport/io","transport/visible/screenshots","artifacts/context/visuals")]
            targets = tuple(d for d in directories if d.is_dir())
            if root != self.root or targets != self.targets:
                self.root, self.targets, self.scanned = root, targets, 0
            if not targets:
                self.stop.wait(.5)
                yield ()
                continue
            try:
                for changes in watch(*targets, recursive=False, stop_event=self.stop, debounce=120,
                                     step=40, rust_timeout=250, yield_on_timeout=True):
                    yield changes
                    if root != self.state.root or targets != tuple(d for d in directories if d.is_dir()):
                        break
            except OSError:
                self.stop.wait(1)
                self.scanned = 0
                yield ()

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
            for changes in self.watch_inputs():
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
