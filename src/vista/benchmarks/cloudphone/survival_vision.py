"""Local HP estimation. An unrecognized picture is never a full or empty bar."""

from __future__ import annotations

import io
import os
import re
import shutil
import statistics
import subprocess
import time
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageOps

from .survival_probe import emit


@dataclass(frozen=True)
class Reading:
    pct: float | None = None
    source: str = "unknown"
    bars: tuple[float, ...] = ()
    digits: float | None = None
    reported: float | None = None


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
        if trim_changed and not dimmed and 55 <= tip < 90:
            # Under a panel even the weak fill can disappear behind the
            # numbers. A short apparent bar then needs independent OCR.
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

    def supports_half(self, image):
        """Weak colour between overlaid digits can corroborate a recent OCR."""
        if abs(image.width / image.height / (self.size[0] / self.size[1]) - 1) > 0.03:
            return False
        crop, border = self.parts(image)
        ref = np.array(self.color) - np.mean(self.color)
        strength = ref / max(1, ref @ ref)
        if (
            self.columns(crop[:, 10:50]).mean() < 0.8
            or np.median(border @ strength) > 0.3
        ):
            return False
        # Between 45% and 52% on the normalized 200-column track.
        return (crop[:, 90:104] @ strength > 0.10).mean() >= 0.4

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


def _fraction(text):
    match = re.fullmatch(r"(\d+)/(\d+)", re.sub(r"[,\s]", "", text))
    if match and 0 <= int(match[1]) <= int(match[2]) and int(match[2]) > 0:
        return int(match[1]), int(match[2])
    return None


def parse_fraction(text, maximum):
    pair = _fraction(text)
    if pair and pair[1] == maximum:
        return round(100 * pair[0] / maximum, 2)
    return None


class MaximumCheck:
    """Only rebase after three separately sampled readings agree with visible fill."""

    def __init__(self):
        self.observations = []

    def verify(self, maximum, candidates, bar, now):
        self.observations = [(t, m) for t, m in self.observations if 0 <= now - t <= 90]
        if bar is None or bar < 60:
            return None
        matches = {m for n, m in candidates if m > 0 and abs(100 * n / m - bar) <= 6}
        if maximum in matches or len(matches) > 1:
            self.observations.clear()
            return None
        if not matches or (self.observations and now - self.observations[-1][0] < 1):
            return None
        candidate = matches.pop()
        if self.observations and self.observations[-1][1] != candidate:
            self.observations.clear()
        self.observations.append((now, candidate))
        if len(self.observations) >= 3:
            self.observations.clear()
            return candidate
        return None


