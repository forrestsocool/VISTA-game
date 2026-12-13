"""Game-independent progress and short visual action histories."""

from __future__ import annotations

import io

from PIL import Image


class ProgressMonitor:
    def __init__(self, metrics: tuple[tuple[str, int], ...] = ()):
        self.metrics = metrics
        self.anchor = None
        self.alerted_hp = False
        self.stalled = False

    def observe(self, decision: int, now: float, sample: dict[str, int]) -> str:
        if self.anchor and now - self.anchor[0] > 180:
            self.anchor = None
            self.stalled = False
        if sample.get("low_hp"):
            if not self.alerted_hp:
                self.alerted_hp = True
                return "LOW HP suspected. Verify health and recovery before waiting."
        elif sample.get("auto"):
            self.alerted_hp = False
        if not self.metrics or any(key not in sample for key, _ in self.metrics):
            return ""
        if self.anchor:
            start, ref, baseline = self.anchor
            if all(abs(sample[key] - baseline[key]) <= margin for key, margin in self.metrics):
                if now - start < 60:
                    return ""
                self.anchor = (now, decision, sample.copy())
                self.stalled = True
                names = ", ".join(key for key, _ in self.metrics)
                return (f"STALL suspected since event {ref}. {names} flat for {now-start:.0f}s. "
                        "Check the objective and timer. Preserve productive timed content.")
            self.anchor = None
            self.stalled = False
        if sample.get("auto"):
            self.anchor = (now, decision, sample.copy())
        return ""


def _distance(a: bytes, b: bytes) -> float:
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


class TapHistory:
    """Compare the same screen region across nearby taps, independent of scene motion."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.origin = None
        self.controls = []
        self.panels = []

    def before(self, data: bytes, x: int, y: int, *, guard: bool) -> str:
        with Image.open(io.BytesIO(data)) as image:
            if not (0 <= x < image.width and 0 <= y < image.height):
                self.reset()
                return ""  # Browser bounds checking handles stale coordinates.
            scale = min(image.size) / 720
            if self.origin is None or max(abs(x-self.origin[0]), abs(y-self.origin[1])) > 56 * scale:
                self.reset()
                self.origin = x, y
            cx, cy = self.origin
            radius = max(1, round(200 * scale))
            box = (max(0, cx-radius), max(0, cy-radius),
                   min(image.width, cx+radius), min(image.height, cy+radius))
            panel = image.crop(box).convert("L").resize((24, 24)).tobytes()
            if guard:
                w, h = max(1, round(48 * scale)), max(1, round(36 * scale))
                control = image.crop((x-w, y-h, x+w, y+h)).convert("L").resize((16, 12)).tobytes()
                if len(self.controls) == 2 and all(
                    max(abs(x-px), abs(y-py)) <= 20 * scale and _distance(control, old) < 8
                    for px, py, old in self.controls
                ) and all(_distance(panel, p) < 12 for p in self.panels[-2:]):
                    return "same control unchanged after two taps. Inspect or change route"
                self.controls = [*self.controls[-1:], (x, y, control)]
            self.panels = [*self.panels[-3:], panel]
        return ""

    def alternating(self) -> bool:
        if len(self.panels) < 4:
            return False
        a, b, c, d = self.panels
        return (max(_distance(a, c), _distance(b, d)) < 16
                and min(_distance(a, b), _distance(c, d)) > 22)
