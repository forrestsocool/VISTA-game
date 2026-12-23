"""Generic browser-hosted cloud-phone runtime.

The adapter is deliberately environment-neutral: a cloud-phone vendor exposes
its device as a normal web page, and VISTA drives that page through Playwright.
It supports launching a dedicated Chromium, a persistent profile for logins,
or attaching to an already-running Chromium over CDP.
"""

from __future__ import annotations

import base64
import concurrent.futures
import io
import math
import os
import random
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit, urlunsplit

from PIL import Image, ImageChops

PROTOCOL = "browser-cloudphone"
DEFAULT_MAX_DECISIONS = 0
MAX_FRAMES_PER_DECISION = 8
DEFAULT_VIEWPORT = (430, 932)
DEFAULT_SETTLE_MS = 1_000
DEFAULT_FRAME_INTERVAL_MS = 250
DEFAULT_TIMEOUT_MS = 30_000
MAX_CAPTURE_PIXELS = 640 * 360
_CAPTURE_MIME_TYPES = {
    "png": "image/png",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
}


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
    mime_type: str = "image/png"

    @classmethod
    def from_png(cls, png: bytes) -> Frame:
        with Image.open(io.BytesIO(png)) as image:
            if image.format != "PNG":
                raise ValueError("Cloud-phone captures must be PNG")
            width, height = image.size
        return cls(png, width, height, "image/png")

    @classmethod
    def from_bytes(cls, data: bytes) -> Frame:
        with Image.open(io.BytesIO(data)) as image:
            mime = Image.MIME.get(image.format or "")
            if mime not in _CAPTURE_MIME_TYPES.values():
                raise ValueError("Cloud-phone captures must be PNG, JPEG, or WebP")
            width, height = image.size
        return cls(data, width, height, mime)


def _configured_jpeg_quality() -> int | None:
    raw = os.getenv("VISTA_CAPTURE_JPEG_QUALITY")
    if not raw:
        return None
    try:
        quality = int(raw)
    except ValueError:
        return None
    return max(40, min(quality, 95)) if quality > 0 else None


def _configured_capture_format() -> str | None:
    value = os.getenv("VISTA_CAPTURE_FORMAT", "").strip().lower()
    return value if value in _CAPTURE_MIME_TYPES else None


def _configured_max_pixels() -> int:
    try:
        value = int(os.getenv("VISTA_CAPTURE_MAX_PIXELS", ""))
    except ValueError:
        return MAX_CAPTURE_PIXELS
    return value if value > 0 else MAX_CAPTURE_PIXELS


def _encode_capture_image(
    image: Image.Image,
    image_format: str,
    quality: int | None,
    *,
    optimize_jpeg: bool = False,
) -> Frame:
    output = io.BytesIO()
    if image_format == "webp":
        image.save(output, format="WEBP", quality=quality or 65, method=4)
    elif image_format == "jpeg":
        image.save(
            output, format="JPEG", quality=75 if quality is None else quality,
            optimize=optimize_jpeg,
        )
    else:
        image.save(output, format="PNG")
    return Frame(
        output.getvalue(), image.width, image.height, _CAPTURE_MIME_TYPES[image_format]
    )


def normalize_capture_frame(
    frame: Frame,
    *,
    jpeg_quality: int | None = None,
    image_format: str | None = None,
    max_pixels: int | None = None,
) -> Frame:
    """Keep captures small enough for reliable model image input.

    Browser DPR and window changes can double the screenshot dimensions without
    changing the game. Normalizing the pixel budget keeps the model-visible
    coordinate space stable while preserving the capture aspect ratio.
    """

    if jpeg_quality is None:
        jpeg_quality = _configured_jpeg_quality()
    if image_format is None:
        image_format = _configured_capture_format()
    elif image_format not in _CAPTURE_MIME_TYPES:
        raise ValueError("image_format must be webp, jpeg, or png")
    if image_format is None and jpeg_quality is not None:
        image_format = "jpeg"
    if max_pixels is None:
        max_pixels = _configured_max_pixels()
    else:
        _positive_int(max_pixels, "max_pixels")
    target_mime = _CAPTURE_MIME_TYPES[image_format] if image_format is not None else None
    pixels = frame.width * frame.height
    needs_resize = pixels > max_pixels
    if (
        not needs_resize
        and image_format != "webp"
        and (target_mime is None or frame.mime_type == target_mime)
    ):
        return frame
    width, height = frame.width, frame.height
    if needs_resize:
        scale = (max_pixels / pixels) ** 0.5
        width = max(1, round(frame.width * scale))
        height = max(1, round(frame.height * scale))
    with Image.open(io.BytesIO(frame.png)) as image:
        rgb = image.convert("RGB")
        if needs_resize:
            rgb = rgb.resize((width, height), Image.Resampling.LANCZOS)
    return _encode_capture_image(
        rgb, image_format or "png", jpeg_quality, optimize_jpeg=True
    )


