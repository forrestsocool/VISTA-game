"""Offline evaluation, in supplied order. Never opens a browser or modifies a run."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from PIL import Image

from .survival import Risk
from .survival_vision import Gauge, ocr_hp, read_hp


def replay(
    reference,
    bar,
    hp,
    frames,
    *,
    output=None,
    direction="right",
    digits=None,
    interval=None,
):
    with Image.open(reference) as image:
        gauge = Gauge.learn(image, bar, hp, direction)
    if output:
        with output.open("x", encoding="utf8") as f:
            json.dump({"gauges": [asdict(gauge)], "digits": digits}, f)
    risk = Risk()
    for index, path in enumerate(frames):
        with Image.open(path) as image:
            reading = read_hp(image, [gauge], ocr_hp(image, digits))
        # Unlabelled archive frames are independent, not one second apart.
        if interval is None:
            risk.reset()
        decision = risk.observe(reading, index * (interval or 0))
        yield dict(frame=path.name, **asdict(reading), **asdict(decision))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    parser.add_argument("frames", type=Path, nargs="+")
    parser.add_argument("--bar", nargs=4, type=int, required=True)
    parser.add_argument("--hp", type=float, required=True)
    parser.add_argument("--direction", default="right")
    parser.add_argument("--digits", nargs=5, type=int)
    parser.add_argument(
        "--interval", type=float, help="Seconds between evenly spaced frames"
    )
    parser.add_argument(
        "--output", type=Path, help="New calibration file for shadow mode"
    )
    for row in replay(**vars(parser.parse_args())):
        print(json.dumps(row))


if __name__ == "__main__":
    main()
