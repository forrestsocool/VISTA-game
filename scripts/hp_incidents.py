"""Print raw context windows for death reports, revivals and escape attempts."""

import argparse
import json
from pathlib import Path


def timeline(run):
    path = run / "hp-trace.jsonl"
    for part in [*(run / f"{path.name}.{i}" for i in range(5, 0, -1)), path]:
        if part.exists():
            with part.open(encoding="utf-8") as source:
                for line in source:
                    try:
                        yield json.loads(line)
                    except ValueError:
                        continue


def incident(row):
    if row.get("status") in ("died", "revived"):
        return row["status"]
    if row["kind"] == "request" and row["args"].get("rescue") in ("escape", "revive"):
        return row["args"]["rescue"]
    if row["kind"] == "intervene" or row.get("origin") == "escape":
        return "host"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--before", type=int, default=120)
    parser.add_argument("--after", type=int, default=60)
    parser.add_argument(
        "--only", choices=["died", "revived", "escape", "revive", "host"]
    )
    args = parser.parse_args()
    windows = []
    for row in timeline(args.run):
        tag = incident(row)
        if tag and (not args.only or tag == args.only):
            lo, hi = row["mono"] - args.before, row["mono"] + args.after
            if windows and windows[-1][1] >= lo:
                windows[-1][1] = max(hi, windows[-1][1])
            else:
                windows.append([lo, hi])
    idx = 0
    for row in timeline(args.run):
        while idx < len(windows) and row["mono"] > windows[idx][1]:
            idx += 1
        if idx == len(windows):
            break
        if row["mono"] >= windows[idx][0]:
            print(json.dumps(dict(window=idx, **row), ensure_ascii=False))
