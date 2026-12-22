"""Same-frame player HUD detail. Never an action reference."""

import io
import os

from PIL import Image

PROMPT = (
    "The HP detail is a magnified crop of this same screen. Use only the main "
    "screen for coordinates. Identify the PLAYER health row by its position, "
    "icon and fill, excluding mana, target and companion rows. Read the current "
    "and maximum digits independently, keeping leading digits and removing "
    "thousands separators. Cross-check the ratio against the fill. If obscured, "
    "inconsistent or ambiguous return hp=null. Never infer digits from fill."
)


def detail_png(data, monitor):
    if not monitor or not monitor.active or os.getenv("VISTA_HP_DETAIL", "1") == "0":
        return None
    gauges = monitor.gauges
    digits = monitor.digits
    if not gauges and not digits:
        return None
    with Image.open(io.BytesIO(data)) as image:
        if gauges:
            g = gauges[0]
            x, y, w, h = g.box
            sx, sy = image.width / g.size[0], image.height / g.size[1]
            if abs(sx / sy - 1) > 0.03:
                return None
        else:
            x, y, w, h = digits[:4]
            sx = sy = 1
        # Include the adjacent resource as context, without changing the colours.
        px, py = max(10, w * 0.14), max(10, h * 1.15)
        box = (
            max(0, round((x - px) * sx)),
            max(0, round((y - py) * sy)),
            min(image.width, round((x + w + px) * sx)),
            min(image.height, round((y + h + py) * sy)),
        )
        if box[2] <= box[0] or box[3] <= box[1]:
            return None
        patch = image.crop(box)
        scale = min(5, 1120 / max(patch.size))
        out = io.BytesIO()
        patch.resize(
            tuple(max(1, round(v * scale)) for v in patch.size),
            Image.Resampling.LANCZOS,
        ).save(out, "PNG")
        return out.getvalue()
