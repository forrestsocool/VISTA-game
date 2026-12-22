"""Cloud-phone survival decisions. No model calls, game IDs or fixed HUD positions."""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections import deque
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .survival_vision import Reading


@dataclass(frozen=True)
class Decision:
    wait_ms: int = 3000
    urgent: bool = False
    confirmed: bool = False
    reason: str = ""
    eta: float | None = None


class Risk:
    def __init__(self):
        self.reset()

    def reset(self):
        self.samples = deque(maxlen=12)
        self.safe_until = self.checked_until = -1
        self.last_urgent = None
        self.low_supply = False

    def report(self, row, now):
        self.reset()
        self.safe_until = now + 30 if row.get("safe") else -1
        self.checked_until = now + 180 if row.get("safe") is False else -1
        self.low_supply = row.get("supply", 21) <= 20 or row.get("auto") is False

    def observe(self, reading: Reading, now: float) -> Decision:
        pct = reading.pct
        if pct is None or now < self.safe_until:
            self.samples.clear()
            self.last_urgent = None
            if now < self.safe_until:
                return Decision(30000)
            return Decision(
                reason="HP unavailable or conflicting. Verify HUD before continuing."
            )
        if self.samples and now - self.samples[-1][0] > 4:
            self.samples.clear()
            self.last_urgent = None
        self.samples.append((now, pct))
        while now - self.samples[0][0] > 8:
            self.samples.popleft()
        elapsed = now - self.samples[0][0]
        loss = self.samples[0][1] - pct
        eta = None
        if elapsed >= 1 and len(self.samples) >= 3 and loss >= 5:
            eta = round(pct * elapsed / loss, 1)
        urgent = pct < 45 or (eta is not None and eta <= 12)
        confirmed = (
            urgent
            and self.last_urgent is not None
            and 0.4 <= now - self.last_urgent <= 3
        )
        # Interleaved action/video frames can be closer than 400 ms. Do not
        # move the confirmation window forward on every such frame.
        if not urgent:
            self.last_urgent = None
        elif confirmed or self.last_urgent is None or now - self.last_urgent > 3:
            self.last_urgent = now
        if urgent:
            return Decision(
                3000,
                True,
                confirmed,
                f"HP {pct:.0f}%. Disengage now via a verified free route.",
                eta,
            )
        if self.low_supply or pct < 70 or loss >= 5:
            return Decision(
                reason="Check HP, auto recovery and supplies before waiting.", eta=eta
            )
        return Decision(10000 if now < self.checked_until else 3000, eta=eta)


def zone_key(zone):
    # An encounter/difficulty is stored separately; remove trailing display annotations.
    label = unicodedata.normalize("NFKC", zone).casefold()
    return " ".join(re.sub(r"\s*\([^()]+\)\s*$", "", label).split())


class Ledger:
    """Sparse, evidence-linked observations scoped to the existing game memory."""

    def __init__(self, directory: Path, run: str):
        self.path = directory / "survival.sqlite3"
        self.run = run

    def add(self, event, row, now):
        with closing(sqlite3.connect(self.path, timeout=0.5)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS reports(
                run TEXT, event INTEGER, ts REAL, payload TEXT, PRIMARY KEY(run,event))""")
            db.execute(
                "INSERT INTO reports VALUES(?,?,?,?)",
                (self.run, event, now, json.dumps(row, ensure_ascii=False)),
            )

    def summary(self):
        if not self.path.exists():
            return {"avoid": {}}
        with closing(
            sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=0.5)
        ) as db:
            rows = db.execute(
                "SELECT run,event,ts,payload FROM reports ORDER BY rowid"
            ).fetchall()
        avoid = {}
        power = base = previous = latest = None
        burn = deaths = 0
        for run, event, ts, payload in rows:
            r = json.loads(payload)
            zone = zone_key(r["zone"])
            key = zone + (
                "/" + r["difficulty"].casefold() if r.get("difficulty") else ""
            )
            latest = dict(r, run=run, event=event, time=ts)
            if "power" in r and not r.get("buffed"):
                power = r["power"]
                if base is None:
                    base = power
                avoid = {
                    k: v
                    for k, v in avoid.items()
                    if not v["power"] or power * 10 < v["power"] * 11
                }
                if r.get("upgrade") and r.get("retry_zone"):
                    retry = zone_key(r["retry_zone"])
                    if r.get("difficulty"):
                        retry += "/" + r["difficulty"].casefold()
                    if retry in avoid and power > (avoid[retry]["power"] or power):
                        del avoid[retry]
            if r.get("status") == "died":
                deaths += 1
                count = avoid.get(key, {}).get("deaths", 0) + 1
                avoid[key] = dict(
                    power=power,
                    deaths=count,
                    event=event,
                    run=run,
                    hold=count >= (2 if r.get("encounter") == "boss" else 1),
                )
            if (
                r.get("safe")
                or r.get("status") in ("revived", "died")
                or previous
                and previous[:2] != (run, key)
            ):
                burn, previous = 0, None
            if "supply" in r and not r.get("safe"):
                if previous and 0 < ts - previous[2] <= 600:
                    burn = round(
                        max(0, previous[3] - r["supply"]) * 60 / (ts - previous[2]), 2
                    )
                else:
                    burn = 0
                previous = (run, key, ts, r["supply"])
        minutes = round(previous[3] / burn, 1) if burn and previous else None
        return dict(
            latest=latest,
            power=power,
            initial_power=base,
            burn_per_min=burn,
            supply_minutes=minutes,
            deaths=deaths,
            avoid=avoid,
        )


def review(directory, run, mode):
    """Optional evidence in the existing audit; no independent audit or new goals."""
    if mode != "guard":
        return {}
    try:
        summary = Ledger(directory.resolve(), run).summary()
        if not summary.get("latest"):
            return {}
        summary["avoid"] = dict(list(summary["avoid"].items())[-4:])
        summary["latest"] = {
            k: v
            for k, v in summary["latest"].items()
            if k not in {"digits", "bar", "direction"}
        }
        return {"survival": summary}
    except (OSError, ValueError, sqlite3.Error):
        return {}
