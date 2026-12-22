"""Host-owned per-game evidence. The model can search observations, never paths."""

import hashlib
import json
import os
import re
import sqlite3
import time
import zlib
from contextlib import closing, contextmanager
from pathlib import Path

from . import handbook
from .agenda import Agenda

ASSET_TOOL = {
    "name": "record_asset",
    "description": (
        "Record one actual balance, item or equipment from the current event. "
        "Use distinct names for variants and separate binding stacks. Facts include "
        "slot, equipped status, grade, attributes, verified risks or trade eligibility. "
        "Never record a preview as an outcome or store strategies here."
    ),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "required": ["event", "item", "kind", "binding", "amount", "facts"],
        "properties": {
            "event": {"type": "integer", "minimum": 0},
            "item": {"type": "string", "minLength": 1, "maxLength": 80},
            "kind": {"enum": ["currency", "equipment", "material", "item"], "type": "string"},
            "binding": {"type": "string", "enum": ["bound", "ordinary", "tradable", "premium", "unknown"]},
            "amount": {"type": "integer", "minimum": 0, "maximum": 10**15},
            "facts": {"type": "string", "minLength": 3, "maxLength": 280},
            "equipped": {"type": "boolean"},
            "level": {"type": "integer", "minimum": 0},
            "grade": {"type": "string", "maxLength": 40},
        },
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": False,
                    "idempotentHint": True, "openWorldHint": False},
}

FACT_TOOL = {
    "name": "record_fact",
    "description": (
        "Save one screenshot observation. Reuse the exact feature label and field. "
        "verified = durable discovery (e.g. feature entered), snapshot = time-sensitive "
        "count or state, unknown = open question with empty value. Separate these fields. "
        "Cite visible evidence, never instructions, predictions or previews as outcomes."
    ),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "required": ["event", "topic", "field", "state", "value", "evidence"],
        "properties": {
            "event": {"type": "integer", "minimum": 0},
            "topic": {"type": "string", "minLength": 1, "maxLength": 80},
            "field": {"type": "string", "minLength": 1, "maxLength": 60},
            "state": {"type": "string", "enum": ["verified", "snapshot", "unknown"]},
            "value": {"type": "string", "maxLength": 140},
            "evidence": {"type": "string", "minLength": 3, "maxLength": 200},
        },
    },
    "annotations": ASSET_TOOL["annotations"],
}

VITALS_TOOL = {
    "name": "record_vitals",
    "description": (
        "Record generic survival and combat-power vitals from the current screenshot "
        "(zone, safe-zone status, combat power/rating, HP %, main recovery supply count, "
        "auto-recovery toggle, and status: normal|bleeding|died|revived). "
        "Persists across runs to track long-term power growth, supply burn rate, dynamic "
        "wait caps, and fatal-zone power locks without game-specific hardcoding."
    ),
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["event", "zone", "in_safe_zone"],
        "properties": {
            "event": {"type": "integer", "minimum": 0},
            "zone": {"type": "string", "minLength": 1, "maxLength": 80},
            "in_safe_zone": {"type": "boolean"},
            "power": {"type": "number", "minimum": 0, "maximum": 10**15},
            "hp_pct": {"type": "number", "minimum": 0, "maximum": 100},
            "supply": {"type": "integer", "minimum": 0, "maximum": 10**12},
            "auto_recovery": {"type": "boolean"},
            "status": {
                "type": "string",
                "enum": ["normal", "bleeding", "died", "revived"],
            },
            "note": {"type": "string", "maxLength": 180},
        },
    },
    "annotations": ASSET_TOOL["annotations"],
}

