import json
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import requests
import uvicorn

from scripts import live_view
from scripts.console_index import ConsoleIndex


class ConsoleServer:
    """Bind lazily so fixtures can configure the device before ASGI startup."""
    def __init__(self, case, handler):
        self.case = case
        self.handler = handler
        self.port = None

    @property
    def server_port(self):
        if self.port:
            return self.port
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        app = live_view.console_app(self.handler)
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=2))
        thread = threading.Thread(target=server.run, kwargs={"sockets":[sock]}, daemon=True)
        thread.start()
        def close():
            server.should_exit = True
            thread.join(4)
            sock.close()
        self.case.addCleanup(close)
        for _ in range(300):
            if server.started and app.state.index.published:
                return self.port
            time.sleep(.01)
        raise RuntimeError("Console failed to start")


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.events = self.root / "artifacts/events.jsonl"
        self.events.parent.mkdir()
        self.io = self.root / "transport/io"
        self.io.mkdir(parents=True)

    def index(self):
        s = live_view.RunState(self.root, self.root/"control")
        index = ConsoleIndex(s)
        index.path.parent.mkdir(exist_ok=True)
        return index

    def test_restart_partial_line_rotation_and_numeric_pagination(self):
        row = json.dumps(dict(event="cloudphone_step",ts=1700000000,decision=1))+"\n"
        self.events.write_text(row + row[:10])
        for i in [9999,10000]:
            item = dict(id=str(i),type="dynamicToolCall",tool="tap")
            msg = dict(method="item/started",params=dict(item=item))
            (self.io/f"segment_{i}.stdout.jsonl").write_text(json.dumps(msg)+"\n")
        idx = self.index()
        with closing(sqlite3.connect(idx.path)) as db:
            idx.prepare(db)
            idx.events(db)
            idx.scan(db)
            idx.batch(db)
            idx.ready = True
            newest = idx.page(limit=1)
            self.assertIn("10000",newest["items"][0]["id"])
            self.assertIn("9999",idx.page(newest["next"])["items"][0]["id"])
            self.assertEqual(idx.state._events_offset,len(row))
        with self.events.open("a") as f:
            f.write(row[10:])
        idx = self.index()
        with closing(sqlite3.connect(idx.path)) as db:
            idx.prepare(db)
            self.assertEqual(idx.state._events_offset,len(row))
            idx.events(db)
            self.assertEqual(len(idx.state._step_metrics),2)
            self.events.write_text(row)
            idx.events(db)
            self.assertEqual(db.execute("select count(*) from steps").fetchone()[0],1)

    def test_aggregates_match_replay_across_batches_migration_and_restart(self):
        base = 1700000100
        idx = self.index()
        with closing(sqlite3.connect(idx.path)) as db:
            idx.prepare(db)
            for _ in range(2):
                with self.events.open("a") as out:
                    for i in range(150):
                        for event in (
                            dict(event="tool_started", tool="tap" if i%3 else "wait", arguments=dict(x=60,y=40)),
                            dict(event="cloudphone_step",ts=base+i*3,changed=bool(i%2),latency_s=1.25),
                        ):
                            out.write(json.dumps(event)+"\n")
                idx.events(db)
            db.execute("PRAGMA user_version=0")
        replay = live_view.RunState(self.root,self.root/"control")
        for attempt in range(3):
            if attempt:
                idx = self.index()
                with closing(sqlite3.connect(idx.path)) as db:
                    idx.prepare(db)
                    idx.events(db)
            idx.ready = True
            for span in (900,3600,21600,86400):
                for end in (0,base+401):
                    self.assertEqual(idx.trend(span,end),replay.trend(span,end))
            self.assertEqual(idx.overall,replay._window_stats(replay._step_metrics))
            self.assertEqual(len(idx.state._step_metrics),120)
            self.assertEqual(idx.state._step_count,300)

    def test_same_trend_window_shares_one_query(self):
        class H(live_view.Handler):
            state = live_view.RunState(self.root, self.root/"control")
        self.events.write_text('{"event":"cloudphone_step","ts":1700000100}\n')
        url = f"http://127.0.0.1:{ConsoleServer(self,H).server_port}/api/trend?span=3600"
        index = H.state.index
        query = index.trend
        def slow_query(span, end):
            time.sleep(.1)
            return query(span,end)
        with patch.object(index,"trend",side_effect=slow_query) as calls:
            with ThreadPoolExecutor(6) as pool:
                responses = list(pool.map(lambda _: requests.get(url,timeout=3),range(6)))
            for response in responses:
                self.assertEqual(response.status_code,200)
                self.assertEqual(response.json()["points"][-1]["steps"],1)
            self.assertEqual(requests.get(url,timeout=3).content,responses[0].content)
            self.assertEqual(calls.call_count,1)

    def test_manual_gate_persists_per_device_and_is_independent(self):
        from vista.benchmarks.cloudphone.liveness import (
            auto_handoff, handoff, set_paused, manual_handoff,
        )

        for name in ("m3", "m4"):
            (self.root / f"vista-watchdog-{name}").mkdir()
        run = self.root / "cloudphone-m3-codex-20261223-120000"
        (run / "run/artifacts").mkdir(parents=True)
        (run / "run/transport").mkdir()
        control = run / "control"
        class H(live_view.Handler):
            state = live_view.RunState(run, control)

        url = f"http://127.0.0.1:{ConsoleServer(self,H).server_port}/api/handoff"
        def get():
            return requests.get(url, timeout=3).json()

        def click(paused, version, status=200):
            response = requests.post(url, json=dict(manual_paused=paused, manual_version=version),
                                     headers={"X-Vista-Manual":"1"}, timeout=3)
            self.assertEqual(response.status_code, status)
            if status == 200:
                return response.json()

        initial = get()
        self.assertTrue(initial["manual_paused"])
        self.assertFalse(initial["auto_paused"])
        self.assertEqual(requests.post(url,json={},timeout=3).status_code,403)
        version = initial["manual_version"]
        set_paused(control, True, expected="")
        auto = auto_handoff(control)
        self.assertTrue(get()["manual_paused"] and get()["auto_paused"])
        enabled = click(False, version)
        self.assertTrue(enabled["paused"])
        self.assertFalse(enabled["manual_paused"])
        self.assertEqual(auto_handoff(control), auto)
        self.assertTrue(handoff(control).startswith("paused"))
        set_paused(control, False, expected=auto)
        self.assertFalse(get()["paused"])
        self.assertTrue(handoff(control).startswith("running"))
        click(True, version, 409)
        next_run = self.root / "cloudphone-m3-codex-20261223-130000/control"
        other = self.root / "cloudphone-m4-codex-20261223-130000/control"
        self.assertEqual(manual_handoff(next_run), enabled["manual_version"])
        self.assertTrue(handoff(other).startswith("paused"))
        first = handoff(control)
        manual = click(True, enabled["manual_version"])
        set_paused(control, True, expected=auto_handoff(control))
        set_paused(control, False, expected=auto_handoff(control))
        self.assertTrue(get()["paused"])
        self.assertFalse(get()["auto_paused"])
        self.assertTrue(handoff(next_run).startswith("paused"))
        self.assertFalse(click(False, manual["manual_version"])["paused"])
        self.assertNotEqual(first, handoff(control))

    def test_retry_writes_one_directive(self):
        class H(live_view.Handler):
            state = live_view.RunState(self.root, self.root/"control")
        url = f"http://127.0.0.1:{ConsoleServer(self,H).server_port}/api/command"

        def send(text):
            return requests.post(url,json=dict(action="nudge",text=text),
                                 headers={"Idempotency-Key":"retry"},timeout=3)

        with ThreadPoolExecutor(4) as pool:
            replies = list(pool.map(send, ["test"]*4))
        self.assertEqual([r.status_code for r in replies],[200]*4)
        self.assertEqual(len({r.json()["directive"]["id"] for r in replies}),1)
        self.assertEqual(send("other").status_code,409)
        self.assertEqual(len(live_view.UserDirectiveLedger(H.state.control_dir).active()),1)
        self.assertEqual(len(H.state.controls.list()),1)

    def test_sse_and_state_do_not_block_behind_writer(self):
        class H(live_view.Handler):
            state = live_view.RunState(self.root, self.root/"control")
        url = f"http://127.0.0.1:{ConsoleServer(self,H).server_port}"
        with H.state._sync_lock:
            with requests.get(url+"/api/events",stream=True,timeout=2) as r:
                line = next(r.iter_lines(chunk_size=1))
                self.assertTrue(line.startswith(b"data: "))
                self.assertNotIn("documents",json.loads(line[6:]))
            for path in ["/api/state?light=true","/api/handoff","/api/trend","/api/details/docs"]:
                self.assertEqual(requests.get(url+path,timeout=2).status_code,200)
