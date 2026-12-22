import json
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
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
