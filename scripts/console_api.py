"""ASGI transport for one device. No request refreshes the event index."""
import asyncio
import base64
import hmac
import time
from contextlib import asynccontextmanager

import orjson
from fastapi import FastAPI, Request
from starlette.responses import Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

if __package__:
    from .console_index import ConsoleIndex
else:
    from console_index import ConsoleIndex

from vista.benchmarks.cloudphone.liveness import handoff


def encoded(data, status=200):
    return Response(orjson.dumps(data), status, media_type="application/json")


def create_app(handler, html, max_body, mime_types):
    state = handler.state
    index = ConsoleIndex(state)
    slots = {"events": 16, "video": 8, "analysis": 4}
    commands = asyncio.Lock()
    trends = asyncio.Semaphore(4)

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

    @app.get("/api/trend")
    async def trend(span: int=3600, end: int=0):
        if span not in (900,3600,21600,86400) or not 0 <= end < 253402214400:
            return Response(status_code=400)
        if trends.locked():
            return Response(status_code=503)
        async with trends:
            return await run_in_threadpool(lambda: encoded(index.trend(span,end)))

    @app.get("/api/handoff")
    def control():
        token = handoff(state.control_dir)
        stamp, reason = handler.monitor.pause_detail if handler.monitor else ("","")
        return encoded(dict(paused=token.startswith("paused"),reason=reason if stamp==token else ""))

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
        if commands.locked():
            return encoded({"message":"指令处理中，请稍后重试"},429)
        async with commands:
            result = await run_in_threadpool(handler().command, payload, length)
            index.dirty = True
            return encoded(*result)

    return app
