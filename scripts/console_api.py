"""ASGI transport for one device. No request refreshes the event index."""
import asyncio
import base64
import hashlib
import hmac
import sqlite3
import time
from collections import OrderedDict
from contextlib import asynccontextmanager, closing

import orjson
from fastapi import FastAPI, Request
from starlette.responses import Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

if __package__:
    from .console_index import ConsoleIndex
else:
    from console_index import ConsoleIndex

from vista.benchmarks.cloudphone.liveness import auto_handoff, manual_handoff, set_manual_paused


def encoded(data, status=200):
    return Response(orjson.dumps(data), status, media_type="application/json")


def submit_once(handler, payload, length, key):
    """Claim before touching the directive ledger, even across process restarts."""
    if not key and payload.get("action") not in ("nudge", "focus_set"):
        return handler().command(payload, length)
    fingerprint = hashlib.sha256(orjson.dumps(payload, option=orjson.OPT_SORT_KEYS)).hexdigest()
    now = time.time()
    token = "id:" + key if key else "legacy:" + fingerprint
    control = handler.state.control_dir
    control.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(control / "console_receipts.sqlite3", timeout=2)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS receipts(
            token TEXT PRIMARY KEY, fingerprint TEXT, expires REAL, result BLOB)""")
        with db:
            db.execute("DELETE FROM receipts WHERE expires<?", (now,))
            row = db.execute("SELECT fingerprint,result FROM receipts WHERE token=?", (token,)).fetchone()
            if row:
                if not hmac.compare_digest(row[0], fingerprint):
                    return {"ok":False, "message":"请求编号已用于其他指令"}, 409
                if row[1] is None:
                    return {"ok":False, "message":"提交结果未确认，请先查看指令记录"}, 409
                return orjson.loads(row[1])
            db.execute("INSERT INTO receipts VALUES (?,?,?,NULL)", (token,fingerprint,now+(86400 if key else 2)))
        result = handler().command(payload, length)
        with db:
            db.execute("UPDATE receipts SET result=? WHERE token=?", (orjson.dumps(result),token))
        return result


def create_app(handler, html, max_body, mime_types):
    state = handler.state
    index = ConsoleIndex(state)
    slots = {"events": 16, "video": 8, "analysis": 4}
    commands = asyncio.Lock()
    trends = asyncio.Semaphore(4)
    cache = OrderedDict()
    running = {}

    @asynccontextmanager
    async def lifespan(app):
        index.thread.start()
        try:
            yield
        finally:
            index.stop.set()
            await asyncio.to_thread(index.thread.join, 3)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.index = index

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        if handler.auth_password and request.url.path != "/healthz":
            if any(proto.strip().lower() != "https" for h in request.headers.getlist("x-forwarded-proto")
                   for proto in h.split(",")):
                return Response(status_code=403)
            scheme, _, value = request.headers.get("authorization", "").partition(" ")
            expected = base64.b64encode(handler.auth_user + b":" + handler.auth_password)
            if scheme.lower() != "basic" or not hmac.compare_digest(expected, value.encode()):
                return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="VISTA Live Console", charset="UTF-8"',
                                                          "Cache-Control": "no-store"})
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    def stream(kind, generator, content_type):
        if slots[kind] <= 0:
            return Response(status_code=429, headers={"Retry-After":"3"})
        slots[kind] -= 1

        class LimitedStream(StreamingResponse):
            async def __call__(self, scope, receive, send):
                try:
                    await super().__call__(scope, receive, send)
                finally:
                    slots[kind] += 1

        return LimitedStream(generator, media_type=content_type, headers={"X-Accel-Buffering":"no"})

    def info():
        live = handler.live
        if live:
            live.touch_viewer()
        return {"mode":handler.capture_mode, **(live.status() if live else {})}

    def summary():
        age = time.monotonic()-index.updated
        data = index.published
        return orjson.dumps({**(data["light"] if data else {"status":"loading"}),
                             "stale": age>10, "live": info()})

    @app.get("/")
    async def home():
        return Response(html, media_type="text/html")

    @app.get("/healthz")
    async def health():
        return Response("ok\n", media_type="text/plain")

    @app.get("/health/ready")
    async def ready():
        age = round(time.monotonic()-index.updated, 2) if index.updated else None
        ok = index.thread.is_alive() and age is not None and age<10
        return encoded(dict(ready=ok, age=age, pending=len(index.pending), slots=slots), 200 if ok else 503)

    @app.get("/api/state")
    async def snapshot(light: bool=False):
        data = index.published
        if light or not data:
            return Response(summary(), media_type="application/json")
        # Preserve the old endpoint for already open dashboards.
        return Response(data["full"][:-1]+b',"live":'+orjson.dumps(info())+b'}', media_type="application/json")

    @app.get("/api/events")
    async def events():
        async def send():
            previous = None
            sent = 0
            while True:
                payload = summary()
                if previous != payload or time.monotonic()-sent >= 8:
                    yield b"data: "+payload+b"\n\n"
                    sent = time.monotonic()
                    previous = payload
                await asyncio.sleep(1)
        return stream("events", send(), "text/event-stream")

    @app.get("/api/details/{tab}")
    async def details(tab: str):
        if tab not in ("docs","orders","stream"):
            return Response(status_code=404)
        if not index.published:
            return Response(status_code=503)
        return Response(index.published[tab], media_type="application/json")

    @app.get("/api/timeline")
    def timeline(cursor: str | None=None):
        try:
            return encoded(index.page(cursor))
        except (ValueError, OverflowError):
            return Response(status_code=400)

    async def calculate(key, span, end):
        try:
            async with trends:
                data = await run_in_threadpool(lambda: orjson.dumps(index.trend(span,end)))
            cache[key] = data
            if len(cache)>64:
                cache.popitem(last=False)
            return data
        finally:
            running.pop(key, None)

    @app.get("/api/trend")
    async def trend(span: str="3600", end: str="0"):
        try:
            span, end = int(span), int(end)
        except ValueError:
            return Response(status_code=400)
        if span not in (900,3600,21600,86400) or not 0 <= end < 253402214400:
            return Response(status_code=400)
        if not index.ready:
            return encoded({"points":[]})
        key = (index.revision,span,end)
        if key in cache:
            cache.move_to_end(key)
            data = cache[key]
        else:
            if key not in running:
                if len(running)>=16:
                    return Response(status_code=503)
                running[key] = asyncio.create_task(calculate(key,span,end))
            data = await asyncio.shield(running[key])
        return Response(data, media_type="application/json")

    @app.get("/api/handoff")
    def control():
        token = auto_handoff(state.control_dir)
        manual = manual_handoff(state.control_dir)
        auto_paused = token.startswith("paused")
        manual_paused = manual.startswith("paused")
        stamp, reason = handler.monitor.pause_detail if handler.monitor else ("","")
        return encoded(dict(paused=auto_paused or manual_paused, auto_paused=auto_paused,
                            manual_paused=manual_paused, manual_version=manual,
                            reason=reason if auto_paused and stamp==token else ""))

    @app.post("/api/handoff")
    async def manual_control(request: Request):
        if request.headers.get("x-vista-manual") != "1":
            return Response(status_code=403)
        try:
            if not 0 < int(request.headers.get("content-length", "0")) <= 512:
                raise ValueError()
            payload = orjson.loads(await asyncio.wait_for(request.body(), 5))
            if (not isinstance(payload, dict) or set(payload) != {"manual_paused", "manual_version"}
                    or type(payload["manual_paused"]) is not bool
                    or not isinstance(payload["manual_version"], str)):
                raise ValueError()
        except (ValueError, TimeoutError):
            return Response(status_code=400)
        changed = await run_in_threadpool(set_manual_paused, state.control_dir,
                                          payload["manual_paused"], expected=payload["manual_version"])
        if not changed:
            return Response(status_code=409)
        return await run_in_threadpool(control)

    @app.get("/api/frame/{digest}")
    @app.get("/api/wentian/frame/{digest}")
    def frame(request: Request, digest: str):
        pair = state.wentian.image(digest) if request.url.path.startswith("/api/wentian/") else state.replay_frame(digest)
        return Response(pair[0],media_type=pair[1]) if pair else Response(status_code=404)

    @app.get("/latest.png")
    def latest():
        path = index.latest
        if path:
            try:
                return Response(path.read_bytes(),media_type=mime_types[path.suffix.lower()])
            except OSError:
                pass
        return Response(status_code=404)

    @app.get("/live.jpg")
    async def live():
        data = handler.live.latest()[0] if handler.live else None
        return Response(data, media_type="image/jpeg") if data else Response(status_code=503)

    @app.get("/stream.mjpg")
    async def video():
        live = handler.live
        if not live:
            return Response(status_code=404)
        async def frames():
            seq = -1
            while not live._stop.is_set():
                data, current, _, _ = await run_in_threadpool(live.wait_next,seq,1.)
                if data and seq != current:
                    seq = current
                    yield b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n"%len(data)+data+b"\r\n"
        return stream("video",frames(),"multipart/x-mixed-replace; boundary=frame")

    async def answers(sid, packet):
        prev = None
        sent = 0
        while True:
            key = (packet.get("draft"),packet.get("waiting"))
            if not packet.get("pending") or key!=prev or time.monotonic()-sent>10:
                part = packet if prev is None or not packet.get("pending") else dict(draft=key[0],waiting=key[1],pending=True)
                yield orjson.dumps(part)+b"\n"
                prev, sent = key, time.monotonic()
            if not packet.get("pending"):
                return
            await asyncio.sleep(.12)
            _, packet = state.wentian.request({"session":sid})

    @app.post("/api/command")
    @app.post("/api/wentian")
    async def post(request: Request):
        analysis = request.url.path == "/api/wentian"
        if analysis and request.headers.get("x-wentian")!="1":
            return Response(status_code=403)
        try:
            length = int(request.headers.get("content-length","0"))
            if not 0 < length <= max_body:
                raise ValueError()
            body = await asyncio.wait_for(request.body(),5)
            payload = orjson.loads(body)
            if not isinstance(payload,dict) or len(body)!=length:
                raise ValueError()
        except (ValueError,TimeoutError):
            return encoded({"error":"无效请求"},400)
        if analysis:
            code, packet = state.wentian.request(payload)
            if code==200 and payload.get("stream") is True and packet.get("pending"):
                return stream("analysis",answers(payload["session"],packet),"application/x-ndjson")
            return encoded(packet,code)
        key = request.headers.get("Idempotency-Key","").strip()
        if len(key)>128:
            return encoded({"message":"请求编号过长"},400)
        async with commands:
            result = await run_in_threadpool(submit_once, handler, payload, length, key)
            index.dirty = True
            return encoded(*result)

    return app
