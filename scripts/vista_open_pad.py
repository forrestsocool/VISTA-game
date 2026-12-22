#!/usr/bin/env python3
"""Ensure a specific Redfinger cloudphone player-window tab is open over CDP."""

from __future__ import annotations

import argparse
import sys


MODAL_CLOSE_SELECTORS = (
    ".daily-notice-modal .close-btn",
    ".modal-wrapper .close-btn",
    ".due-remind__close",
    ".el-dialog__headerbtn",
    ".el-message-box__headerbtn",
    "div.close",
)


def dismiss_modals(webapp, rounds: int = 5) -> None:
    """Dismiss stacked Redfinger promotional/expiry modals blocking pad cards."""
    for _ in range(rounds):
        clicked = False
        for selector in MODAL_CLOSE_SELECTORS:
            loc = webapp.locator(selector)
            count = loc.count()
            for idx in range(count):
                item = loc.nth(idx)
                try:
                    if item.is_visible():
                        item.click(timeout=2_000)
                        webapp.wait_for_timeout(350)
                        clicked = True
                        break
                except Exception:
                    continue
            if clicked:
                break
        if not clicked:
            break


def wait_for_player_tab(context, webapp, url_match, start=None):
    # A newly opened tab may still be about:blank when the launch dialog
    # disappears. Pump Playwright events without clicking the launch button twice.
    for _ in range(60):
        for page in context.pages:
            if not page.is_closed() and url_match in (page.url or ""):
                return page
        if start is not None and start.count() == 1 and start.first.is_visible():
            start.first.click(timeout=5_000)
            start = None
        webapp.wait_for_timeout(500)
    return None


def main() -> int:
    from playwright.sync_api import sync_playwright

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cdp-url", default="http://127.0.0.1:9222")
    parser.add_argument("--pad-name", required=True, help="Card label text, e.g. m2 or m3")
    parser.add_argument("--pad-id", required=True, help="Redfinger padId, e.g. 1234567")
    args = parser.parse_args()

    url_match = f"padId={args.pad_id}"
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(args.cdp_url)
        context = browser.contexts[0]
        pages = context.pages
        player = next(
            (page for page in pages if not page.is_closed() and url_match in (page.url or "")),
            None,
        )
        if player is not None:
            has_video = False
            try:
                has_video = bool(
                    player.evaluate(
                        "() => { const v = document.querySelector('video'); return !!(v && v.readyState >= 2 && v.videoWidth > 0); }"
                    )
                )
            except Exception:
                has_video = False
            if has_video:
                print(f"{args.pad_name} ({url_match}) already open")
                return 0
            print(f"{args.pad_name} ({url_match}) tab had no active video; closing and reopening")
            try:
                player.close()
            except Exception:
                pass
            pages = context.pages

        webapp = next(
            (
                page
                for page in pages
                if not page.is_closed() and (page.url or "").rstrip("/").endswith("/webapp")
            ),
            None,
        )
        created_webapp = False
        if webapp is None:
            webapp = context.new_page()
            created_webapp = True
            webapp.goto(
                "https://h5app.gc.com.cn/webapp/",
                wait_until="domcontentloaded",
                timeout=30_000,
            )

        webapp.bring_to_front()
        try:
            webapp.keyboard.press("Escape")
            webapp.wait_for_timeout(300)
        except Exception:
            pass
        webapp.wait_for_selector(".pad-item.item", timeout=45_000)
        webapp.wait_for_timeout(500)
        dismiss_modals(webapp)

        cards = webapp.locator(".pad-item.item")
        target = None
        for idx in range(cards.count()):
            card = cards.nth(idx)
            try:
                text = card.inner_text()
            except Exception:
                continue
            lines = [line.strip().lower() for line in text.splitlines() if line.strip()]
            if args.pad_name.lower() in lines:
                target = card
                break
        if target is None:
            print(f"{args.pad_name} card not found", file=sys.stderr)
            return 2

        try:
            target.locator(".func").click(timeout=5_000)
        except Exception:
            dismiss_modals(webapp)
            try:
                target.locator(".func").click(timeout=5_000)
            except Exception:
                webapp.reload(wait_until="domcontentloaded", timeout=30_000)
                webapp.wait_for_selector(".pad-item.item", timeout=45_000)
                webapp.wait_for_timeout(500)
                dismiss_modals(webapp)
                cards = webapp.locator(".pad-item.item")
                target = None
                for idx in range(cards.count()):
                    card = cards.nth(idx)
                    try:
                        text = card.inner_text()
                    except Exception:
                        continue
                    lines = [line.strip().lower() for line in text.splitlines() if line.strip()]
                    if args.pad_name.lower() in lines:
                        target = card
                        break
                if target is None:
                    print(f"{args.pad_name} card not found after reload", file=sys.stderr)
                    return 2
                target.locator(".func").click(force=True, timeout=10_000)
        webapp.wait_for_timeout(800)
        start = webapp.get_by_text("开始控制", exact=True)
        player = wait_for_player_tab(context, webapp, url_match, start)
        if player is not None:
            try:
                player.bring_to_front()
                player.wait_for_selector("video", timeout=20_000)
                player.wait_for_timeout(2_000)
            except Exception:
                pass
        if created_webapp and webapp in context.pages and not webapp.is_closed():
            webapp.close()
        if player is None:
            print(f"{args.pad_name} ({url_match}) player-window not found after start", file=sys.stderr)
            return 3
        print(f"{args.pad_name} ({url_match}) opened")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
