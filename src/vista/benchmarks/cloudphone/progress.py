"""Read-only, layout-specific HUD checks. Unknown samples never authorize input."""

from __future__ import annotations

import io

import numpy as np
from PIL import Image

from .hud_digits import M2_DIGITS, M3_DIGITS


def paid_roll_warning(game_id: str, data: bytes, x: int, y: int) -> str:
    """Match both the panel title and currency/price at the known payment control."""
    if game_id == "redfinger-m2" and 826 <= x <= 1033 and 547 <= y <= 604:
        title = (594, 104, 683, 139), 0xffffc3e7c3c383d7c3d781d1ffffffff
        price = (838, 558, 995, 595), 0x0000200070fef0887028600060011f0f
        cost = "炼化 costs 30,000 银两, not 师贡"
    elif game_id == "redfinger-m3" and 1050 <= x <= 1266 and 660 <= y <= 701:
        title = (1124, 21, 1190, 61), 0x000002043e741e342e7c1a041e040000
        price = (882, 665, 985, 694), 0x000038003aac7bbe7bbe7bbe70400000
        cost = "경지 수련 costs 10,000 돈"
    else:
        return ""
    with Image.open(io.BytesIO(data)) as frame:
        if frame.size != (1280, 720):
            return ""
        # 16x8 average hashes tolerate video compression and button highlights.
        for (box, expected), tolerance in ((title, 10), (price, 20)):
            grid = np.asarray(frame.crop(box).convert("L").resize((16, 8), Image.Resampling.BOX))
            bits = int.from_bytes(np.packbits(grid > grid.mean()).tobytes(), "big")
            if (bits ^ expected).bit_count() > tolerance:
                return ""
    return f"{cost}. Skip this paid reroll. Close the panel and choose another route"


def _number(mask: np.ndarray, digits, length: int) -> int | None:
    # Omit punctuation and refuse ambiguous, clipped or merged glyphs.
    edges = np.flatnonzero(np.diff(np.r_[False, mask.any(axis=0), False]))
    height = len(mask)
    value = 0
    count = 0
    for left, right in edges.reshape(-1, 2):
        glyph = mask[:, left:right]
        if glyph.any(axis=1).sum() < height - 2:
            continue
        if not 3 <= right - left <= (12 if height == 16 else 9):
            return None
        bits = 0
        if right - left > (5 if height == 16 else 4):
            grid = Image.fromarray(glyph.astype("uint8") * 255).resize((7, 9), Image.Resampling.BOX)
            bits = int.from_bytes(np.packbits(np.asarray(grid) >= 101).tobytes(), "big") >> 1
        best, second = sorted(
            (min((bits ^ template).bit_count() for template in variants), digit)
            for digit, variants in enumerate(digits)
        )[:2]
        if best[0] > 8 or second[0] - best[0] < 3:
            return None
        value = value * 10 + best[1]
        count += 1
    return value if count == length else None


