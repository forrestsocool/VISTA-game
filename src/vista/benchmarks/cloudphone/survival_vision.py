"""Local HP estimation. An unrecognized picture is never a full or empty bar."""

from __future__ import annotations

import statistics
from dataclasses import dataclass

import numpy as np
from PIL import Image

from .survival_probe import emit


@dataclass(frozen=True)
class Reading:
    pct: float | None = None
    source: str = "unknown"
    bars: tuple[float, ...] = ()

    @property
    def hud_visible(self):
        # An anchor alone cannot distinguish a menu overlay from the HUD.
        return self.pct is not None and self.source in ("gauge", "visible_fill")


def hp_tracks(gauges, digits):
    """Separate adjacent stacked resources using the HP fraction, without assuming red."""
    if not digits or len(gauges) < 2:
        return gauges
    x, y, w, h = digits[:4]
    cx, cy = x + w / 2, y + h / 2
    aligned = []
    for g in gauges:
        left, top, width, height = g.box
        if (
            g.direction in ("left", "right")
            and left <= cx <= left + width
            and abs(top + height / 2 - cy) <= min(h, height) * 0.35
        ):
            aligned.append(g)
    if not aligned:
        return gauges

    # Only suppress competing tracks near this HUD. Separate layouts remain usable.
    def adjacent(g):
        left, top, width, height = g.box
        return (
            g.direction in ("left", "right")
            and left <= cx <= left + width
            and abs(top + height / 2 - cy) <= 2 * max(h, height)
            and any(a.size == g.size for a in aligned)
        )

    return [g for g in gauges if g in aligned or not adjacent(g)]