def capture_native_video(locator: Any, *, monitor=False, png_transfer=False) -> Frame | None:
    """Read the video at decoded resolution in its on-page orientation."""
    try:
        data_url = locator.evaluate(
            """
            (video, mode) => {
                if (!(video instanceof HTMLVideoElement) || video.readyState < 2) {
                    return null;
                }
                const style = getComputedStyle(video);
                const box = video.getBoundingClientRect();
                if (style.visibility !== 'visible' || box.width <= 0 || box.height <= 0) {
                    return null;
                }

                const transform = new DOMMatrixReadOnly(
                    style.transform === 'none' ? undefined : style.transform
                );
                // Only rectilinear transforms map directly back onto the CSS box.
                const angle = Math.atan2(transform.b, transform.a);
                const quarterTurn = Math.round(angle / (Math.PI / 2));
                const determinant = transform.a * transform.d - transform.b * transform.c;
                const skew = Math.sin(angle) * transform.d + Math.cos(angle) * transform.c;
                if (!transform.is2D || determinant <= 0 || Math.abs(skew) > 0.001 ||
                    Math.abs(angle - quarterTurn * Math.PI / 2) > 0.001 ||
                    box.width <= box.height) {
                    return null;
                }

                const {videoWidth, videoHeight} = video;
                const sideways = quarterTurn % 2 !== 0;
                const width = sideways ? videoHeight : videoWidth;
                const height = sideways ? videoWidth : videoHeight;
                if (videoWidth <= 0 || videoHeight <= 0 || width <= height) {
                    return null;
                }

                const canvas = document.createElement('canvas');
                canvas.width = width;
                canvas.height = height;
                const ctx = canvas.getContext('2d', {alpha: false});
                ctx.translate(width / 2, height / 2);
                ctx.rotate(quarterTurn * Math.PI / 2);
                ctx.drawImage(video, -videoWidth / 2, -videoHeight / 2);
                if (mode === "monitor") {
                    if (!video.currentTime || video.paused ||
                        video.currentTime === video.__vistaLastSample) return null;
                    video.__vistaLastSample = video.currentTime;
                    return canvas.toDataURL('image/jpeg', .94);
                }
                if (mode === "png") return canvas.toDataURL("image/png");
                const webp = canvas.toDataURL('image/webp', 1);
                return webp.startsWith('data:image/webp;')
                    ? webp : canvas.toDataURL('image/jpeg', 1);
            }
            """,
            *(["monitor"] if monitor else ["png"] if png_transfer else []),
            timeout=400 if monitor else 2000,
        )
        if not isinstance(data_url, str):
            return None
        header, _, data = data_url.partition(",")
        if header not in {"data:image/webp;base64", "data:image/jpeg;base64"} and not (
            png_transfer and header == "data:image/png;base64"
        ):
            return None
        frame = Frame.from_bytes(base64.b64decode(data, validate=True))
        return frame if frame.width > frame.height else None
    except Exception:
        return None


def capture_surface(
    cdp: Any,
    viewport: Mapping[str, float],
    box: Mapping[str, float] | None,
    *,
    jpeg_quality: int | None,
    pixel_budget: int | None = MAX_CAPTURE_PIXELS,
    image_format: str | None = None,
) -> tuple[Frame, dict[str, float]]:
    """Capture without a CDP clip. Concurrent clipped captures on the same
    target can leave Chromium's layout viewport set to the clip dimensions.
    Crop in host memory and map the exact returned pixels back to CSS.
    """
    shot = cdp.send(
        "Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False}
    )
    with Image.open(io.BytesIO(base64.b64decode(shot["data"]))) as surface:
        sx = surface.width / viewport["width"]
        sy = surface.height / viewport["height"]
        rect = (0, 0, surface.width, surface.height)
        if box is not None:
            left = max(0, round(box["x"] * sx))
            top = max(0, round(box["y"] * sy))
            right = min(surface.width, round((box["x"] + box["width"]) * sx))
            bottom = min(surface.height, round((box["y"] + box["height"]) * sy))
            if left < right and top < bottom:
                rect = (left, top, right, bottom)
        left, top, right, bottom = rect
        mapped = {
            "x": left / sx,
            "y": top / sy,
            "width": (right - left) / sx,
            "height": (bottom - top) / sy,
        }
        cropped = surface.crop(rect).convert("RGB")
    if pixel_budget and cropped.width * cropped.height > pixel_budget:
        scale = (pixel_budget / (cropped.width * cropped.height)) ** 0.5
        cropped = cropped.resize(
            (
                max(1, round(cropped.width * scale)),
                max(1, round(cropped.height * scale)),
            ),
            Image.Resampling.LANCZOS,
        )
    image_format = image_format or ("png" if jpeg_quality is None else "jpeg")
    return _encode_capture_image(cropped, image_format, jpeg_quality), mapped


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


def _input_points(name: str, args: Mapping[str, Any]) -> list[tuple[int, int]]:
    if name == "tap_sequence":
        return [(int(s["x"]), int(s["y"])) for s in args["steps"]]
    if name in {"swipe", "long_press_drag"}:
        return [(int(args[f"x{i}"]), int(args[f"y{i}"])) for i in (1, 2)]
    if name in {"tap", "long_press"}:
        return [(int(args["x"]), int(args["y"]))]
    return []


