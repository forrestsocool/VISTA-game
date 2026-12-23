"""Watch a Redfinger player independently of dashboard viewers and agent turns."""
from __future__ import annotations

import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .liveness import AUTO_PAUSE, auto_handoff, set_paused

CHECK_SECONDS = 300
LOST_SECONDS = 15
STABLE_SECONDS = 15


def player_page(context, pad_id):
    for page in context.pages:
        url = urlsplit(page.url)
        if (url.hostname == "h5app.gc.com.cn" and url.path.endswith("/player-window")
                and parse_qs(url.query).get("padId") == [pad_id] and not page.is_closed()):
            return page
    return None


def video_time(page):
    if page is None:
        return None
    return page.evaluate("""() => {
        if (/被其他客户端控制|被其它客户端控制/.test(document.body?.innerText || '')) return 'busy';
        const v = document.querySelector('video');
        return v && v.readyState >= 2 && v.videoWidth && !v.paused ? v.currentTime : null;
    }""")


class TakeoverMonitor:
    def __init__(self, directory: Path, pad_id: str, *, confirm_stream=None):
        self.directory = directory
        self.pad_id = pad_id
        self.confirm_stream = confirm_stream
        self.stopped = threading.Event()
        self.lost_since = None
        self.next_check = 0.0
        self.token = None
        self.last_sample = None
        self.pause_detail = ("", "")

    def observe(self, token, sample, now):
        if sample == "busy":
            reason = "other client"
        elif sample is None or sample == self.last_sample:
            if self.lost_since is None:
                self.lost_since = now
            if now - self.lost_since < LOST_SECONDS:
                return
            reason = "player unavailable"
        else:
            self.last_sample = sample
            self.lost_since = None
            return
        if set_paused(self.directory, True, expected=token):
            self.pause_detail = (auto_handoff(self.directory), reason)
        print(f"[m3] auto pause: {reason}", flush=True)

    def check_due(self, token, now):
        if self.token != token:
            self.token = token
            self.lost_since = None
            self.last_sample = None
            self.next_check = now + CHECK_SECONDS
            if token.startswith("paused"):
                # Keep the first deadline across a dashboard restart. Older
                # holds get a fresh check when monitoring comes back online.
                stamp = token.removeprefix(AUTO_PAUSE).removeprefix("paused")
                if stamp.isdigit():
                    age = (time.time_ns() - int(stamp)) // 1_000_000_000
                    self.next_check -= min(CHECK_SECONDS, max(0, age))
        if not token.startswith("paused") or now < self.next_check:
            return False
        self.next_check = now + CHECK_SECONDS
        return True

    def active(self, token):
        return not self.stopped.is_set() and auto_handoff(self.directory) == token

    def open_if_available(self, context, token):
        # The list badge can lag behind the other client. Never click a
        # takeover confirmation or disconnect another client.
        web = next((p for p in context.pages if p.url.split("?")[0].rstrip("/")
                    == "https://h5app.gc.com.cn/webapp"), None)
        if web is None:
            web = context.new_page()
            web.goto("https://h5app.gc.com.cn/webapp/", wait_until="domcontentloaded", timeout=20000)
        web.wait_for_selector(".pad-item.item", timeout=10000)
        # A previously opened card menu can cover a different pad's button.
        web.keyboard.press("Escape")
        web.wait_for_timeout(400)
        # Redfinger can display its daily notice after the cards are already
        # visible. Only dismiss this notice, never a takeover confirmation.
        notice = web.locator(".daily-notice-modal:visible")
        if notice.count() and self.active(token):
            notice.locator(".close-btn").click(timeout=3000)
            notice.wait_for(state="hidden", timeout=3000)
            print("[m3] dismissed daily notice", flush=True)
        cards = [c for c in web.locator(".pad-item.item").all()
                 if c.locator(".pad-name").inner_text(timeout=1500).strip().lower() == "m3"]
        if len(cards) != 1 or cards[0].locator(".controlling-badge").count():
            return False
        if not self.active(token):
            return False
        start = web.get_by_text("开始控制", exact=True)
        try:
            cards[0].locator(".func").click(timeout=3000)
            start.wait_for(timeout=3000)
            if (not self.active(token) or player_page(context, self.pad_id)
                    or cards[0].locator(".controlling-badge").count()):
                return False
            start.click(timeout=3000)
            return True
        finally:
            if not web.is_closed():
                web.keyboard.press("Escape")

    def probe(self, context, token):
        if not self.active(token):
            return False
        page = player_page(context, self.pad_id)
        # A disconnected player can leave an empty shell with the same URL.
        # Only discard a completely blank shell, never a prompt or live video.
        if page and page.evaluate("""() => document.readyState === 'complete'
                && !document.querySelector('video') && !document.body.innerText.trim()
                && performance.now() > 60000""") is True and self.active(token):
            page.close()
            page = None
        if page is None and not self.open_if_available(context, token):
            return False
        previous = None
        progressing = 0
        for _ in range(60):
            if not self.active(token):
                return False
            # Pump Playwright's event loop even while the popup is still opening.
            context.pages[0].wait_for_timeout(1000)
            sample = video_time(player_page(context, self.pad_id))
            if sample == "busy":
                return False
            if sample is not None and previous is not None and sample > previous:
                progressing += 1
                if progressing >= STABLE_SECONDS:
                    return True
            else:
                progressing = 0
            previous = sample
        return False

    def recover(self, context, token):
        if not self.probe(context, token) or not self.active(token):
            return
        # The player and the console capture use separate CDP connections.
        # A playing video alone doesn't mean the dashboard has new frames.
        if self.confirm_stream is not None and not self.confirm_stream():
            print("[m3] waiting for dashboard frames", flush=True)
            return
        # The other client can reconnect while the dashboard is warming up.
        if not self.active(token):
            return
        page = player_page(context, self.pad_id)
        first = video_time(page)
        if first in (None, "busy"):
            return
        page.wait_for_timeout(1000)
        last = video_time(page)
        if last in (None, "busy") or last <= first or not self.active(token):
            return
        if not set_paused(self.directory, False, expected=token):
            print("[m3] automatic control resumed", flush=True)

    def run(self, cdp_url):
        from playwright.sync_api import sync_playwright

        while not self.stopped.is_set():
            try:
                token = auto_handoff(self.directory)
                due = self.check_due(token, time.monotonic())
                if token.startswith("paused") and not due:
                    self.stopped.wait(1)
                    continue
                with sync_playwright() as pw:
                    browser = pw.chromium.connect_over_cdp(cdp_url, timeout=10000)
                    context = browser.contexts[0]
                    if due:
                        self.recover(context, token)
                        print("[m3] checked player availability", flush=True)
                        continue
                    while self.active(token):
                        self.observe(token, video_time(player_page(context, self.pad_id)), time.monotonic())
                        context.pages[0].wait_for_timeout(500)
            except Exception as exc:
                if self.token and self.token.startswith("paused"):
                    self.next_check = min(self.next_check, time.monotonic() + 30)
                # Repeated browser disconnects must count towards the loss timeout.
                if self.token is not None and not self.token.startswith("paused"):
                    try:
                        self.observe(self.token, None, time.monotonic())
                    except OSError:
                        pass
                print(f"[m3] monitor retry: {type(exc).__name__}", flush=True)
                self.stopped.wait(2)
