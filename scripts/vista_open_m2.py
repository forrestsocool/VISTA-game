#!/usr/bin/env python3
"""Ensure the Redfinger M2 player window is open over CDP."""

from __future__ import annotations

import sys

from playwright.sync_api import sync_playwright


def main() -> int:
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp("http://127.0.0.1:9222")
        context = browser.contexts[0]
        pages = context.pages
        player = next((page for page in pages if "player-window" in page.url), None)
        if player is not None:
            player.bring_to_front()
            print("player-window already open")
            return 0

        webapp = next(
            (page for page in pages if page.url.rstrip("/").endswith("/webapp")),
            None,
        )
        if webapp is None:
            webapp = context.new_page()
            webapp.goto(
                "https://h5app.gc.com.cn/webapp/",
                wait_until="domcontentloaded",
                timeout=30_000,
            )

        webapp.bring_to_front()
        close = webapp.locator(".daily-notice-modal .close-btn")
        if close.count():
            close.first.click()
            webapp.wait_for_timeout(500)

        card = webapp.locator(".pad-item.item").nth(1)
        if not card.count():
            print("M2 card not found", file=sys.stderr)
            return 2
        card.locator(".func").click()
        webapp.wait_for_timeout(800)

        start = webapp.get_by_text("开始控制", exact=True)
        if start.count():
            start.first.click()
        webapp.wait_for_timeout(10_000)

        pages = context.pages
        player = next((page for page in pages if "player-window" in page.url), None)
        if player is None:
            print("player-window not found after start", file=sys.stderr)
            return 3
        if webapp in pages:
            webapp.close()
        player.bring_to_front()
        print("player-window opened")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
