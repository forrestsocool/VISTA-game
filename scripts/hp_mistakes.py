"""Index retained M3 survival decisions without copying full run logs or changing them."""

import argparse
import gzip
import io
import json
import tarfile
from pathlib import Path


def decisions(root, device):
    for trace in sorted(root.glob(f"cloudphone-{device}-*/survival.jsonl")):
        run = trace.parent
        with trace.open() as stream:
            for line_no, line in enumerate(stream, 1):
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("origin") != "decision":
                    continue
                event = row["event"]
                if not isinstance(event, int):
                    continue
                stem = run / f"run/artifacts/context/visuals/turn_{event:06}_frame_0"
                path = next(
                    (
                        stem.with_suffix(ext)
                        for ext in (".webp", ".png", ".jpg", ".jpeg")
                        if stem.with_suffix(ext).is_file()
                    ),
                    stem.with_suffix(".webp"),
                )
                local, reported = row.get("local"), row.get("reported")
                reasons = []
                if row.get("conflict"):
                    reasons.append("conflict")
                if local is not None and reported is not None:
                    if (local < 45) != (reported < 45):
                        reasons.append("threshold")
                    if abs(local - reported) > 9:
                        reasons.append("difference")
                if local is None or reported is None:
                    reasons.append("missing")
                if not path.is_file():
                    reasons.append("no_frame")
                yield dict(
                    id=f"{run.name}:{line_no}",
                    run=run.name,
                    frame=str(path),
                    reasons=reasons,
                    **{
                        k: row.get(k)
                        for k in (
                            "event",
                            "ts",
                            "hp",
                            "reported",
                            "hp_confidence",
                            "selected",
                            "threshold",
                            "disagreement",
                            "local",
                            "local_source",
                            "effective",
                            "danger",
                            "rescue",
                            "blocked",
                            "action",
                        )
                    },
                )


def export(items, output):
    """Capture the decision index and matching M3 corner crops in a single pass."""
    from PIL import Image

    output.mkdir(parents=True, exist_ok=True)
    with (
        gzip.open(output / "decisions.jsonl.gz", "xt", encoding="utf-8") as logs,
        tarfile.open(output / "crops.tar", "x") as archive,
    ):
        for item in items:
            print(json.dumps(item, separators=(",", ":")), file=logs)
            if not {"threshold", "difference", "conflict"}.intersection(
                item["reasons"]
            ):
                continue
            try:
                with Image.open(item["frame"]) as image:
                    corner = image.crop(
                        (0, 0, round(image.width * 0.225), round(image.height * 0.075))
                    )
                    buf = io.BytesIO()
                    corner.save(buf, "PNG", compress_level=1)
            except OSError:
                continue
            info = tarfile.TarInfo(item["id"].replace(":", "-") + ".png")
            info.size = buf.tell()
            buf.seek(0)
            archive.addfile(info, buf)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("runs"))
    parser.add_argument("--device", default="m3")
    parser.add_argument(
        "--export", type=Path, help="New snapshot directory for hp_review.py"
    )
    args = parser.parse_args()
    if not args.device.startswith("m") or not args.device[1:].isdigit():
        parser.error("expected a device such as m3")
    items = decisions(args.root, args.device)
    if args.export:
        export(items, args.export)
    else:
        for item in items:
            print(json.dumps(item, separators=(",", ":")))