def digit_box(image, region):
    """Follow small HUD shifts only with two strong, aligned dark outlines."""
    x, y, w, h, _ = region
    pad = min(h // 2, 8, y, image.height - y - h)
    if pad >= 2:
        inset = w // 10
        strip = image.crop((x + inset, y - pad, x + w - inset, y + h + pad)).convert(
            "L"
        )
        profile = np.percentile(np.asarray(strip), 90, axis=1)
        edges = (profile[:-2] + profile[2:]) / 2 - profile[1:-1]
        top = edges[: 2 * pad - 1]
        score = top[pad - 1] + edges[pad + h - 2] + 25
        box = x, y, x + w, y + h
        # Permit a little extra padding in a replacement calibration, while
        # preserving the fraction's aspect ratio and horizontal center.
        for height in range(h, h - h // 4 - 1, -1):
            bottom = edges[height - 1 : height - 1 + len(top)]
            scores = top + bottom
            best = int(scores.argmax())
            if min(top[best], bottom[best]) >= 12 and scores[best] > score:
                score = scores[best]
                margin = w * (h - height) // (2 * h)
                start = y + best - pad + 1
                box = x + margin, start, x + w - margin, start + height
        return box
    return x, y, x + w, y + h


def vote_hp(bar, digits, model):
    """One vote per modality. Never average across the retreat threshold."""
    votes = [v for v in (bar, digits, model) if v is not None]
    for v in (model, digits, bar):
        if (
            v is not None
            and sum((u < 45) == (v < 45) and abs(u - v) <= 7 for u in votes) >= 2
        ):
            return v
    return None


def ocr_hp(image, region, *, candidates=None, bar=None):
    """Optional independent check. Never accept a guessed denominator."""
    if not region or not shutil.which("tesseract"):
        return None
    x, y, w, h, maximum = region
    if (
        not 0 < w <= 512
        or not 0 < h <= 128
        or min(x, y) < 0
        or x + w > image.width
        or y + h > image.height
    ):
        return None
    # The least bright channel keeps white numbers while removing coloured fill
    # and highlights. Preserve the full fraction when the edges clipped a glyph.
    patch = image.crop((x, y, x + w, y + h)).convert("RGB")
    white = Image.fromarray(np.asarray(patch).min(axis=2))
    mono = ImageOps.autocontrast(white.resize((6 * w, 6 * h), Image.Resampling.LANCZOS))
    high_contrast = ImageOps.expand(ImageOps.invert(mono), border=16, fill=255)
    deadline = time.monotonic() + 1.5

    def attempt(pixels, variant):
        emit("ocr_input", variant=variant, region=region, bar=bar)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        return _read_digits(pixels, maximum, candidates, timeout=min(remaining, 0.5))

    value = attempt(high_contrast, "contrast")
    if value is not None and (bar is None or vote_hp(bar, value, None) is not None):
        return value
    if bar is not None:
        # Digits at the left edge can disappear under a highlight. Retry with
        # extra outline context, then suppress the coloured background.
        padded = image.crop(
            (max(0, x - 2), max(0, y - 1), min(image.width, x + w + 2), y + h)
        ).convert("RGB")
        gray = Image.fromarray(np.asarray(padded).min(axis=2))
        gray = ImageOps.autocontrast(
            gray.resize((6 * gray.width, 6 * gray.height), Image.Resampling.LANCZOS)
        )
        for label, variant in zip(
            ("padded", "white_threshold"),
            (
                ImageOps.invert(gray),
                mono.point(lambda v: 255 if v < 115 else 0),
            ),
        ):
            candidate = attempt(ImageOps.expand(variant, border=16, fill=255), label)
            if vote_hp(bar, candidate, None) is not None:
                return candidate
            if value is None:
                value = candidate
        # Keep disagreement visible to read_hp instead of silently accepting the bar.
        if value is not None:
            return value
    crop = image.crop(digit_box(image, region)).convert("L")
    enlarged = ImageOps.autocontrast(crop.resize((4 * crop.width, 4 * crop.height)))
    raw = attempt(enlarged, "gray")
    if raw is not None:
        return raw
    clean = ImageOps.expand(
        enlarged.point(lambda v: 255 if v < 117 else 0), border=8, fill=255
    )
    return attempt(clean, "binary")


def _read_digits(image, maximum, candidates, *, timeout=0.5):
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    try:
        result = subprocess.run(
            [
                "tesseract",
                "stdin",
                "stdout",
                "--psm",
                "7",
                "-c",
                "tessedit_char_whitelist=0123456789,/",
            ],
            input=stream.getvalue(),
            env={**os.environ, "OMP_THREAD_LIMIT": "1"},
            capture_output=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        emit("ocr", error=type(exc).__name__, maximum=maximum)
        return None
    text = result.stdout.decode("ascii", "ignore")
    emit("ocr", raw=text[:80], maximum=maximum, pct=parse_fraction(text, maximum))
    if candidates is not None and (pair := _fraction(text)):
        candidates.append(pair)
    return parse_fraction(text, maximum)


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


def decision_hp(image, gauges, region, recent=None):
    """Secondary evidence for a disputed action, never for automated input."""
    bars = tuple(p for g in gauges if (p := g.measure(image, dimmed=True)) is not None)
    if bars and max(bars) - min(bars) <= 9:
        return Reading(min(bars), "visible_fill", bars)
    digits = ocr_hp(image, region)
    if (digits is None or digits < 25) and any(g.supports_half(image) for g in gauges):
        if recent is not None and recent >= 50:
            return Reading(recent, "recent_ocr_and_fill")
        return Reading()
    return read_hp(image, (), digits)


def read_hp(image, gauges, digits=None, reported=None, *, bars=None):
    if bars is None:
        raw = tuple(g.measure(image) for g in gauges)
        emit("tracks", values=raw)
        bars = tuple(pct for pct in raw if pct is not None)
    estimates = [pct for pct in (*bars, digits, reported) if pct is not None]
    if not estimates:
        return Reading()
    if max(estimates) - min(estimates) > 9 or (
        not bars
        and digits is not None
        and digits < 25
        and any(g.supports_half(image) for g in gauges)
    ):
        return Reading(None, "conflict", bars, digits, reported)
    return Reading(
        digits if digits is not None else statistics.median(bars) if bars else reported,
        "digits" if digits is not None else "gauge" if bars else "screen",
        bars,
        digits,
        reported,
    )
