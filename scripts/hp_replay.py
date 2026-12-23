"""Replay reviewed HP threshold cases, without a browser, model or live device.

After hp_review.py, run with PYTHONPATH=src and a saved M3 gauges.json.
Only the HUD was saved. Place it on a blank canvas at calibration resolution.
Each decision starts with a fresh guard, without prior alarms or video state.
"""

import argparse
import csv
import io
import json
import tempfile
from pathlib import Path

from PIL import Image

from vista.benchmarks.cloudphone.survival_monitor import Monitor


def replay(root, config):
    gauges = json.loads(config.read_text(encoding="utf-8"))
    size = tuple(gauges["gauges"][0]["size"])
    results = []
    with (root / "verified.csv").open(encoding="utf-8-sig", newline="") as stream:
        for item in csv.DictReader(stream):
            if not item["thumb"] or item["label"] not in {"ok", "low"}:
                continue
            with Image.open(root / "thumbs" / Path(item["thumb"]).name) as patch:
                if patch.size != (round(size[0] * 0.225), round(size[1] * 0.075)):
                    raise ValueError("HUD size differs from calibration")
                canvas = Image.new("RGB", size)
                canvas.paste(patch)
            buf = io.BytesIO()
            canvas.save(buf, "PNG", compress_level=1)
            with tempfile.TemporaryDirectory() as work:
                path = Path(work)
                (path / "gauges.json").write_text(json.dumps(gauges))
                guard = Monitor("guard", path, path)
                guard.before_action(
                    int(item["event"]),
                    json.loads(item["hp"] or "null"),
                    item["action"],
                    item["rescue"] or None,
                    buf.getvalue(),
                    confidence=int(item["hp_confidence"])
                    if item.get("hp_confidence")
                    else None,
                )
                decision = json.loads(guard.trace.read_text().splitlines()[-1])
            results.append(dict(id=item["id"], label=item["label"], replay=decision))
    (root / "replay.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    for label in ("low", "ok"):
        values = [r["replay"]["effective"] for r in results if r["label"] == label]
        print(
            label,
            len(values),
            "classified low",
            sum(v is not None and v < 45 for v in values),
            "unknown",
            values.count(None),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    replay(args.root, args.config)
