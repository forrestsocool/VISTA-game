"""Local HP estimation. An unrecognized picture is never a full or empty bar."""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageOps


@dataclass(frozen=True)
class Reading:
    pct: float | None = None
    source: str = "unknown"
    bars: tuple[float, ...] = ()
    digits: float | None = None
    reported: float | None = None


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

    def measure(self, image) -> float | None:
        if abs(image.width / image.height / (self.size[0] / self.size[1]) - 1) > 0.03:
            return None
        crop, border = self.parts(image)
        if np.median(np.abs(border - self.border)) > 32:
            return None
        columns = self.columns(crop)
        runs = np.flatnonzero(
            np.convolve(columns.astype(int), np.ones(5), "valid") >= 4
        )
        if not runs.size or runs[0] > 12:
            return None
        tip = int(runs[-1]) + 5
        if tip < 90 and columns[max(90, tip + 5) :].sum() >= 3:
            return None
        if columns[:tip].mean() < 0.45:
            return None
        # If the reference itself has no visible fill near the cut-off, the
        # apparent endpoint may be the start of a number painted over the bar.
        if (
            tip < 90
            and 90 in self.hidden
            and not any(
                all(i not in self.hidden for i in range(j, j + 4))
                for j in range(tip, 87)
            )
        ):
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


def parse_fraction(text, maximum):
    match = re.fullmatch(r"(\d+)/(\d+)", re.sub(r"[,\s]", "", text))
    if match and maximum > 0 and int(match[2]) == maximum and int(match[1]) <= maximum:
        return round(100 * int(match[1]) / maximum, 2)
    return None


def ocr_hp(image, region):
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
    crop = image.crop((x, y, x + w, y + h)).convert("L")
    enlarged = ImageOps.autocontrast(crop.resize((4 * w, 4 * h)))
    raw = _read_digits(enlarged, maximum)
    if raw is not None:
        return raw
    clean = ImageOps.expand(
        enlarged.point(lambda v: 255 if v < 117 else 0), border=8, fill=255
    )
    return _read_digits(clean, maximum)


def _read_digits(image, maximum):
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
            timeout=0.5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_fraction(result.stdout.decode("ascii", "ignore"), maximum)


def read_hp(image, gauges, digits=None, reported=None):
    bars = tuple(pct for g in gauges if (pct := g.measure(image)) is not None)
    estimates = [pct for pct in (*bars, digits, reported) if pct is not None]
    if not estimates:
        return Reading()
    if max(estimates) - min(estimates) > 9:
        return Reading(None, "conflict", bars, digits, reported)
    return Reading(
        digits if digits is not None else min(estimates),
        "digits" if digits is not None else "gauge" if bars else "screen",
        bars,
        digits,
        reported,
    )