@dataclass(frozen=True)
class Gauge:
    size: tuple[int, int]
    box: tuple[int, int, int, int]
    color: tuple[float, float, float]
    border: list
    direction: str = "right"
    hidden: tuple[int, ...] = ()

    @classmethod
    def learn(cls, image, box, pct, direction="right"):
        x, y, w, h = box
        if (
            min(x, y) < 0
            or min(w, h) < 3
            or max(w, h) < 24
            or x + w > image.width
            or y + h > image.height
            or not 35 <= pct <= 100
            or direction not in ("right", "left", "up", "down")
        ):
            raise ValueError(
                "Need a visible, at least 35% filled bar, with its full track in bounds"
            )
        probe = cls(image.size, tuple(box), (0, 0, 0), [], direction)
        crop, border = probe.parts(image)
        # Use the interior of the filled end. Outlined numbers and trim tend
        # to have much lower chroma than a coloured gauge.
        head = crop[:, 8 : int(0.8 * pct)]
        chroma = np.ptp(head, axis=2)
        pixels = head[chroma >= max(35, np.percentile(chroma, 55))]
        if len(pixels) < head.shape[0] * head.shape[1] * 0.15:
            raise ValueError("Indistinct gauge, verify visually")
        color = tuple(float(c) for c in np.median(pixels, axis=0))
        gauge = cls(image.size, tuple(box), color, border.tolist(), direction)
        reference = gauge.columns(crop)
        hidden = tuple(
            i
            for i in range(4, int(2 * pct) - 4)
            if reference[i - 4 : i + 5].mean() < 0.5
        )
        gauge = cls(image.size, tuple(box), color, border.tolist(), direction, hidden)
        estimate = gauge.measure(image)
        if estimate is None or abs(estimate - pct) > 7:
            raise ValueError("Gauge estimate disagrees with calibration")
        return gauge

    def parts(self, image):
        x, y, w, h = self.box
        sx, sy = image.width / self.size[0], image.height / self.size[1]
        region = image.crop(
            (round(x * sx), round(y * sy), round((x + w) * sx), round((y + h) * sy))
        )
        # Retain a small, separate signature outside the track for panel detection.
        if self.direction in ("up", "down"):
            sides = [(x - 3, y, x, y + h), (x + w, y, x + w + 3, y + h)]
            region = region.transpose(Image.Transpose.ROTATE_270)
        else:
            sides = [(x, y - 3, x + w, y), (x, y + h, x + w, y + h + 3)]
        if self.direction in ("left", "down"):
            region = region.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        strips = [
            image.crop((round(a * sx), round(b * sy), round(c * sx), round(d * sy)))
            .resize((4, 4))
            .convert("RGB")
            for a, b, c, d in sides
        ]
        return (
            np.asarray(region.resize((200, 12)).convert("RGB"), dtype=float),
            np.vstack(strips).astype(float),
        )

    def measure(self, image, *, dimmed=False) -> float | None:
        if abs(image.width / image.height / (self.size[0] / self.size[1]) - 1) > 0.03:
            return None
        crop, border = self.parts(image)
        trim_changed = np.median(np.abs(border - self.border)) > 32
        if dimmed:
            # A translucent panel changes both trim and brightness. Require
            # a distinct coloured head and fill well past the danger zone.
            ref = np.array(self.color) - np.mean(self.color)
            strength = ref / max(1, ref @ ref)
            scale = np.median(crop[:, 10:50] @ strength)
            if not 0.25 <= scale <= 1.5 or np.median(border @ strength) > scale * 0.5:
                return None
            crop = crop / scale
        elif trim_changed:
            # A translucent map can change the trim while the player bar
            # remains visible. Require both a coloured head and a dark tail.
            ref = np.array(self.color) - np.mean(self.color)
            strength = ref / max(1, ref @ ref)
            if (
                np.median(np.abs(border - self.border)) > 60
                or np.median(crop[:, 2:10] @ strength) < 0.45
                or np.median(crop[:, 145:185] @ strength) > 0.08
                or np.median(crop[:, 145:185]) > 85
                or np.median(border @ strength) > 0.25
            ):
                return None
        columns = self.columns(crop)
        runs = np.flatnonzero(
            np.convolve(columns.astype(int), np.ones(5), "valid") >= 4
        )
        if not runs.size or runs[0] > 12:
            return None
        tip = int(runs[-1]) + 5
        if not dimmed and tip >= 140 and self.hidden:
            # A delayed damage trail can retain the same hue. Require a
            # bright end cap and a long gap before a distinctly dimmer tail.
            ref = np.array(self.color) - np.mean(self.color)
            signal = crop @ (ref / max(1, ref @ ref))
            bright = (signal > 1.15).mean(axis=0) >= 0.16
            caps = np.flatnonzero(np.convolve(bright.astype(int), np.ones(5), "valid") >= 4)
            if caps.size:
                end = int(caps[-1]) + 5
                if (
                    30 <= end < 80 and columns[10:end].mean() > .85
                    and columns[end+6:100].mean() < .1
                    and np.percentile(signal[:, 120:tip], 95) < .76
                ):
                    return end / 2
        if trim_changed and not dimmed and 55 <= tip < 90:
            # Under a panel even the weak fill can disappear behind the
            # numbers. A short apparent bar then needs independent evidence.
            if np.percentile(crop[:, 86:106] @ strength, 80) > 0.025:
                return None
        if not dimmed and 50 <= tip < 90 and self.hidden:
            # White outlined digits can obscure the strong colour edge. Look
            # for residual fill in glyph gaps, then require an empty tail.
            ref = np.array(self.color) - np.mean(self.color)
            strength = (crop @ ref) / max(1, ref @ ref)
            weak = (strength > 0.115).mean(axis=0) >= 0.33
            spans = np.flatnonzero(
                np.convolve(weak.astype(int), np.ones(5), "valid") >= 3
            )
            if spans.size and columns[:tip].mean() >= 0.75:
                edge = int(spans[-1]) + 4
                through_text = (
                    not columns[tip - 18 : tip - 5].all()
                    and columns[tip - 5 : tip].sum() >= 4
                )
                if (
                    tip + (1 if through_text else 4) <= edge <= 130
                    and weak[tip:edge].mean() >= 0.35
                    and weak[edge:].mean() < 0.04
                ):
                    if 84 <= edge <= 96:
                        return None
                    if edge < 84 and np.percentile(strength[:, 86:99], 80) > 0.06:
                        return None
                    return edge / 2
        if dimmed and (tip < 110 or columns[10:50].mean() < 0.8):
            return None
        if tip < 90 and columns[max(90, tip + 5) :].sum() >= 3:
            return None
        if columns[:tip].mean() < 0.45:
            return None
        # If the reference itself has no visible fill near the cut-off, the
        # apparent endpoint may be the start of a number painted over the bar.
        if tip < 90 and 90 in self.hidden:
            visible = [i for i in range(tip, 90) if i not in self.hidden]
            if not any(i + 3 == j for i, j in zip(visible, visible[3:])):
                return None
            if tip in self.hidden or tip + 1 in self.hidden:
                # Look for the same empty track immediately after the edge
                # and at the far end. Reject even weak residual fill in the
                # gaps between digits that were visible at calibration.
                tail = np.median(crop[:, 155:185], axis=1, keepdims=True)
                gap = crop[:, tip : visible[-1] + 1]
                if (np.abs(gap - tail).mean(axis=2) < 24).mean() < 0.35:
                    return None
                ref = np.array(self.color) - np.mean(self.color)
                strength = (crop[:, visible] @ ref) / max(1, ref @ ref)
                if np.maximum(0, strength).mean() > 0.10:
                    return None
        return tip / 2

    def columns(self, crop):
        # Compare the colour component separately from brightness for gradients.
        hue = crop - crop.mean(axis=2, keepdims=True)
        ref = np.array(self.color) - np.mean(self.color)
        # A gold empty track can be close in RGB distance to a red bar.
        # Check chromatic direction independently of intensity.
        alignment = (hue @ ref) / np.maximum(
            1, np.linalg.norm(hue, axis=2) * np.linalg.norm(ref)
        )
        match = (np.linalg.norm(hue - ref, axis=2) < 0.67 * np.linalg.norm(ref)) & (
            np.ptp(crop, axis=2) >= 0.45 * np.ptp(self.color)
        )
        return (match & (alignment >= 0.92)).mean(axis=0) >= 0.30


