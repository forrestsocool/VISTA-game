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

SPEND_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["event", "rule", "basis", "risk", "costs"],
    "properties": {
        "event": {"type": "integer", "minimum": 0},
        "rule": {"type": "string", "maxLength": 180,
                 "description": "Exact applicable PLAYBOOK excerpt, empty only when there is no playbook."},
        "basis": {"type": "string", "minLength": 8, "maxLength": 240,
                  "description": "Screen evidence for prerequisite, intended benefit and reserve calculation."},
        "risk": {"type": "string", "enum": ["safe", "destruction", "unknown"]},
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
            """)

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

    def observe(self, row: dict):
        if not row["item"].strip() or not row["facts"].strip():
            raise ValueError("An item label and visible facts are required.")
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO assets VALUES(?,?,?,?,?)",
                       (row["item"].casefold().strip(), row["binding"], self.run,
                        row["event"], json.dumps(row, ensure_ascii=False)))

    def check_spend(self, plan: dict, event: int, book: str) -> str:
        if plan["event"] != event:
            return "Stale event. Verify the current confirmation screen."
        if plan["risk"] != "safe" or len(plan["basis"].strip()) < 8:
            return "Unsafe or unverified outcome. Inspect prerequisites and risk."
        if not cited(plan["rule"], book):
            return "Call read_playbook and copy a short exact applicable quote. Do not retry as ui."
        if error := budget_error(plan["costs"]):
            return error
        for row in plan["costs"]:
            key = row["item"].casefold().strip()
            with self.db() as db:
                found = db.execute("SELECT binding,data FROM assets WHERE item=? AND run=? AND event=?",
                                   (key, self.run, event)).fetchall()
            if found and not any(b == row["binding"] and json.loads(data)["amount"] == row["balance"]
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
        return bounded("Historical observations only. Verify on screen.\n" +
                       "\n".join(result), budget) if result else "No matching evidence. Status unknown."

    def brief(self) -> str:
        with self.db() as db:
            topics = [row[0] for row in db.execute(
                "SELECT topic FROM notes GROUP BY topic ORDER BY max(saved) DESC LIMIT 32")]
        return bounded('Historical topics via read_guide(query="..."). Verify before reuse.\n' +
                       " | ".join(topics), 1550) if topics else ""

    def hot(self, guide: str) -> str:
        return "\n".join(filter(None, (bounded(guide, 5500), self.brief(),
                                       bounded(self.assets(), 1600))))