def read_hud(game_id: str, data: bytes) -> dict[str, int]:
    if game_id not in ("redfinger-m2", "redfinger-m3"):
        return {}
    with Image.open(io.BytesIO(data)) as frame:
        if frame.size != (1280, 720):
            return {}
        rgb = np.asarray(frame.convert("RGB"), dtype=np.int16)
    sample = {}
    if game_id == "redfinger-m2":
        # Android's full-width editor can outlive the keyboard and cover the HUD.
        # Require the exposed orange outline on all sides and a white interior.
        r, g, b = rgb[624:711, 98:1182].transpose(2, 0, 1)
        orange = (r > 195) & (r > g + 33) & (g > 100) & (g > b + 45)
        if (orange[:7].any(axis=0).mean() > .92 and orange[-7:].any(axis=0).mean() > .92
                and orange[:, :8].any(axis=1).mean() > .90
                and orange[:, -8:].any(axis=1).mean() > .90
                and (rgb[651:698, 111:1169].min(axis=2) > 205).mean() > .80):
            sample["input_bar"] = 1
        r, g, b = rgb[8:24, 145:285].transpose(2, 0, 1)
        bound = _number((r > 157) & (g > 145) & (g > b + 32), M2_DIGITS, 7)
        r, g, b = rgb[8:24, 390:515].transpose(2, 0, 1)
        pink = (r > 152) & (b > 145) & (r > g + 25)
        # A six-digit value with an unreadable leading digit must not
        # silently become a five-digit balance. Check the thousands comma.
        silver = _number(pink, M2_DIGITS, 6)
        if silver is None and pink[12:, 36:43].any() and not pink[:, 80:].any():
            silver = _number(pink, M2_DIGITS, 5)
        if bound is not None:
            sample["bound"] = bound
        if silver is not None:
            sample["silver"] = silver
        if sample:
            r, g, b = rgb[640:654, 392:1078].transpose(2, 0, 1)
            fill = ((g > 135) & (r < 146) & (b > 98)).sum(axis=0) >= 5
            gaps = np.flatnonzero(np.convolve(fill.astype(int), np.ones(7), "valid") == 0)
            if gaps.size and 20 <= gaps[0] < 595 and fill[:gaps[0]].mean() > .8:
                sample["activity"] = round(int(gaps[0]) / 4.04)
        # Collapsed More button has a cyan plus, expanded has diagonal strokes.
        r, g, b = rgb[635:700, 1200:1268].transpose(2, 0, 1)
        cyan = (g > 170) & (b > 145) & (r < 150)
        if (cyan.sum(0) > 35).sum() >= 6 and (cyan.sum(1) > 35).sum() >= 6:
            sample["collapsed"] = 1
        return sample

    money = _number(rgb[28:39, 565:665].min(axis=2) > 154, M3_DIGITS, 7)
    if money is not None:
        sample["money"] = money
    # XP bar is a 250px track. Measure the filled prefix, not the animated scene.
    r, g, b = rgb[715, 2:252].T
    fill = (r > 53) & (g > 60) & (g > b + 24)
    if fill[:8].sum() >= 4:
        gaps = np.flatnonzero(np.convolve(fill.astype(int), np.ones(5), "valid") == 0)
        width = int(gaps[0]) if gaps.size else 250
        if width >= 6 and fill[:width].mean() > .85:
            sample["xp_bar"] = width
    y, x = np.ogrid[-43:44, -43:44]
    ring = np.hypot(y, x)
    r, g, b = rgb[573:660, 1025:1112].transpose(2, 0, 1)
    if ((ring > 23) & (ring < 32) & (r > 170) & (g > 155) & (b + 15 < r)).sum() > 125:
        sample["auto"] = 1
    r, g, b = rgb[20:37, 60:252].transpose(2, 0, 1)
    red = ((r > g * 1.8) & (r > 80)).sum(0) > 4
    if red[12:19].sum() >= 4 and red[55:].sum() < 5 and ("money" in sample or "auto" in sample):
        sample["low_hp"] = 1
    return sample


class ProgressMonitor:
    def __init__(self, game_id: str):
        self.game_id = game_id
        self.anchor = None
        self.activity = None
        self.activity_alerted = False
        self.alerted_hp = False
        self.stalled = False

    def observe(self, decision: int, now: float, sample: dict[str, int]) -> str:
        if self.game_id == "redfinger-m2":
            points = sample.get("activity")
            if points is not None and not self.activity_alerted:
                if self.activity is None:
                    self.activity = points
                if points >= self.activity + 4 or (self.activity == points and points >= 60):
                    self.activity_alerted = True
                    return (
                        "Activity increased or already high. At next safe break return to 护园大将 "
                        "and re-read 200环 最近4天活跃度. Record exact deficit or actual acceptance. "
                        "Preserve active team. Today's points alone do not prove eligibility."
                    )
            return ""
        if self.game_id != "redfinger-m3":
            return ""
        if sample.get("low_hp"):
            if not self.alerted_hp:
                self.alerted_hp = True
                return "LOW HP suspected. Verify HP and auto recovery ON now before waiting or farming."
        elif sample.get("auto"):
            self.alerted_hp = False
        xp = sample.get("xp_bar")
        money = sample.get("money")
        if xp is None or money is None:
            return ""
        if self.anchor:
            start, ref, old_xp, old_money = self.anchor
            if abs(xp - old_xp) <= 2 and money == old_money and now - start <= 180:
                if now - start < 60:
                    return ""
                self.anchor = (now, decision, xp, money)
                self.stalled = True
                return (
                    f"STALL suspected since event {ref}: XP bar and money flat for "
                    f"{now-start:.0f}s. Verify kills and location now. If idle, move toward "
                    "visible enemies or retarget and check XP again. Preserve timed content. "
                    "Auto alone is insufficient proof of progress."
                )
            self.anchor = None
            self.stalled = False
        if sample.get("auto"):
            self.anchor = (now, decision, xp, money)
        return ""