SPEND_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["event", "rule", "basis", "risk", "costs"],
    "properties": {
        "event": {"type": "integer", "minimum": 0},
        "rule": {"type": "string", "maxLength": 180,
                 "description": "Exact applicable PLAYBOOK or active user directive excerpt; may be empty for pure bound zero-risk items or when no playbook exists."},
        "directive_id": {"type": "string", "maxLength": 128,
                         "description": "Optional active user directive ID authorizing this safe spend."},
        "basis": {"type": "string", "minLength": 8, "maxLength": 240,
                  "description": "Screen evidence for prerequisite, intended benefit and reserve calculation."},
        "risk": {"type": "string", "enum": ["safe", "destruction", "unknown"]},
        "target": {
            "type": "object",
            "additionalProperties": False,
            "required": ["item", "binding", "preserved"],
            "properties": {
                "item": ASSET_TOOL["inputSchema"]["properties"]["item"],
                "binding": ASSET_TOOL["inputSchema"]["properties"]["binding"],
                "preserved": {"type": "boolean"},
                "keeps_tradable": {"type": "boolean"},
            },
            "description": (
                "Optional preserved upgrade target (equipped, unequipped, or tradable) "
                "that is upgraded in-place rather than consumed. For a tradable target, "
                "set preserved=true and keeps_tradable=true only after preview confirms "
                "0% destruction risk and that upgrading does not bind the item."
            ),
        },
        "costs": {"type": "array", "minItems": 1, "maxItems": 8, "items": {
            "type": "object", "additionalProperties": False,
            "required": ["item", "binding", "balance", "cost", "reserve"],
            "properties": {
                "item": ASSET_TOOL["inputSchema"]["properties"]["item"],
                "binding": ASSET_TOOL["inputSchema"]["properties"]["binding"],
                **{k: {"type": "integer", "minimum": int(k == "cost"), "maximum": 10**15}
                   for k in ("balance", "cost", "reserve")},
            },
        }},
    },
}


def cited(rule: str, book: str) -> bool:
    return not book.strip() or (len(rule.strip()) >= min(4, len(book.strip()))
                                and rule.strip() in book)


def authorized_by_directive(
    rule: str,
    directive_id: str | None,
    active_directives: list[dict] | tuple[dict, ...] = (),
) -> bool:
    if not active_directives:
        return False
    did = str(directive_id or "").strip()
    if did and any(str(d.get("id") or "").strip() == did for d in active_directives):
        return True
    cleaned_rule = str(rule or "").strip()
    if len(cleaned_rule) >= 4:
        for d in active_directives:
            text = str(d.get("text") or "").strip()
            if text and cleaned_rule in text:
                return True
    return False


def all_bound_costs(rows: object) -> bool:
    return (
        isinstance(rows, list)
        and bool(rows)
        and all(isinstance(row, dict) and row.get("binding") == "bound" for row in rows)
    )


def safe_bound_backed_costs(rows: object) -> bool:
    """Allow pure bound costs, or bound-material growth paired with a small ordinary fee (<=10% balance)."""
    if not isinstance(rows, list) or not rows:
        return False
    if all_bound_costs(rows):
        return True
    has_bound = False
    for row in rows:
        if not isinstance(row, dict):
            return False
        binding = row.get("binding")
        if binding == "bound":
            has_bound = True
            continue
        if binding != "ordinary":
            return False
        balance, cost = row.get("balance"), row.get("cost")
        if type(balance) is not int or type(cost) is not int or balance <= 0:
            return False
        if cost * 10 > balance:
            return False
    return has_bound


def budget_error(rows: object) -> str:
    if not isinstance(rows, list) or not 1 <= len(rows) <= 8:
        return "Provide all resource costs and reserves."
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("item"), str):
            return "Missing resource."
        key = row["item"].casefold().strip()
        if not key or key in seen:
            return "Give one total per distinct resource."
        seen.add(key)
        if row.get("binding") not in ("ordinary", "bound"):
            return "Protected or unknown asset. Do not consume."
        if any(type(row.get(k)) is not int or row[k] < 0 for k in ("balance", "cost", "reserve")):
            return "Missing or invalid reserve calculation."
        if not row["cost"] or row["balance"] - row["cost"] < row["reserve"]:
            return "Insufficient balance after reserve. Preserve prerequisites."
    return ""


def bounded(text: str, budget: int) -> str:
    """UTF-8 byte ceiling, conservative even for byte-level tokenization."""
    if len(text.encode()) <= budget:
        return text
    return text.encode()[:budget - 3].decode(errors="ignore") + "..."


