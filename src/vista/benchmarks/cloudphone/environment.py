"""Generic browser-hosted cloud-phone runtime.

The adapter is deliberately environment-neutral: a cloud-phone vendor exposes
its device as a normal web page, and VISTA drives that page through Playwright.
It supports launching a dedicated Chromium, a persistent profile for logins,
or attaching to an already-running Chromium over CDP.
"""

from __future__ import annotations

import concurrent.futures
import io
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

from PIL import Image

PROTOCOL = "browser-cloudphone"
DEFAULT_MAX_DECISIONS = 200
MAX_FRAMES_PER_DECISION = 8
DEFAULT_VIEWPORT = (430, 932)
DEFAULT_SETTLE_MS = 1_000
DEFAULT_FRAME_INTERVAL_MS = 250
DEFAULT_TIMEOUT_MS = 30_000


def redact_url(url: str | None) -> str | None:
    """Keep run artifacts useful without persisting session tokens."""
    if not url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<redacted>"
    if parts.scheme not in {"http", "https", "ws", "wss"}:
        return "<redacted>"
    netloc = parts.netloc
    if "@" in netloc:
        netloc = "<redacted>@" + netloc.rsplit("@", 1)[1]
    query = "<redacted>" if parts.query else ""
    return urlunsplit((parts.scheme, netloc, parts.path, query, ""))


@dataclass(frozen=True)
class Frame:
    """One immutable browser capture."""

    png: bytes
    width: int
    height: int

    @classmethod
    def from_png(cls, png: bytes) -> Frame:
        with Image.open(io.BytesIO(png)) as image:
            if image.format != "PNG":
                raise ValueError("Cloud-phone captures must be PNG")
            width, height = image.size
        return cls(png, width, height)


@dataclass(frozen=True)
class BrowserStep:
    """Frames are public evidence; state remains host-side."""

    frames: tuple[Frame, ...]
    state: Mapping[str, Any]

    @property
    def ended(self) -> bool:
        return bool(self.state.get("done"))

    @property
    def score_text(self) -> str | None:
        value = self.state.get("score_text")
        return value if isinstance(value, str) else None


class CloudPhoneRuntime(Protocol):
    """The browser operations the task session depends on."""

    def start(self) -> BrowserStep: ...

    def act(self, name: str, arguments: Mapping[str, Any]) -> BrowserStep: ...

    def close(self) -> None: ...


