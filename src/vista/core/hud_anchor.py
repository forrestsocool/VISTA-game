"""Game-agnostic, self-anchored HUD bar monitor (zero hardcoded coordinates)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from vista.core.session import atomic_write_text

ANCHOR_KINDS = ("hp_bar",)
MAX_ANCHORS_PER_KIND = 3

REGISTER_HUD_ANCHOR_TOOL: dict[str, Any] = {
    "name": "register_hud_anchor",
    "description": (
        "Register a normalized HUD anchor region from an unoccluded screen (e.g. hp_bar) "
        "so the host can monitor health drops across any game without hardcoded coordinates "
        "and interrupt long waits early if bleeding. Supports up to 3 distinct positions per "
        "kind (e.g. if a sub-screen moves the HP bar). Use exact pixel coordinates from the "
        "current screenshot."
    ),
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["event", "kind", "region"],
        "properties": {
            "event": {"type": "integer", "minimum": 0},
            "kind": {"type": "string", "enum": list(ANCHOR_KINDS)},
            "region": {
                "type": "object",
                "additionalProperties": False,
                "required": ["x", "y", "width", "height"],
                "properties": {
                    "x": {"type": "integer", "minimum": 0},
                    "y": {"type": "integer", "minimum": 0},
                    "width": {"type": "integer", "minimum": 4},
                    "height": {"type": "integer", "minimum": 2},
                },
            },
            "orientation": {
                "type": "string",
                "enum": ["horizontal", "vertical"],
                "description": "Bar fill direction (default: horizontal left-to-right).",
            },
            "current_hp_pct": {
                "type": "number",
                "minimum": 10,
                "maximum": 100,
                "description": "Approximate current HP percentage on this screenshot (default: 100).",
            },
        },
    },
    "annotations": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}


def _decode_rgb(png_bytes: bytes) -> np.ndarray:
    with Image.open(io.BytesIO(png_bytes)) as img:
        return np.asarray(img.convert("RGB"), dtype=np.float32)


def _border_signature(rgb: np.ndarray, x: int, y: int, w: int, h: int) -> list[float] | None:
    """Sample a thin border strip around the bar to detect full-screen UI occlusion."""
    height, width, _ = rgb.shape
    samples: list[np.ndarray] = []
    pad = 3
    if y >= pad:
        samples.append(rgb[y - pad : y, x : x + w].reshape(-1, 3))
    if y + h + pad <= height:
        samples.append(rgb[y + h : y + h + pad, x : x + w].reshape(-1, 3))
    if x >= pad:
        samples.append(rgb[y : y + h, x - pad : x].reshape(-1, 3))
    if x + w + pad <= width:
        samples.append(rgb[y : y + h, x + w : x + w + pad].reshape(-1, 3))
    if not samples:
        return None
    merged = np.concatenate(samples, axis=0)
    if merged.size == 0:
        return None
    med = np.median(merged, axis=0)
    return [round(float(med[0]), 1), round(float(med[1]), 1), round(float(med[2]), 1)]


class HudAnchorMonitor:
    """Persists self-anchored normalized HUD regions and measures generic bar fill."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._anchors: dict[str, list[dict[str, Any]]] = {}
        self._load()

    @classmethod
    def for_memory_dir(cls, fallback: Path) -> HudAnchorMonitor:
        memory_dir = os.environ.get("VISTA_MEMORY_DIR", "").strip()
        base = Path(memory_dir) if memory_dir else fallback
        return cls(base / "hud_anchors.json")

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, ValueError):
            return
        if isinstance(raw, dict):
            loaded: dict[str, list[dict[str, Any]]] = {}
            for k, v in raw.items():
                if k not in ANCHOR_KINDS:
                    continue
                if isinstance(v, list):
                    items = [x for x in v if isinstance(x, dict) and "norm_box" in x]
                    if items:
                        loaded[k] = items[:MAX_ANCHORS_PER_KIND]
                elif isinstance(v, dict) and "norm_box" in v:
                    loaded[k] = [v]
            self._anchors = loaded

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        atomic_write_text(
            self.path,
            json.dumps(self._anchors, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )

    def has_anchor(self, kind: str = "hp_bar") -> bool:
        return bool(self._anchors.get(kind))

    @staticmethod
    def _same_slot(box_a: list[float], box_b: list[float]) -> bool:
        cx_a, cy_a = box_a[0] + box_a[2] / 2.0, box_a[1] + box_a[3] / 2.0
        cx_b, cy_b = box_b[0] + box_b[2] / 2.0, box_b[1] + box_b[3] / 2.0
        return (abs(cx_a - cx_b) <= min(box_a[2], box_b[2]) / 2
                and abs(cy_a - cy_b) <= min(box_a[3], box_b[3]) / 2)

    def register(
        self,
        png_bytes: bytes,
        region: dict[str, int],
        *,
        kind: str = "hp_bar",
        orientation: str = "horizontal",
        current_hp_pct: float = 100.0,
    ) -> dict[str, Any]:
        if kind not in ANCHOR_KINDS:
            raise ValueError(f"Unsupported anchor kind: {kind}")
        if orientation not in ("horizontal", "vertical"):
            raise ValueError("orientation must be 'horizontal' or 'vertical'")
        rgb = _decode_rgb(png_bytes)
        height, width, _ = rgb.shape
        x = int(region["x"])
        y = int(region["y"])
        w = int(region["width"])
        h = int(region["height"])
        if x < 0 or y < 0 or w < 4 or h < 2 or x + w > width or y + h > height:
            raise ValueError(f"Anchor region must fit within {width}x{height} image.")

        crop = rgb[y : y + h, x : x + w]
        hp_frac = max(0.10, min(1.0, float(current_hp_pct) / 100.0))
        if orientation == "horizontal":
            head_len = max(2, min(w, int(round(w * hp_frac * 0.45))))
            head = crop[:, :head_len, :]
        else:
            head_len = max(2, min(h, int(round(h * hp_frac * 0.45))))
            head = crop[h - head_len :, :, :]

        flat = head.reshape(-1, 3)
        fill_med = np.median(flat, axis=0)
        dists = np.linalg.norm(flat - fill_med, axis=1)
        tol = float(max(36.0, min(72.0, float(np.percentile(dists, 80)) * 1.8 + 24.0)))
        border_rgb = _border_signature(rgb, x, y, w, h)

        anchor = {
            "kind": kind,
            "aspect": width / height,
            "orientation": orientation,
            "norm_box": [
                round(x / width, 6),
                round(y / height, 6),
                round(w / width, 6),
                round(h / height, 6),
            ],
            "fill_rgb": [round(float(fill_med[0]), 1), round(float(fill_med[1]), 1), round(float(fill_med[2]), 1)],
            "color_tol": round(tol, 1),
            "border_rgb": border_rgb,
            "calibrated_hp_pct": round(float(current_hp_pct), 1),
        }
        measured = self._measure_single(rgb, anchor)
        if (not measured or measured["hp_ratio"] is None
                or abs(measured["hp_ratio"] - hp_frac) > 0.10):
            raise ValueError("Visible fill disagrees with HP. Check the full bar and current percentage.")
        existing = list(self._anchors.get(kind) or [])
        replaced = False
        for idx, item in enumerate(existing):
            if self._same_slot(item["norm_box"], anchor["norm_box"]):
                existing[idx] = anchor
                replaced = True
                break
        if not replaced:
            existing.append(anchor)
            if len(existing) > MAX_ANCHORS_PER_KIND:
                existing = existing[-MAX_ANCHORS_PER_KIND:]
        self._anchors[kind] = existing
        self._save()
        return {**anchor, "anchor_count": len(existing), "initial_measure": measured}

    def _measure_single(self, rgb: np.ndarray, anchor: dict[str, Any]) -> dict[str, Any] | None:
        height, width, _ = rgb.shape
        if abs(width / height / anchor.get("aspect", width / height) - 1) > 0.03:
            return None
        nx, ny, nw, nh = anchor["norm_box"]
        x = max(0, min(width - 1, int(round(nx * width))))
        y = max(0, min(height - 1, int(round(ny * height))))
        w = max(4, min(width - x, int(round(nw * width))))
        h = max(2, min(height - y, int(round(nh * height))))
        crop = rgb[y : y + h, x : x + w]
        if crop.size == 0:
            return None

        fill_rgb = np.array(anchor["fill_rgb"], dtype=np.float32)
        tol = float(anchor.get("color_tol", 45.0))
        dist = np.linalg.norm(crop - fill_rgb, axis=2)
        matched = dist <= tol
        hue = fill_rgb - fill_rgb.mean()
        if np.ptp(fill_rgb) >= 35:
            pixels = crop - crop.mean(axis=2, keepdims=True)
            cosine = (pixels @ hue) / np.maximum(1, np.linalg.norm(pixels, axis=2)*np.linalg.norm(hue))
            matched |= (cosine >= .94) & (np.ptp(crop, axis=2) >= .55*np.ptp(fill_rgb))

        orientation = anchor.get("orientation", "horizontal")
        if orientation == "horizontal":
            # Per-column match ratio tolerates overlaid HP numbers in the middle of the bar.
            col_ratio = matched.mean(axis=0)
            filled = col_ratio >= 0.30
        else:
            row_ratio = matched.mean(axis=1)[::-1]  # bottom-to-top
            filled = row_ratio >= 0.30

        length = int(filled.size)
        if length == 0:
            return None

        # Detect full-screen UI occlusion before reporting low HP.
        head_window = max(2, min(length, max(3, length // 10)))
        head_ratio = float(filled[:head_window].mean())
        occluded = False
        border_ref = anchor.get("border_rgb")
        if head_ratio < 0.25:
            if border_ref is not None:
                cur_border = _border_signature(rgb, x, y, w, h)
                if cur_border is not None:
                    b_dist = float(
                        np.linalg.norm(
                            np.array(cur_border, dtype=np.float32)
                            - np.array(border_ref, dtype=np.float32)
                        )
                    )
                    if b_dist > 55.0:
                        occluded = True
            if not occluded:
                crop_std = float(crop.std())
                crop_med = np.median(crop.reshape(-1, 3), axis=0)
                if crop_std < 10.0 and float(crop_med.mean()) > 175.0:
                    occluded = True

        if occluded:
            return {"occluded": True, "hp_ratio": None, "bleeding": False}

        # Find the rightmost sustained filled position (allowing 1-2px text gaps).
        if length >= 3:
            win = np.convolve(filled.astype(int), np.ones(3, dtype=int), mode="same")
            sustained = np.flatnonzero(win >= 2)
        else:
            sustained = np.flatnonzero(filled)

        if not sustained.size or sustained[0] > max(2, length * .06):
            return None
        end = int(sustained[-1]) + 1
        if filled[:end].mean() < .55:
            return None
        hp_ratio = end / length
        hp_ratio = round(max(0.0, min(1.0, hp_ratio)), 3)
        return {
            "occluded": False,
            "hp_ratio": hp_ratio,
            "bleeding": hp_ratio < 0.65,
        }

    def measure(self, png_bytes: bytes, *, kind: str = "hp_bar") -> dict[str, Any] | None:
        anchors = self._anchors.get(kind)
        if not anchors:
            return None
        try:
            rgb = _decode_rgb(png_bytes)
        except Exception:
            return None
        visible_results: list[dict[str, Any]] = []
        for anchor in anchors:
            res = self._measure_single(rgb, anchor)
            if res is not None and not res.get("occluded"):
                visible_results.append(res)
        if not visible_results:
            return {"occluded": True, "hp_ratio": None, "bleeding": False}
        ratios = [res["hp_ratio"] for res in visible_results]
        if max(ratios) - min(ratios) > .09:
            return {"occluded": False, "conflict": True, "hp_ratio": None, "bleeding": False}
        return min(visible_results, key=lambda result: result["hp_ratio"])