def close_icon(image, x, y):
    """Check only the requested point for two isolated, centered diagonals."""
    radius = max(12, round(min(image.size) / 40))
    if not (radius <= x < image.width - radius and radius <= y < image.height - radius):
        return False
    patch = image.crop(
        (x - radius, y - radius, x + radius + 1, y + radius + 1)
    ).convert("L")
    mask = np.asarray(patch) > np.median(patch) + 42
    rows, cols = np.nonzero(mask)
    if len(rows) < 16:
        return False
    w, h = int(np.ptp(cols)) + 1, int(np.ptp(rows)) + 1
    if not (
        0.75 <= w / h <= 1.3
        and radius * 0.55 <= min(w, h)
        and max(w, h) <= 1.55 * radius
    ):
        return False
    cx, cy = cols.min() + (w - 1) / 2, rows.min() + (h - 1) / 2
    if max(abs(cx - radius), abs(cy - radius)) > 0.2 * radius:
        return False
    dx, dy = (cols - cx) / w, (rows - cy) / h
    if (np.abs(np.abs(dx) - np.abs(dy)) > 0.16).mean() > 0.08:
        return False
    for diagonal in (dx - dy, dx + dy):
        along = np.unique(rows[abs(diagonal) <= 0.16])
        if len(along) < h * 0.85:
            return False
    return True


def decision_hp(image, gauges):
    """Secondary evidence for a disputed action, never for automated input."""
    bars = tuple(p for g in gauges if (p := g.measure(image, dimmed=True)) is not None)
    if bars and max(bars) - min(bars) <= 9:
        return Reading(min(bars), "visible_fill", bars)
    return Reading()


def read_hp(image, gauges):
    raw = tuple(g.measure(image) for g in gauges)
    emit("tracks", values=raw)
    bars = tuple(pct for pct in raw if pct is not None)
    if not bars:
        return Reading()
    if max(bars) - min(bars) > 9:
        return Reading(None, "conflict", bars)
    return Reading(statistics.median(bars), "gauge", bars)


HP_CONFIDENCE_MIN = 90
HP_SAFE_OVERRIDE_MIN = 96


def confident_hp(confidence):
    return type(confidence) is int and HP_CONFIDENCE_MIN <= confidence <= 100


def select_hp(reported, confidence, local):
    """Model confidence concerns the current fraction, never previous frames."""
    if (
        reported is not None
        and local.hud_visible
        and confident_hp(confidence)
        # A borderline high estimate must not suppress a local retreat alarm.
        and not (local.pct < 45 <= reported and confidence < HP_SAFE_OVERRIDE_MIN)
    ):
        return reported, "llm"
    if local.pct is not None:
        return local.pct, local.source
    return None, "unknown"