def _target_changed(
    before: Frame, live: Frame, points: list[tuple[int, int]], *, after_swipe: bool = False
) -> bool:
    """Veto major changes at the intended control, ignoring motion elsewhere."""
    if (before.width, before.height) != (live.width, live.height):
        return True
    with Image.open(io.BytesIO(before.png)) as old, Image.open(io.BytesIO(live.png)) as new:
        for x, y in points:
            box = (
                max(0, x - 36), max(0, y - 36),
                min(live.width, x + 36), min(live.height, y + 36),
            )
            a = old.crop(box).convert("L").resize((12, 12))
            b = new.crop(box).convert("L").resize((12, 12))
            # Ignore compression noise, highlights and small counter changes.
            if sum(ImageChops.difference(a, b).histogram()[35:]) > 0.6 * 144:
                return True
            if after_swipe:
                # Identical buttons can belong to different rows as a list coasts.
                row = (
                    max(0, x - 300), max(0, y - 68),
                    min(live.width, x + 300), min(live.height, y + 68),
                )
                a = old.crop(row).convert("L").resize((100, 32))
                b = new.crop(row).convert("L").resize((100, 32))
                if sum(ImageChops.difference(a, b).histogram()[25:]) > 0.18 * 3200:
                    return True
    return False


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
        self._page_url_match = os.getenv("VISTA_PAGE_URL_MATCH", "").strip() or None
        self._redfinger_pad_name = (
            os.getenv("VISTA_REDFINGER_PAD_NAME", "").strip() or None
        )
        self._recovery_url: str | None = None
        self._last_capture_size: tuple[int, int] | None = None
        self._shown_frame: Frame | None = None
        self._last_capture_box: dict[str, float] | None = None
        self._last_window_repair = -float("inf")
        self._last_redfinger_reconnect = -float("inf")
        self._capture_diagnostics: dict[str, Any] | None = None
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
                picked = self._select_live_page(pages)
                if picked is None:
                    raise RuntimeError(
                        f"No open browser tab matched VISTA_PAGE_URL_MATCH={self._page_url_match!r}"
                    )
                self._page = picked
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
        self._bind_page(self._page)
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
        self._recovery_url = self._compute_recovery_url()
        self._wait(self.login_wait_ms + self.settle_ms)
        self._maybe_reconnect_redfinger()
        self._find_capture_target()

    def _bind_page(self, page: Any) -> None:
        self._cdp_session = None
        self._page = page
        self._capture_locator = None
        page.set_default_timeout(self.timeout_ms)
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.on(
            "console",
            lambda message: (
                self.errors.append(f"console.{message.type}: {message.text}")
                if message.type == "error"
                else None
            ),
        )
        page.on(
            "requestfailed",
            lambda request: self.errors.append(
                "requestfailed: "
                f"{request.method} {redact_url(request.url)} {request.failure}"
            ),
        )

    def _compute_recovery_url(self) -> str | None:
        if self.url:
            return self.url
        url = (self._page.url or "") if self._page is not None else ""
        if not url or url.startswith("about:"):
            return None
        parsed = urlsplit(url)
        if parsed.hostname and "gc.com.cn" in parsed.hostname:
            return f"{parsed.scheme}://{parsed.netloc}/webapp/"
        return url

    def _select_live_page(self, pages: list[Any]) -> Any | None:
        live = [p for p in pages if not p.is_closed()]
        if not live:
            return None
        if self._page_url_match:
            return next(
                (p for p in live if self._page_url_match in (p.url or "")),
                None,
            )
        return next(
            (p for p in live if "player-window" in (p.url or "")),
            live[0],
        )

    def _reopen_redfinger_pad(self) -> Any | None:
        """Reopen a specific Redfinger pad from /webapp/ when isolated by pad name."""
        pad_name = getattr(self, "_redfinger_pad_name", None)
        if (
            self._context is None
            or not pad_name
            or not self._recovery_url
            or "gc.com.cn/webapp" not in self._recovery_url
        ):
            return None
        pages = [p for p in self._context.pages if not p.is_closed()]
        webapp = next(
            (p for p in pages if (p.url or "").rstrip("/").endswith("/webapp")),
            None,
        )
        created_webapp = False
        if webapp is None:
            webapp = self._context.new_page()
            created_webapp = True
            webapp.goto(
                self._recovery_url,
                wait_until="domcontentloaded",
                timeout=self.timeout_ms,
            )
        try:
            webapp.bring_to_front()
            webapp.wait_for_selector(".pad-item.item", timeout=15_000)
            close = webapp.locator(".daily-notice-modal .close-btn")
            if close.count():
                try:
                    close.first.click(timeout=2_000)
                    webapp.wait_for_timeout(400)
                except Exception:
                    pass
            cards = webapp.locator(".pad-item.item")
            target = None
            for idx in range(cards.count()):
                card = cards.nth(idx)
                try:
                    text = card.inner_text()
                except Exception:
                    continue
                lines = [
                    line.strip().lower() for line in text.splitlines() if line.strip()
                ]
                if pad_name.lower() in lines:
                    target = card
                    break
            if target is None:
                return None
            target.locator(".func").click()
            webapp.wait_for_timeout(800)
            start = webapp.get_by_text("开始控制", exact=True)
            if start.count():
                start.first.click()
            webapp.wait_for_timeout(8_000)
            return self._select_live_page(list(self._context.pages))
        except Exception:
            return None
        finally:
            if created_webapp and not webapp.is_closed():
                try:
                    webapp.close()
                except Exception:
                    pass

    def _ensure_live_page(self) -> bool:
        """Recover the stream or replace the current page when needed."""
        page_url_match = getattr(self, "_page_url_match", None)
        if self._page is not None and not self._page.is_closed():
            if not page_url_match or page_url_match in (self._page.url or ""):
                reconnected = self._maybe_reconnect_redfinger()
                if reconnected:
                    self._find_capture_target()
                return reconnected
        if self._context is None:
            raise RuntimeError("The cloud-phone browser context is unavailable")
        chosen = self._select_live_page(list(self._context.pages))
        if chosen is not None:
            self._bind_page(chosen)
            self._maybe_reconnect_redfinger()
            self._find_capture_target()
            return True
        pad_name = getattr(self, "_redfinger_pad_name", None)
        if pad_name:
            reopened = self._reopen_redfinger_pad()
            if reopened is not None:
                self._bind_page(reopened)
                self._maybe_reconnect_redfinger()
                self._find_capture_target()
                return True
            raise RuntimeError(
                "Could not reopen Redfinger pad "
                f"{pad_name!r} matching {page_url_match!r}"
            )
        if self._recovery_url:
            page = self._context.new_page()
            self._owns_page = True
            self._bind_page(page)
            page.goto(
                self._recovery_url,
                wait_until="domcontentloaded",
                timeout=self.timeout_ms,
            )
            self._wait(max(self.settle_ms, 2_000))
            self._maybe_reconnect_redfinger()
            self._find_capture_target()
            return True
        raise RuntimeError(
            "The cloud-phone browser page closed and no recovery URL is known"
        )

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

    def _repair_player_window(self, viewport: dict, box: dict) -> bool:
        """Restore a managed landscape popup only when its native window shrank."""
        if (
            not self._redfinger_pad_name
            or not self.cdp_url
            or self._page.viewport_size is not None
            or urlsplit(self._page.url).hostname != "h5app.gc.com.cn"
            or not urlsplit(self._page.url).path.endswith("/player-window")
            or self.viewport_width <= self.viewport_height
            or viewport["width"] <= viewport["height"]
            or box["width"] <= box["height"]
            or (
                viewport["width"] >= self.viewport_width * 0.96
                and viewport["height"] >= self.viewport_height * 0.96
            )
            or time.monotonic() - self._last_window_repair < 5
        ):
            return False
        self._last_window_repair = time.monotonic()
        if self._cdp_session is None:
            self._cdp_session = self._context.new_cdp_session(self._page)
        window = self._cdp_session.send("Browser.getWindowForTarget")
        bounds = window["bounds"]
        if bounds.get("windowState") != "normal":
            return False
        # A stale screenshot override can make outer-minus-inner much larger
        # than the actual browser chrome. Restore native *content* dimensions.
        self._cdp_session.send("Emulation.clearDeviceMetricsOverride")
        self._cdp_session.send(
            "Browser.setContentsSize",
            {
                "windowId": window["windowId"],
                "width": self.viewport_width,
                "height": self.viewport_height,
            },
        )
        return True

    def _capture_one(self) -> Frame:
        self._capture_diagnostics = None
        jpeg_quality = _configured_jpeg_quality()
        image_format = _configured_capture_format()
        max_pixels = _configured_max_pixels()
        shot_kwargs: dict[str, Any] = (
            {"type": "jpeg", "quality": jpeg_quality}
            if jpeg_quality is not None and image_format in {None, "jpeg"}
            else {}
        )
        viewport = self._page.viewport_size or self._page.evaluate(
            "() => ({width: innerWidth, height: innerHeight})"
        )
        # A reopened player can still be loading when we first look for video.
        # Retry only while auto capture is falling back to the whole player.
        if self._capture_locator is None and self._redfinger_pad_name and self.capture_mode == "auto":
            self._find_capture_target()
        box = None
        if self._capture_locator is not None:
            try:
                box = self._capture_locator.bounding_box()
            except Exception:
                pass
            if box is None:
                self._find_capture_target()
                if self._capture_locator is not None:
                    box = self._capture_locator.bounding_box()
                    if box is None:
                        raise RuntimeError("The capture element is no longer visible")

        if self.cdp_url and box is not None and self._repair_player_window(viewport, box):
            self._capture_diagnostics = {
                "repair_from_viewport": viewport,
                "repair_from_box": box,
            }
            self._page.wait_for_timeout(250)
            viewport = self._page.evaluate(
                "() => ({width: innerWidth, height: innerHeight})"
            )
            box = self._capture_locator.bounding_box()

        try_native = box is not None and os.getenv("VISTA_CAPTURE_NATIVE_VIDEO") == "1"
        # Use a cheaper lossless intermediate on local CDP. The final WebP
        # quality, coordinate space and target recheck remain unchanged.
        frame = None
        if try_native:
            frame = capture_native_video(
                self._capture_locator,
                png_transfer=image_format == "webp" and os.getenv("VISTA_CAPTURE_PNG_TRANSFER") == "1",
            )
        if frame is not None:
            output_format = image_format or ("png" if jpeg_quality is None else "jpeg")
            frame = normalize_capture_frame(
                frame,
                jpeg_quality=jpeg_quality,
                image_format=output_format,
                max_pixels=max_pixels,
            )
        elif self.cdp_url and not try_native:
            if self._cdp_session is None:
                self._cdp_session = self._context.new_cdp_session(self._page)
            frame, box = capture_surface(
                self._cdp_session,
                viewport,
                box,
                jpeg_quality=jpeg_quality,
                pixel_budget=max_pixels,
                image_format=image_format,
            )
        else:
            if box is None:
                raw = self._page.screenshot(full_page=False, **shot_kwargs)
                box = {"x": 0, "y": 0, **viewport}
            else:
                raw = self._capture_locator.screenshot(**shot_kwargs)
                box = self._capture_locator.bounding_box() or box
            frame = normalize_capture_frame(
                Frame.from_bytes(raw),
                jpeg_quality=jpeg_quality,
                image_format=image_format,
                max_pixels=max_pixels,
            )
        self._capture_viewport = viewport
        previous = getattr(self, "_last_capture_size", None)
        if (
            self.cdp_url
            and self._redfinger_pad_name
            and self._capture_locator is not None
            and (previous != (frame.width, frame.height) or self._capture_diagnostics)
        ):
            details = self._capture_locator.evaluate(
                """el => ({
                outer: [window.outerWidth, window.outerHeight],
                video: [el.videoWidth || 0, el.videoHeight || 0],
                display_box: el.getBoundingClientRect().toJSON(),
                picture_in_picture: document.pictureInPictureElement === el
            })"""
            )
            self._capture_diagnostics = {**(self._capture_diagnostics or {}), **details}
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

    def survival_frame(self) -> Frame | None:
        """Read only live decoded video. Never reload or change the action reference."""
        return self._run(lambda: capture_native_video(self._capture_locator, monitor=True)
                         if self._capture_locator is not None else None)

    def survival_wait(self, milliseconds: int) -> BrowserStep:
        # Avoid an action settle and random jitter on every subinterval.
        # Leave the Playwright worker available for read-only video sampling.
        self._wait(milliseconds)
        def sample():
            recovered = self._ensure_live_page()
            self._shown_frame = self._capture_one()
            self._after_swipe = False
            state = self._state()
            if recovered:
                state["skipped"] = "stream recovered"
            return BrowserStep((self._shown_frame,), state)

        return self._run(sample)

    def _start(self) -> BrowserStep:
        self._wait(self.settle_ms)
        self._ensure_live_page()
        frames = self._capture_frames()
        self._shown_frame = frames[-1]
        self._after_swipe = False
        return BrowserStep(frames, self._state())

    def act(self, name: str, arguments: Mapping[str, Any]) -> BrowserStep:
        from .survival_probe import emit, fields
        emit("dispatch", action=name, args=fields(arguments))
        step = self._run(self._act, name, dict(arguments))
        emit("returned", skipped=step.state.get("skipped"), ended=step.ended,
             frame=step.frames[-1].png if step.frames else None)
        return step

    input_allowed = None

    def _act(self, name: str, arguments: Mapping[str, Any]) -> BrowserStep:
        recovered = self._ensure_live_page()
        skipped = "stream recovered" if recovered else ""
        recheck = os.getenv("VISTA_RECHECK_TARGET") == "1"
        if not skipped and (shown := self._shown_frame) and (points := _input_points(name, arguments)):
            if any(not (0 <= x < shown.width and 0 <= y < shown.height) for x, y in points):
                skipped = "coordinates outside the screenshot"
            elif recheck and name == "tap_sequence" and (
                len(points) != 2 or math.dist(*points) > 12
                or arguments["steps"][0].get("delay_ms", 400) > 350
            ):
                skipped = "use separate taps with fresh screenshots except for a quick double-tap"
            elif recheck:
                live = self._capture_one()
                if _target_changed(shown, live, points, after_swipe=self._after_swipe):
                    self._shown_frame = live
                    return BrowserStep((live,), {**self._state(), "skipped": "target changed"})
        # A manual pause can arrive during the target recheck or while
        # waiting for the browser thread. Never publish that stale input.
        if not skipped and name != "wait" and self.input_allowed and not self.input_allowed():
            skipped = "control changed"
        self._after_swipe = not skipped and name == "swipe"
        if not skipped:
            skipped = self._apply_action(name, arguments) or ""
            settle = self.settle_ms
            if recheck and self._after_swipe and settle:
                settle = max(settle, 1_200)
            self._wait(self._jitter_ms(settle, pct=0.15, minimum=0))
        frames = self._capture_frames()
        self._shown_frame = frames[-1]
        state = self._state()
        if skipped:
            state["skipped"] = skipped
        return BrowserStep(frames, state)

    def _apply_action(self, name: str, arguments: Mapping[str, Any]) -> str | None:
        if name == "tap":
            self._tap(
                int(arguments["x"]),
                int(arguments["y"]),
                int(arguments.get("duration_ms", 0)),
            )
        elif name == "long_press":
            self._tap(
                int(arguments["x"]),
                int(arguments["y"]),
                int(arguments.get("duration_ms", 900)),
                is_long_press=True,
            )
        elif name == "long_press_drag":
            self._swipe(
                int(arguments["x1"]),
                int(arguments["y1"]),
                int(arguments["x2"]),
                int(arguments["y2"]),
                int(arguments.get("duration_ms", 350)),
                int(arguments.get("steps", 10)),
                hold_ms=int(arguments.get("hold_ms", 500)),
            )
        elif name == "tap_sequence":
            steps = arguments.get("steps")
            if not isinstance(steps, list) or not (2 <= len(steps) <= 5):
                raise ValueError("tap_sequence requires 2 to 5 steps")
            for idx, step in enumerate(steps):
                if self.input_allowed and not self.input_allowed():
                    return "control changed during tap sequence"
                if not isinstance(step, Mapping):
                    raise ValueError("Each tap_sequence step must be an object")
                self._tap(int(step["x"]), int(step["y"]), 0)
                if idx < len(steps) - 1:
                    delay_ms = max(100, min(3_000, int(step.get("delay_ms", 400))))
                    self._wait(
                        self._jitter_ms(delay_ms, pct=0.25, minimum=80, maximum=3_500)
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
            key = str(arguments["key"])
            if self._is_redfinger() and self._redfinger_nav_key(key):
                return
            self._page.keyboard.press(key)
        elif name == "text":
            text = str(arguments["text"])
            if self._is_redfinger():
                self._redfinger_paste_text(text)
            else:
                delay = (
                    random.randint(40, 95) if self._humanize_enabled() else 0
                )
                self._page.keyboard.type(text, delay=delay)
            if arguments.get("press_enter"):
                self._page.keyboard.press("Enter")
        elif name == "wait":
            wait_ms = max(0, min(60_000, int(arguments.get("ms", 1000))))
            if wait_ms >= 500:
                wait_ms = self._jitter_ms(
                    wait_ms, pct=0.10, minimum=250, maximum=60_000
                )
            self._wait(wait_ms)
        elif name == "reload":
            if self._is_redfinger():
                return
            self._page.reload(wait_until="domcontentloaded", timeout=self.timeout_ms)
            self._page.wait_for_load_state("domcontentloaded", timeout=self.timeout_ms)
            self._find_capture_target()
        else:
            raise ValueError(f"Unknown cloud-phone action: {name}")

    def _is_redfinger(self) -> bool:
        return "h5app.gc.com.cn" in self._page.url

    def _maybe_reconnect_redfinger(self) -> bool:
        page = self._page
        url = urlsplit(page.url)
        if (
            url.hostname != "h5app.gc.com.cn"
            or not url.path.endswith("/player-window")
            or "padId" not in parse_qs(url.query)
            or time.monotonic() - self._last_redfinger_reconnect < 5
        ):
            return False

        from playwright.sync_api import Error

        try:
            visible = page.locator(":visible")
            error = page.get_by_text("连接云手机异常").and_(visible).first
            if not error.is_visible():
                return False
            button = page.get_by_role("button", name="尝试重连", exact=True)
            button = button.and_(visible).first
            if not button.is_visible():
                return False
            self._last_redfinger_reconnect = time.monotonic()
            button.click(timeout=1_000)
        except Error:
            # The popup can close or change while reconnect is being attempted.
            return False

        self._wait(1_500)
        return True

    def _redfinger_nav_key(self, key: str) -> bool:
        normalized = key.strip().lower()
        token = {
            "home": "op_home",
            "gohome": "op_home",
            "back": "op_back",
            "goback": "op_back",
            "browserback": "op_back",
            "escape": "op_back",
            "esc": "op_back",
            "recents": "op_task",
            "recent": "op_task",
            "appswitch": "op_task",
            "overview": "op_task",
            "task": "op_task",
            "tasks": "op_task",
        }.get(normalized)
        if token is None:
            return False
        selector = f'img.physics-btn[src*="{token}"]'
        for frame in self._page.frames:
            try:
                locator = frame.locator(selector)
                count = locator.count()
                for idx in range(count):
                    candidate = locator.nth(idx)
                    if candidate.is_visible():
                        candidate.click()
                        return True
            except Exception:
                continue
        return False

    def _redfinger_paste_text(self, text: str) -> None:
        for _ in range(24):
            self._page.keyboard.press("Backspace")
        clipboard = self._page.locator(".normal-col").filter(has_text="剪贴板").first
        if clipboard.count():
            clipboard.click()
            self._page.wait_for_timeout(300)
            new_entry = self._page.get_by_text("新建剪切板", exact=False)
            if new_entry.count():
                new_entry.first.click()
            inputs = self._page.locator("input[type=text]")
            if inputs.count():
                inputs.last.fill(text)
                copies = self._page.get_by_text("复制", exact=True)
                if copies.count():
                    copies.last.click()
                self._page.wait_for_timeout(300)
                self._page.keyboard.press("Escape")
                self._page.wait_for_timeout(300)
                self._page.keyboard.press("Control+V")
                return
        self._page.keyboard.type(text)

    # -- input -------------------------------------------------------------

    @staticmethod
    def _humanize_enabled() -> bool:
        raw = os.getenv("VISTA_HUMANIZE_INPUT", "1").strip().lower()
        return raw not in {"0", "false", "no", "off"}

    def _jitter_ms(
        self,
        ms: int,
        *,
        pct: float = 0.15,
        minimum: int = 0,
        maximum: int = 60_000,
    ) -> int:
        if ms <= 0 or not self._humanize_enabled():
            return max(minimum, min(maximum, ms))
        factor = random.uniform(1.0 - pct, 1.0 + pct)
        return max(minimum, min(maximum, int(round(ms * factor))))

    def _human_tap_hold_ms(
        self, duration_ms: int, *, is_long_press: bool = False
    ) -> int:
        if is_long_press:
            base = max(300, min(duration_ms if duration_ms > 0 else 900, 10_000))
            if not self._humanize_enabled():
                return base
            return max(
                250,
                min(10_000, int(round(base * random.uniform(0.85, 1.15)))),
            )
        base = max(0, min(duration_ms, 10_000))
        if not self._humanize_enabled():
            return base
        if base == 0:
            return int(round(random.triangular(45.0, 125.0, 75.0)))
        return max(40, min(10_000, int(round(base * random.uniform(0.85, 1.15)))))

    def _jitter_screen_point(
        self,
        x: float,
        y: float,
        *,
        sigma: float = 1.4,
        max_offset: float = 3.0,
    ) -> tuple[float, float]:
        if not self._humanize_enabled():
            return float(x), float(y)
        dx = max(-max_offset, min(max_offset, random.gauss(0.0, sigma)))
        dy = max(-max_offset, min(max_offset, random.gauss(0.0, sigma)))
        nx = float(x) + dx
        ny = float(y) + dy
        if self._last_capture_size is not None:
            width, height = self._last_capture_size
            nx = max(0.0, min(float(max(0, width - 1)), nx))
            ny = max(0.0, min(float(max(0, height - 1)), ny))
        return nx, ny

    def _to_page_point(self, x: float, y: float) -> tuple[float, float]:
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
        if self._humanize_enabled():
            rx = round(random.uniform(8.0, 15.0), 2)
            ry = round(random.uniform(8.0, 15.0), 2)
            force = round(random.uniform(0.45, 0.85), 2)
        else:
            rx = ry = 1
            force = 1
        point = {
            "x": x,
            "y": y,
            "radiusX": rx,
            "radiusY": ry,
            "force": force,
            "id": 0,
        }
        self._cdp_session.send(
            "Input.dispatchTouchEvent",
            {"type": kind, "touchPoints": [point] if kind != "touchEnd" else []},
        )

    def _tap(
        self, x: int, y: int, duration_ms: int, *, is_long_press: bool = False
    ) -> None:
        jx, jy = self._jitter_screen_point(x, y, sigma=1.4, max_offset=3.0)
        px, py = self._to_page_point(jx, jy)
        hold_ms = self._human_tap_hold_ms(duration_ms, is_long_press=is_long_press)
        humanize = self._humanize_enabled()
        if self.input_mode == "touch":
            self._touch("touchStart", px, py)
            if humanize and hold_ms >= 250:
                chunks = max(2, min(4, hold_ms // 300))
                rem = hold_ms
                cx, cy = px, py
                for idx in range(chunks):
                    slice_ms = (
                        rem
                        if idx == chunks - 1
                        else max(40, int(rem / (chunks - idx) * random.uniform(0.75, 1.25)))
                    )
                    slice_ms = min(slice_ms, rem)
                    self._wait(slice_ms)
                    rem -= slice_ms
                    if idx < chunks - 1:
                        cx = px + random.uniform(-1.2, 1.2)
                        cy = py + random.uniform(-1.2, 1.2)
                        self._touch("touchMove", cx, cy)
                self._touch("touchEnd", cx, cy)
            else:
                self._wait(hold_ms)
                self._touch("touchEnd", px, py)
        else:
            if humanize and hold_ms >= 250:
                self._page.mouse.move(px, py)
                self._page.mouse.down()
                chunks = max(2, min(4, hold_ms // 300))
                rem = hold_ms
                for idx in range(chunks):
                    slice_ms = (
                        rem
                        if idx == chunks - 1
                        else max(40, int(rem / (chunks - idx) * random.uniform(0.75, 1.25)))
                    )
                    slice_ms = min(slice_ms, rem)
                    self._wait(slice_ms)
                    rem -= slice_ms
                    if idx < chunks - 1:
                        self._page.mouse.move(
                            px + random.uniform(-1.2, 1.2),
                            py + random.uniform(-1.2, 1.2),
                        )
                self._page.mouse.up()
            else:
                self._page.mouse.click(px, py, delay=hold_ms)

    def _build_swipe_path(
        self,
        sx: float,
        sy: float,
        ex: float,
        ey: float,
        steps: int,
    ) -> list[tuple[float, float]]:
        if not self._humanize_enabled() or steps <= 1:
            return [
                (sx + (ex - sx) * (idx / steps), sy + (ey - sy) * (idx / steps))
                for idx in range(1, steps + 1)
            ]
        dx = ex - sx
        dy = ey - sy
        dist = math.hypot(dx, dy)
        # Subtle perpendicular Bezier bow (human thumb arc) + tiny per-step tremor
        if dist >= 4.0:
            ux, uy = -dy / dist, dx / dist
            bow = random.uniform(-0.08, 0.08) * dist
            bow = max(-14.0, min(14.0, bow))
            cx = (sx + ex) * 0.5 + ux * bow
            cy = (sy + ey) * 0.5 + uy * bow
        else:
            cx, cy = (sx + ex) * 0.5, (sy + ey) * 0.5

        points: list[tuple[float, float]] = []
        for idx in range(1, steps + 1):
            u = idx / steps
            # Minimum-jerk smoothstep easing (natural accelerate -> decelerate)
            t = u * u * u * (10.0 + u * (-15.0 + 6.0 * u))
            inv = 1.0 - t
            px = inv * inv * sx + 2.0 * inv * t * cx + t * t * ex
            py = inv * inv * sy + 2.0 * inv * t * cy + t * t * ey
            if idx < steps:
                px += random.gauss(0.0, 0.45)
                py += random.gauss(0.0, 0.45)
            points.append((px, py))
        return points

    def _swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int,
        steps: int,
        *,
        hold_ms: int = 0,
    ) -> None:
        humanize = self._humanize_enabled()
        duration_ms = max(50, min(duration_ms, 10_000))
        steps = max(1, min(steps, 100))
        initial_hold = max(0, min(hold_ms, 5_000))
        if humanize:
            duration_ms = self._jitter_ms(
                duration_ms, pct=0.15, minimum=60, maximum=10_000
            )
            steps = max(6, min(100, steps + random.randint(-2, 3)))
            if initial_hold > 0:
                initial_hold = self._jitter_ms(
                    initial_hold, pct=0.15, minimum=120, maximum=5_000
                )
        jx1, jy1 = self._jitter_screen_point(x1, y1, sigma=1.3, max_offset=2.5)
        jx2, jy2 = self._jitter_screen_point(x2, y2, sigma=1.3, max_offset=2.5)
        sx, sy = self._to_page_point(jx1, jy1)
        ex, ey = self._to_page_point(jx2, jy2)
        path = self._build_swipe_path(sx, sy, ex, ey, steps)
        weights = (
            [random.uniform(0.75, 1.25) for _ in path]
            if humanize
            else [1.0] * len(path)
        )
        weight_sum = sum(weights) or 1.0
        landing_dwell = random.uniform(18.0, 45.0) if humanize else 0.0

        if self.input_mode == "touch":
            self._touch("touchStart", sx, sy)
            if initial_hold > 0:
                if humanize and initial_hold >= 220:
                    half = int(initial_hold * random.uniform(0.4, 0.6))
                    self._wait(half)
                    self._touch(
                        "touchMove",
                        sx + random.uniform(-0.8, 0.8),
                        sy + random.uniform(-0.8, 0.8),
                    )
                    self._wait(initial_hold - half)
                else:
                    self._wait(initial_hold)
            for (px, py), w in zip(path, weights):
                self._touch("touchMove", px, py)
                self._wait(duration_ms * (w / weight_sum))
            if landing_dwell > 0:
                self._wait(landing_dwell)
            self._touch("touchEnd", path[-1][0], path[-1][1])
        else:
            self._page.mouse.move(sx, sy)
            self._page.mouse.down()
            if initial_hold > 0:
                if humanize and initial_hold >= 220:
                    half = int(initial_hold * random.uniform(0.4, 0.6))
                    self._wait(half)
                    self._page.mouse.move(
                        sx + random.uniform(-0.8, 0.8),
                        sy + random.uniform(-0.8, 0.8),
                    )
                    self._wait(initial_hold - half)
                else:
                    self._wait(initial_hold)
            for (px, py), w in zip(path, weights):
                self._page.mouse.move(px, py)
                self._wait(duration_ms * (w / weight_sum))
            if landing_dwell > 0:
                self._wait(landing_dwell)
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
            "viewport": self._capture_viewport,
            "capture_box": self._last_capture_box,
            "geometry": self._capture_diagnostics,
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