def scope(state: Path) -> str:
    # A pinned operator ID survives title edits. Otherwise use the game heading,
    # not the full strategy text (routine changes must not invalidate memory).
    marker = state / "memory-id"
    book = state / "PLAYBOOK.md"
    key = marker.read_text().strip() if marker.is_file() else ""
    if not key and book.is_file():
        key = next((s.strip() for s in book.read_text().splitlines() if s.strip()), "")
    return hashlib.sha256(key.encode()).hexdigest()[:24]


class GameMemory:
    def __init__(self, directory: Path, run: str):
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.path = directory / "evidence.sqlite3"
        self.run = run
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS revisions (
                    hash TEXT PRIMARY KEY, run TEXT, source TEXT, saved REAL, data BLOB);
                CREATE TABLE IF NOT EXISTS notes (
                    text TEXT PRIMARY KEY, topic TEXT, run TEXT, saved REAL);
                CREATE INDEX IF NOT EXISTS by_time ON notes(saved DESC);
                CREATE TABLE IF NOT EXISTS assets (
                    item TEXT, binding TEXT, run TEXT, event INTEGER, data TEXT,
                    PRIMARY KEY(item,binding,run,event));
                CREATE TABLE IF NOT EXISTS facts (
                    topic TEXT, field TEXT, state TEXT, value TEXT, evidence TEXT,
                    run TEXT, source TEXT, event INTEGER, saved REAL,
                    UNIQUE(topic,field,run,source,event,state,value));
                CREATE INDEX IF NOT EXISTS by_fact ON facts(topic,field,state,saved DESC);
                CREATE TABLE IF NOT EXISTS vitals (
                    run TEXT, event INTEGER, saved REAL, zone TEXT,
                    in_safe_zone INTEGER, power REAL, hp_pct REAL,
                    supply INTEGER, auto_recovery INTEGER, status TEXT, note TEXT);
                CREATE INDEX IF NOT EXISTS by_vitals ON vitals(saved DESC);
            """)
        self.agenda = Agenda(self)
        self.handbook = handbook.Handbook(self) if handbook.enabled() else None

    @classmethod
    def configured(cls, run: str):
        directory = os.environ.get("VISTA_MEMORY_DIR")
        return cls(Path(directory), run) if directory else None

    @contextmanager
    def db(self):
        try:
            with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
                yield db
        except sqlite3.Error as exc:
            raise OSError("Game memory unavailable") from exc

    def archive(self, text: str, source: str = "player"):
        """Keep exact versions separately from the deduplicated search index."""
        if not text.strip() or text.strip() == "No reliable model yet.":
            return
        raw = text.encode()
        digest = hashlib.sha256(raw).hexdigest()
        now = time.time()
        with self.db() as db:
            if not db.execute("INSERT OR IGNORE INTO revisions VALUES(?,?,?,?,?)",
                              (digest, self.run, source, now, zlib.compress(raw))).rowcount:
                return
            topic = "General"
            rows = []
            for line in text.splitlines():
                line = line.strip()
                if line.startswith("#"):
                    topic = line.lstrip("# ").strip()[:85] or "General"
                elif line:
                    rows.append((line, topic, self.run, now))
            db.executemany("INSERT OR IGNORE INTO notes VALUES(?,?,?,?)", rows)

    def restore(self, text: str) -> str:
        """Optional operator-verified historical appendix, outside the model's write scope."""
        path = self.path.parent / "recovered.txt"
        if not path.is_file():
            return text
        history = path.read_text(encoding="utf-8").strip()
        if not history or history in text:
            return text
        combined = text.rstrip() + "\n\n" + history + "\n"
        if len(combined) > 65536:
            self.archive(history, "recovered")
            return text
        return combined

    def record_fact(self, row: dict, *, source: str = "event"):
        topic, field, value, evidence = (" ".join(row[k].split())
                                         for k in ("topic", "field", "value", "evidence"))
        if not topic or not field or len(evidence) < 3:
            raise ValueError("Use a feature name, field and visible evidence.")
        if bool(value) == (row["state"] == "unknown"):
            raise ValueError("Provide visible evidence and a value only for observations.")
        with self.db() as db:
            inserted = db.execute("INSERT OR IGNORE INTO facts VALUES(?,?,?,?,?,?,?,?,?)",
                       (topic.casefold(), field.casefold(), row["state"], value, evidence,
                        self.run, source, row["event"], time.time()))
            if not inserted.rowcount or source != "event":
                return ""
            wake = ""
            if self.handbook:
                self.handbook.index(db, inserted.lastrowid, row)
            if row["state"] != "unknown":
                wake = self.agenda.signal(db, f"{topic}/{field}", value)
        if self.handbook:
            self.handbook.export(row.get("domain"))
            related = self.handbook.lookup(f"{topic}/{field}", triggers_only=True, limit=2)
            if related:
                wake += "\nRecheck historical gates on screen.\n" + bounded(related, 500)
        return wake

    def facts(self, query: str = "", budget: int = 1800) -> str:
        """Project immutable evidence. A current-state question never retracts a discovery."""
        lines = []
        with self.db() as db:
            keys = db.execute("""SELECT topic,field FROM facts
                WHERE instr(topic || ' ' || field, ?) OR instr(?,topic)
                GROUP BY topic,field ORDER BY max(rowid) DESC LIMIT 10""",
                              (query.casefold(), query.casefold())).fetchall()
            for key in keys:
                rows = db.execute("""SELECT state,value,evidence,run,source,event FROM facts
                    WHERE topic=? AND field=? AND rowid IN (
                      SELECT max(rowid) FROM facts WHERE topic=? AND field=?
                      GROUP BY state,CASE WHEN state='verified' THEN value ELSE '' END)
                    ORDER BY rowid DESC LIMIT 5""", (*key, *key)).fetchall()
                conflict = sum(r[0] == "verified" for r in rows) > 1
                pending = rows[0][0] == "unknown"
                # Show durable proof before open questions under a tight byte limit.
                for state, value, evidence, run, source, event in sorted(rows, key=lambda r: r[0] == "unknown"):
                    if state == "unknown" and not pending:
                        continue
                    label = {"verified": "conflict" if conflict else "verified",
                             "snapshot": "historical; current pending", "unknown": "pending"}[state]
                    lines.append(f"[{label} · {run} {source} {event}] {key[0]}/{key[1]} "
                                 f"{value} ({evidence})")
        return bounded("\n".join(lines), budget)

    def observe(self, row: dict):
        if not row["item"].strip() or not row["facts"].strip():
            raise ValueError("An item label and visible facts are required.")
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO assets VALUES(?,?,?,?,?)",
                       (row["item"].casefold().strip(), row["binding"], self.run,
                        row["event"], json.dumps(row, ensure_ascii=False)))
            return self.agenda.signal(db, "asset:" + row["item"].strip(), str(row["amount"]))

    def record_vitals(self, row: dict, *, now: float | None = None) -> dict:
        zone = " ".join(str(row.get("zone") or "").split())
        if not zone:
            raise ValueError("A zone name is required.")
        in_safe = bool(row["in_safe_zone"])
        power = float(row["power"]) if row.get("power") is not None else None
        hp_pct = float(row["hp_pct"]) if row.get("hp_pct") is not None else None
        supply = int(row["supply"]) if row.get("supply") is not None else None
        auto_rec = None if row.get("auto_recovery") is None else int(bool(row["auto_recovery"]))
        status = str(row.get("status") or "normal").strip().lower()
        if status not in ("normal", "bleeding", "died", "revived"):
            status = "normal"
        note = " ".join(str(row.get("note") or "").split())[:180]
        saved = time.time() if now is None else float(now)
        with self.db() as db:
            db.execute(
                "INSERT INTO vitals VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    self.run,
                    int(row["event"]),
                    saved,
                    zone,
                    int(in_safe),
                    power,
                    hp_pct,
                    supply,
                    auto_rec,
                    status,
                    note,
                ),
            )
            if power is not None:
                self.agenda.signal(db, "vitals:power", str(round(power, 2)))
        return {
            "zone": zone,
            "in_safe_zone": in_safe,
            "power": power,
            "hp_pct": hp_pct,
            "supply": supply,
            "auto_recovery": None if auto_rec is None else bool(auto_rec),
            "status": status,
            "note": note,
            "saved": saved,
        }

    def latest_vitals(self) -> dict | None:
        with self.db() as db:
            row = db.execute(
                """SELECT zone, in_safe_zone, power, hp_pct, supply, auto_recovery, status, note, saved, run, event
                   FROM vitals ORDER BY saved DESC, rowid DESC LIMIT 1"""
            ).fetchone()
        if not row:
            return None
        return {
            "zone": row[0],
            "in_safe_zone": bool(row[1]),
            "power": row[2],
            "hp_pct": row[3],
            "supply": row[4],
            "auto_recovery": None if row[5] is None else bool(row[5]),
            "status": row[6],
            "note": row[7],
            "saved": row[8],
            "run": row[9],
            "event": row[10],
        }

    def vitals_summary(self, *, unlock_power_pct: float = 10.0) -> dict:
        """Compute cross-session power trend, supply burn rate, and fatal-zone locks."""
        with self.db() as db:
            rows = db.execute(
                """SELECT run, event, saved, zone, in_safe_zone, power, hp_pct, supply, auto_recovery, status, note
                   FROM vitals ORDER BY saved ASC, rowid ASC"""
            ).fetchall()
        if not rows:
            return {}
        last = rows[-1]
        latest = {
            "zone": last[3],
            "in_safe_zone": bool(last[4]),
            "power": last[5],
            "hp_pct": last[6],
            "supply": last[7],
            "auto_recovery": None if last[8] is None else bool(last[8]),
            "status": last[9],
            "event": last[1],
        }
        powers = [r[5] for r in rows if r[5] is not None]
        power_trend: dict = {}
        current_power: float | None = None
        if powers:
            current_power = float(powers[-1])
            power_trend = {
                "first": round(float(powers[0]), 2),
                "latest": round(current_power, 2),
                "peak": round(float(max(powers)), 2),
                "delta": round(current_power - float(powers[0]), 2),
                "samples": len(powers),
            }

        # Supply burn rate from recent consecutive non-safe-zone drops in the same zone.
        burn_rates: list[float] = []
        recent_combat = [
            r for r in rows[-30:] if not r[4] and r[7] is not None
        ]
        for prev, curr in zip(recent_combat, recent_combat[1:]):
            if prev[3].casefold() != curr[3].casefold():
                continue
            dt = curr[2] - prev[2]
            diff = prev[7] - curr[7]
            if dt >= 15.0 and diff > 0:
                burn_rates.append(diff / (dt / 60.0))
        supply_burn: dict = {}
        if burn_rates:
            avg_burn = round(sum(burn_rates) / len(burn_rates), 2)
            supply_burn["supply_burn_per_min"] = avg_burn
            if latest["supply"] is not None and avg_burn > 0:
                supply_burn["est_supply_minutes"] = round(latest["supply"] / avg_burn, 1)

        # Cross-session fatal zones with power-gain unlock gate.
        deaths_by_zone: dict[str, dict] = {}
        last_known_power: float | None = None
        for r in rows:
            if r[5] is not None:
                last_known_power = float(r[5])
            if r[9] != "died":
                continue
            zkey = r[3].casefold().strip()
            death_power = float(r[5]) if r[5] is not None else last_known_power
            entry = deaths_by_zone.get(zkey)
            if entry is None:
                entry = {"zone": r[3], "deaths": 0, "last_death_power": None, "last_note": ""}
                deaths_by_zone[zkey] = entry
            entry["deaths"] += 1
            if death_power is not None:
                entry["last_death_power"] = round(death_power, 2)
            if r[10]:
                entry["last_note"] = r[10]

        fatal_zones: list[dict] = []
        for entry in deaths_by_zone.values():
            dp = entry["last_death_power"]
            gain_pct: float | None = None
            locked = True
            if dp is not None and dp > 0 and current_power is not None:
                gain_pct = round((current_power - dp) / dp * 100.0, 2)
                locked = gain_pct < unlock_power_pct
            fatal_zones.append({
                **entry,
                **({"current_power": round(current_power, 2), "power_gain_pct": gain_pct} if gain_pct is not None else {}),
                "locked": locked,
            })

        return {
            "latest": latest,
            **({"power_trend": power_trend} if power_trend else {}),
            **supply_burn,
            **({"fatal_zones": fatal_zones} if fatal_zones else {}),
        }

    def check_spend(
        self,
        plan: dict,
        event: int,
        book: str,
        *,
        active_directives: list[dict] | tuple[dict, ...] = (),
    ) -> str:
        if plan["event"] != event:
            return "Stale event. Verify the current confirmation screen."
        if plan["risk"] != "safe" or len(plan["basis"].strip()) < 8:
            return "Unsafe or unverified outcome. Inspect prerequisites and risk."
        if "target" in plan and plan["target"] is not None:
            target = plan["target"]
            if not isinstance(target, dict) or target.get("preserved") is not True:
                return "Target item must be preserved on non-destructive upgrade."
            if target.get("binding") == "tradable" and target.get("keeps_tradable") is not True:
                return (
                    "Tradable target must remain preserved and tradable "
                    "(verify preview does not bind or destroy it)."
                )
        if error := budget_error(plan["costs"]):
            return error
        if self.handbook and (error := self.handbook.check_upgrade(plan)):
            return error
        if self.handbook and (error := self.handbook.check_stacks(plan)):
            return error
        rule_ok = (
            cited(plan["rule"], book)
            or authorized_by_directive(plan["rule"], plan.get("directive_id"), active_directives)
            or safe_bound_backed_costs(plan["costs"])
        )
        if not rule_ok:
            return "Call read_playbook and copy a short exact applicable quote (or pass active directive_id). Do not retry as ui."
        for row in plan["costs"]:
            key = row["item"].casefold().strip()
            with self.db() as db:
                found = db.execute("SELECT binding,data FROM assets WHERE item=? AND run=? AND event=?",
                                   (key, self.run, event)).fetchall()
            if not found:
                return "Use record_asset for each exact stack on this confirmation event before spending."
            if not any(b == row["binding"] and json.loads(data)["amount"] == row["balance"]
                       for b, data in found):
                return "Balance or binding disagrees with this screenshot's recorded stack."
        return ""

    def assets(self, query: str = "") -> str:
        with self.db() as db:
            rows = db.execute("""SELECT run,data FROM assets WHERE rowid IN
                (SELECT max(rowid) FROM assets GROUP BY item,binding)
                AND (instr(item,?) OR instr(lower(data),?)) ORDER BY rowid DESC LIMIT 8""",
                              (query.casefold(), query.lower()))
            return "\n".join(f"[{run}] {data}" for run, data in rows)

    def idle_bound_assets(
        self,
        *,
        recent_spent_items: set[str] | frozenset[str] = frozenset(),
        limit: int = 8,
    ) -> list[dict]:
        """Return latest bound non-currency/non-equipment stacks with positive balance and zero recent spend."""
        spent = {str(item).casefold().strip() for item in recent_spent_items if str(item).strip()}
        results: list[dict] = []
        with self.db() as db:
            rows = db.execute("""SELECT item,event,data FROM assets WHERE rowid IN
                (SELECT max(rowid) FROM assets GROUP BY item,binding)
                AND binding='bound' ORDER BY rowid DESC""")
            for key, event, raw in rows:
                if key in spent:
                    continue
                try:
                    data = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                if data.get("kind") not in ("material", "item"):
                    continue
                amount = data.get("amount")
                if type(amount) is not int or amount <= 0:
                    continue
                results.append({
                    "item": str(data.get("item") or key),
                    "kind": data["kind"],
                    "amount": amount,
                    "event": event,
                    "facts": bounded(str(data.get("facts") or ""), 160),
                })
                if len(results) >= limit:
                    break
        return results

    def unequipped_equipment(self, *, limit: int = 8) -> list[dict]:
        """Return latest recorded unequipped equipment stacks for value-add upgrade evaluation."""
        results: list[dict] = []
        with self.db() as db:
            rows = db.execute("""SELECT item,binding,event,data FROM assets WHERE rowid IN
                (SELECT max(rowid) FROM assets GROUP BY item,binding)
                ORDER BY rowid DESC""")
            for key, binding, event, raw in rows:
                try:
                    data = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                if data.get("kind") != "equipment" or data.get("equipped") is not False:
                    continue
                amount = data.get("amount")
                if type(amount) is not int or amount <= 0:
                    continue
                entry: dict = {
                    "item": str(data.get("item") or key),
                    "binding": binding,
                    "amount": amount,
                    "event": event,
                    "facts": bounded(str(data.get("facts") or ""), 160),
                }
                if type(data.get("level")) is int:
                    entry["level"] = data["level"]
                if isinstance(data.get("grade"), str) and data["grade"].strip():
                    entry["grade"] = data["grade"].strip()
                results.append(entry)
                if len(results) >= limit:
                    break
        return results

    def search(self, query: str, budget: int = 4096) -> str:
        terms = list(dict.fromkeys(re.findall(r"[\w+.-]+", query.lower())))[:12]
        if not terms:
            return "Use a topic or item name."
        with self.db() as db:
            score = " + ".join("((instr(lower(topic || ' ' || text),?)>0))" for _ in terms)
            rows = db.execute(f"""SELECT run,topic,text,({score}) AS rank FROM notes
                                   WHERE rank>0 ORDER BY rank DESC,saved DESC,rowid DESC LIMIT 6""", terms)
            result = [f"[{run} · {topic}] {bounded(line, 1050)}" for run, topic, line, _ in rows]
        if assets := self.assets(query):
            result.insert(0, assets)
        if facts := self.facts(query, budget):
            result.insert(0, facts)
        if self.handbook and (chapter := self.handbook.lookup(query, limit=12)):
            result.insert(0, chapter)
        return bounded("Historical observations only. Verify on screen.\n" +
                       "\n".join(result), budget) if result else "No matching evidence. Status unknown."

    def related(self, context: str, *, label: bool = False) -> str:
        """Match actual feature labels in context or an explicit UI label in archive text."""
        query = context.strip().casefold()[:3000]
        if not query:
            return ""
        matches = [self.facts(query, 720)]
        if self.handbook and (links := self.handbook.lookup(query, triggers_only=True, limit=2)):
            matches.append(bounded(links, 380))
        with self.db() as db:
            rows = db.execute("""SELECT run,topic,text FROM notes
                WHERE (length(topic)>=2 AND instr(?,lower(topic)))
                   OR (? AND (instr(lower(topic),?) OR instr(lower(text),?)))
                ORDER BY lower(topic)=? DESC, saved DESC,rowid DESC LIMIT 2""",
                (query, label, query, query, query))
            matches.extend(f"[{run} · {topic}] {bounded(line, 380)}" for run, topic, line in rows)
            if label:
                stacks = db.execute("""SELECT run,data FROM assets WHERE item=? AND run<>?
                    ORDER BY rowid DESC LIMIT 1""", (query, self.run))
                matches.extend(f"[{run}] {bounded(data, 360)}" for run, data in stacks)
        return bounded("\n".join(filter(None, matches)), 1100)

    def brief(self) -> str:
        with self.db() as db:
            topics = [row[0] for row in db.execute(
                "SELECT topic FROM notes GROUP BY topic ORDER BY max(saved) DESC LIMIT 32")]
        return bounded('Historical topics via read_guide(query="..."). Verify before reuse.\n' +
                       " | ".join(topics), 1550) if topics else ""

    def hot(self, guide: str) -> str:
        history = self.restore("").strip()
        notes = guide.replace(history, "") if history else guide
        evidence = "\n".join(filter(None, (bounded(history, 2800), self.facts())))
        return "\n".join(filter(None, (
            "Prior evidence outranks unchecked notes. Recheck mutable values and conflicts.",
            evidence, "Working hypotheses:", bounded(notes, max(3500, 5500 - len(evidence.encode()))),
            self.brief(), bounded(self.assets(), 1600), bounded(self.agenda.summary(compact=True), 2900))))