def _positive_int(value: int, label: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _nonnegative_int(value: int, label: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return value


class CloudPhoneBrowser:
    """Playwright Chromium driving one browser-hosted cloud phone.

    Playwright's sync API is thread-bound.  Tool handlers may be called from a
    transport thread, so every browser operation runs on one private worker.
    """

    def __init__(
        self,
        *,
        url: str | None,
        headless: bool = True,
        viewport_width: int = DEFAULT_VIEWPORT[0],
        viewport_height: int = DEFAULT_VIEWPORT[1],
        device_scale_factor: float = 1.0,
        mobile: bool = True,
        input_mode: str = "touch",
        capture_mode: str = "auto",
        capture_selector: str | None = None,
        settle_ms: int = DEFAULT_SETTLE_MS,
        login_wait_ms: int = 0,
        frame_count: int = 1,
        frame_interval_ms: int = DEFAULT_FRAME_INTERVAL_MS,
        done_selector: str | None = None,
        score_selector: str | None = None,
        storage_state: Path | None = None,
        user_data_dir: Path | None = None,
        cdp_url: str | None = None,
        ignore_https_errors: bool = False,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
    ) -> None:
        _positive_int(viewport_width, "viewport_width")
        _positive_int(viewport_height, "viewport_height")
        _positive_int(timeout_ms, "timeout_ms")
        _nonnegative_int(settle_ms, "settle_ms")
        _nonnegative_int(login_wait_ms, "login_wait_ms")
        _nonnegative_int(frame_interval_ms, "frame_interval_ms")
        if (
            type(frame_count) is not int
            or not 1 <= frame_count <= MAX_FRAMES_PER_DECISION
        ):
            raise ValueError(f"frame_count must be in 1..{MAX_FRAMES_PER_DECISION}")
        if input_mode not in {"touch", "mouse"}:
            raise ValueError("input_mode must be touch or mouse")
        if capture_mode not in {"auto", "page", "element"}:
            raise ValueError("capture_mode must be auto, page, or element")
        if capture_mode == "element" and not capture_selector:
            raise ValueError("capture_mode=element requires capture_selector")
        if storage_state is not None and user_data_dir is not None:
            raise ValueError("storage_state and user_data_dir are mutually exclusive")
        if cdp_url is not None and user_data_dir is not None:
            raise ValueError("cdp_url and user_data_dir are mutually exclusive")
        if url is None and cdp_url is None:
            raise ValueError("url or cdp_url is required")
        if device_scale_factor <= 0:
            raise ValueError("device_scale_factor must be positive")

        self.url = url
        self.headless = headless
        self.viewport_width = viewport_width
        self.viewport_height = viewport_height
        self.device_scale_factor = device_scale_factor
        self.mobile = mobile
        self.input_mode = input_mode
        self.capture_mode = capture_mode
        self.capture_selector = capture_selector
        self.settle_ms = settle_ms
        self.login_wait_ms = login_wait_ms
        self.frame_count = frame_count
        self.frame_interval_ms = frame_interval_ms
        self.done_selector = done_selector
        self.score_selector = score_selector
        self.storage_state = storage_state
        self.user_data_dir = user_data_dir
        self.cdp_url = cdp_url
        self.ignore_https_errors = ignore_https_errors
        self.timeout_ms = timeout_ms

        self.errors: list[str] = []
        self.browser_version: str | None = None
        self._worker: concurrent.futures.ThreadPoolExecutor | None = (
            concurrent.futures.ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="cloudphone-browser"
            )
        )
        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None
        self._capture_locator = None
        self._cdp_session = None
        self._owns_browser = False
        self._owns_context = False
        self._owns_page = False
        self._last_capture_size: tuple[int, int] | None = None
        self._last_capture_box: dict[str, float] | None = None
        try:
            self._run(self._launch)
        except BaseException:
            self.close()
            raise

    def _run(self, operation, *args):
        if self._worker is None:
            raise RuntimeError("The cloud-phone browser has been closed")
        return self._worker.submit(operation, *args).result()

    # -- lifecycle ---------------------------------------------------------

    def _launch(self) -> None:
        from playwright.sync_api import sync_playwright

        self._playwright = sync_playwright().start()
        context_options = {
            "viewport": {
                "width": self.viewport_width,
                "height": self.viewport_height,
            },
            "device_scale_factor": self.device_scale_factor,
            "has_touch": self.input_mode == "touch",
            "is_mobile": self.mobile,
            "ignore_https_errors": self.ignore_https_errors,
        }

        if self.cdp_url:
            self._browser = self._playwright.chromium.connect_over_cdp(self.cdp_url)
            contexts = self._browser.contexts
            if contexts:
                self._context = contexts[0]
            else:
                self._context = self._browser.new_context(**context_options)
                self._owns_context = True
            pages = self._context.pages
            if pages:
                self._page = pages[0]
            else:
                self._page = self._context.new_page()
                self._owns_page = True
        elif self.user_data_dir is not None:
            self._context = self._playwright.chromium.launch_persistent_context(
                str(self.user_data_dir),
                headless=self.headless,
                **context_options,
            )
            self._owns_context = True
            pages = self._context.pages
            self._page = pages[0] if pages else self._context.new_page()
            self._owns_page = not pages
        else:
            self._browser = self._playwright.chromium.launch(headless=self.headless)
            self._owns_browser = True
            if self.storage_state is not None:
                if not self.storage_state.is_file():
                    raise FileNotFoundError(
                        f"Storage state file does not exist: {self.storage_state}"
                    )
                context_options["storage_state"] = str(self.storage_state)
            self._context = self._browser.new_context(**context_options)
            self._owns_context = True
            self._page = self._context.new_page()
            self._owns_page = True

        assert self._page is not None
        self._page.set_default_timeout(self.timeout_ms)
        self._page.on("pageerror", lambda error: self.errors.append(str(error)))
        self._page.on(
            "console",
            lambda message: (
                self.errors.append(f"console.{message.type}: {message.text}")
                if message.type == "error"
                else None
            ),
        )
        self._page.on(
            "requestfailed",
            lambda request: self.errors.append(
                "requestfailed: "
                f"{request.method} {redact_url(request.url)} {request.failure}"
            ),
        )
        if self._browser is not None:
            self.browser_version = self._browser.version
        elif self._context is not None and self._context.browser is not None:
            self.browser_version = self._context.browser.version

        if self.url:
            self._page.goto(
                self.url,
                wait_until="domcontentloaded",
                timeout=self.timeout_ms,
            )
        self._page.wait_for_load_state("domcontentloaded", timeout=self.timeout_ms)
        self._wait(self.login_wait_ms + self.settle_ms)
        self._find_capture_target()

    def close(self) -> None:
        if self._worker is None:
            return
        try:
            self._run(self._close)
        finally:
            self._worker.shutdown(wait=True)
            self._worker = None

    def _close(self) -> None:
        for closer in (
            lambda: self._page.close() if self._owns_page and self._page else None,
            lambda: (
                self._context.close() if self._owns_context and self._context else None
            ),
            lambda: (
                self._browser.close() if self._owns_browser and self._browser else None
            ),
            lambda: self._playwright.stop() if self._playwright else None,
        ):
            try:
                closer()
            except Exception:
                pass
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None
        self._capture_locator = None
        self._cdp_session = None

    # -- capture -----------------------------------------------------------

    def _find_capture_target(self) -> None:
        if self.capture_mode == "page":
            self._capture_locator = None
            return
        if self.capture_selector:
            self._capture_locator = self._find_locator(self.capture_selector)
            if self._capture_locator is None:
                raise RuntimeError(
                    f"Capture selector did not match a visible element: "
                    f"{self.capture_selector}"
                )
            return
        if self.capture_mode == "element":
            raise RuntimeError("capture_mode=element requires capture_selector")
        # Auto mode picks the largest visible canvas/video in the page or its
        # iframes.  A selector is still recommended for pages with decorations.
        best = None
        best_area = 0.0
        for frame in self._page.frames:
            try:
                candidates = frame.evaluate(
                    """
                    () => [...document.querySelectorAll('canvas, video')].map(
                        (el, index) => {
                            const r = el.getBoundingClientRect();
                            const s = getComputedStyle(el);
                            return {
                                index,
                                width: r.width,
                                height: r.height,
                                visible: s.display !== 'none' &&
                                    s.visibility !== 'hidden' &&
                                    r.width > 0 && r.height > 0
                            };
                        })
                    """
                )
            except Exception:
                continue
            for candidate in candidates:
                area = float(candidate["width"]) * float(candidate["height"])
                if candidate["visible"] and area > best_area:
                    best = frame.locator("canvas, video").nth(candidate["index"])
                    best_area = area
        self._capture_locator = best

    def _find_locator(self, selector: str):
        for frame in self._page.frames:
            try:
                locator = frame.locator(selector).first
                if locator.count() and locator.is_visible():
                    return locator
            except Exception:
                continue
        return None

    def _capture_one(self) -> Frame:
        if self._capture_locator is None:
            png = self._page.screenshot(full_page=False)
            frame = Frame.from_png(png)
            viewport = self._page.viewport_size or {
                "width": self.viewport_width,
                "height": self.viewport_height,
            }
            self._last_capture_size = (frame.width, frame.height)
            self._last_capture_box = {
                "x": 0.0,
                "y": 0.0,
                "width": float(viewport["width"]),
                "height": float(viewport["height"]),
            }
            return frame
        box = self._capture_locator.bounding_box()
        if box is None:
            raise RuntimeError("The capture element is no longer visible")
        png = self._capture_locator.screenshot()
        frame = Frame.from_png(png)
        self._last_capture_size = (frame.width, frame.height)
        self._last_capture_box = {
            "x": float(box["x"]),
            "y": float(box["y"]),
            "width": float(box["width"]),
            "height": float(box["height"]),
        }
        return frame

    def _capture_frames(self) -> tuple[Frame, ...]:
        frames = []
        for index in range(self.frame_count):
            if index:
                self._wait(self.frame_interval_ms)
            frames.append(self._capture_one())
        return tuple(frames)

    # -- public actions ----------------------------------------------------

    def start(self) -> BrowserStep:
        return self._run(self._start)

    def _start(self) -> BrowserStep:
        self._wait(self.settle_ms)
        frames = self._capture_frames()
        return BrowserStep(frames, self._state())

    def act(self, name: str, arguments: Mapping[str, Any]) -> BrowserStep:
        return self._run(self._act, name, dict(arguments))

    def _act(self, name: str, arguments: Mapping[str, Any]) -> BrowserStep:
        self._apply_action(name, arguments)
        self._wait(self.settle_ms)
        frames = self._capture_frames()
        return BrowserStep(frames, self._state())

    def _apply_action(self, name: str, arguments: Mapping[str, Any]) -> None:
        if name == "tap":
            self._tap(
                int(arguments["x"]),
                int(arguments["y"]),
                int(arguments.get("duration_ms", 0)),
            )
        elif name == "swipe":
            self._swipe(
                int(arguments["x1"]),
                int(arguments["y1"]),
                int(arguments["x2"]),
                int(arguments["y2"]),
                int(arguments.get("duration_ms", 300)),
                int(arguments.get("steps", 10)),
            )
        elif name == "key":
            self._page.keyboard.press(str(arguments["key"]))
        elif name == "text":
            self._page.keyboard.type(str(arguments["text"]))
            if arguments.get("press_enter"):
                self._page.keyboard.press("Enter")
        elif name == "wait":
            self._wait(int(arguments.get("ms", 1000)))
        elif name == "reload":
            self._page.reload(wait_until="domcontentloaded", timeout=self.timeout_ms)
            self._page.wait_for_load_state("domcontentloaded", timeout=self.timeout_ms)
            self._find_capture_target()
        else:
            raise ValueError(f"Unknown cloud-phone action: {name}")

    # -- input -------------------------------------------------------------

    def _to_page_point(self, x: int, y: int) -> tuple[float, float]:
        if self._last_capture_box is None or self._last_capture_size is None:
            raise RuntimeError("No capture is available for coordinate mapping")
        width, height = self._last_capture_size
        box = self._last_capture_box
        scale_x = width / box["width"] if box["width"] else 1.0
        scale_y = height / box["height"] if box["height"] else 1.0
        return box["x"] + x / scale_x, box["y"] + y / scale_y

    def _touch(self, kind: str, x: float, y: float) -> None:
        if self._cdp_session is None:
            self._cdp_session = self._context.new_cdp_session(self._page)
        point = {
            "x": x,
            "y": y,
            "radiusX": 1,
            "radiusY": 1,
            "force": 1,
            "id": 0,
        }
        self._cdp_session.send(
            "Input.dispatchTouchEvent",
            {"type": kind, "touchPoints": [point] if kind != "touchEnd" else []},
        )

    def _tap(self, x: int, y: int, duration_ms: int) -> None:
        px, py = self._to_page_point(x, y)
        duration_ms = max(0, min(duration_ms, 10_000))
        if self.input_mode == "touch":
            self._touch("touchStart", px, py)
            self._wait(duration_ms)
            self._touch("touchEnd", px, py)
        else:
            self._page.mouse.click(px, py, delay=duration_ms)

    def _swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int,
        steps: int,
    ) -> None:
        duration_ms = max(50, min(duration_ms, 10_000))
        steps = max(1, min(steps, 100))
        sx, sy = self._to_page_point(x1, y1)
        ex, ey = self._to_page_point(x2, y2)
        if self.input_mode == "touch":
            self._touch("touchStart", sx, sy)
            for index in range(1, steps + 1):
                ratio = index / steps
                self._touch(
                    "touchMove",
                    sx + (ex - sx) * ratio,
                    sy + (ey - sy) * ratio,
                )
                self._wait(duration_ms / steps)
            self._touch("touchEnd", ex, ey)
        else:
            self._page.mouse.move(sx, sy)
            self._page.mouse.down()
            for index in range(1, steps + 1):
                ratio = index / steps
                self._page.mouse.move(
                    sx + (ex - sx) * ratio,
                    sy + (ey - sy) * ratio,
                )
                self._wait(duration_ms / steps)
            self._page.mouse.up()

    @staticmethod
    def _wait(milliseconds: int | float) -> None:
        if milliseconds > 0:
            time.sleep(milliseconds / 1000.0)

    # -- state -------------------------------------------------------------

    def _state(self) -> dict[str, Any]:
        state: dict[str, Any] = {
            "url": redact_url(self._page.url),
            "title": self._page.title(),
            "done": False,
            "score_text": None,
        }
        if self.done_selector:
            locator = self._find_locator(self.done_selector)
            try:
                state["done"] = bool(locator and locator.is_visible())
            except Exception:
                state["done"] = False
        if self.score_selector:
            locator = self._find_locator(self.score_selector)
            try:
                state["score_text"] = locator.inner_text() if locator else None
            except Exception:
                state["score_text"] = None
        return state
