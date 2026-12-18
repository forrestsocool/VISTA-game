"""Per-game, evidence-backed topic views. The database owns all facts."""

from __future__ import annotations

import json
import os

from .session import atomic_write_text

DOMAINS = (
    "resources",
    "items",
    "equipment",
    "crafting",
    "progression",
    "roadmap",
    "farming",
    "market",
    "survival",
)
FACT_FIELDS = {
    "domain": {"type": "string", "enum": list(DOMAINS)},
    "triggers": {
        "type": "array",
        "maxItems": 5,
        "uniqueItems": True,
        "items": {"type": "string", "minLength": 2, "maxLength": 100},
        "description": "Recall on item names or topic/field changes, e.g. level.",
    },
}


SPEND_FIELDS = {
    "mixed": {
        "type": "object",
        "additionalProperties": False,
        "required": ["item", "recipe", "units"],
        "properties": {
            "item": {"type": "string", "minLength": 1, "maxLength": 80},
            "recipe": {"type": "string", "minLength": 2, "maxLength": 100},
            "units": {"type": "integer", "minimum": 1, "maximum": 99999},
        },
    },
    "upgrade": {
        "type": "object",
        "additionalProperties": False,
        "required": ["item", "binding", "result", "preview"],
        "properties": {
            "item": {"type": "string", "minLength": 1, "maxLength": 80},
            "binding": {"type": "string", "enum": ["tradable", "bound", "ordinary"]},
            "result": {
                "type": "string",
                "enum": ["unchanged", "bind", "destroy", "unknown"],
                "description": "Fate and binding of the preserved equipment.",
            },
            "preview": {"type": "string", "minLength": 8, "maxLength": 160},
        },
    },
}


def enabled():
    return os.getenv("VISTA_HANDBOOK") == "1"


class Handbook:
    def __init__(self, memory):
        self.memory = memory
        self.folder = memory.path.parent / "handbook"
        with memory.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS chapters(
                  id INTEGER PRIMARY KEY, domain TEXT, topic TEXT, field TEXT,
                  run TEXT, event INTEGER, body TEXT);
                CREATE INDEX IF NOT EXISTS by_chapter ON chapters(domain,id);
                CREATE TABLE IF NOT EXISTS chapter_links(
                  label TEXT, chapter INTEGER, PRIMARY KEY(label,chapter));
                CREATE TABLE IF NOT EXISTS stack_probes(
                    run TEXT,event INTEGER,item TEXT,recipe TEXT,cost INTEGER,
                    before_bound INTEGER,protected INTEGER,
                    PRIMARY KEY(run,event,item,recipe));
            """)

    def index(self, db, fact_id, row):
        if row.get("domain") not in DOMAINS:
            return
        triggers = [" ".join(t.split()).casefold() for t in row.get("triggers", [])]
        db.execute(
            "INSERT INTO chapters VALUES(?,?,?,?,?,?,?)",
            (
                fact_id,
                row["domain"],
                row["topic"].strip().casefold(),
                row["field"].strip().casefold(),
                self.memory.run,
                row["event"],
                " ".join(f"{row['state']} {row['value']} ({row['evidence']})".split()),
            ),
        )
        db.executemany(
            "INSERT OR IGNORE INTO chapter_links VALUES(?,?)",
            [(t, fact_id) for t in triggers if len(t) >= 2],
        )

    def lookup(self, query, *, limit=4, triggers_only=False):
        q = " ".join(query.split()).casefold()
        if not q:
            return ""
        with self.memory.db() as db:
            # Action-time matches use exact labels and an index. Reserve wider
            # searches for explicit read_guide queries.
            select = "SELECT domain,topic,field,run,event,body FROM chapters "
            if triggers_only:
                rows = db.execute(
                    select
                    + """WHERE id IN (
                    SELECT chapter FROM chapter_links WHERE label=?
                    ORDER BY chapter DESC LIMIT ?) ORDER BY id DESC""",
                    (q, limit),
                )
            elif q in DOMAINS:
                rows = db.execute(
                    select + "WHERE domain=? ORDER BY id DESC LIMIT ?", (q, limit)
                )
            else:
                rows = db.execute(
                    select
                    + """WHERE topic=? OR (length(topic)>1 AND instr(?,topic))
                    OR id IN (SELECT chapter FROM chapter_links WHERE label=?)
                    ORDER BY id DESC LIMIT ?""",
                    (q, q, q, limit),
                )
            return "\n".join(
                f"[{d} · {run} event {n}] {t}/{f} {body}"
                for d, t, f, run, n, body in rows
            )

    def export(self, domain):
        if domain not in DOMAINS:
            return
        self.folder.mkdir(exist_ok=True, mode=0o700)
        with self.memory.db() as db:
            rows = db.execute(
                """SELECT topic,field,run,event,body FROM chapters
                WHERE domain=? ORDER BY id DESC LIMIT 80""",
                (domain,),
            )
            text = "\n".join(
                f"- [{run} event {n}] {t}/{f} {body}" for t, f, run, n, body in rows
            )
        atomic_write_text(
            self.folder / (domain + ".md"),
            f"# {domain}\n\nHistorical observations. Recheck in game.\n\n{text}\n",
            mode=0o600,
        )

    def opportunities(self):
        """Suggest inspection only. Never turn a past asset into a spend permission."""
        with self.memory.db() as db:
            rows = db.execute("""
                SELECT run,event,data FROM assets WHERE rowid IN
                (SELECT max(rowid) FROM assets GROUP BY item,binding)
                AND json_extract(data,'$.amount')>0 AND (
                  (json_extract(data,'$.kind')='equipment' AND json_extract(data,'$.equipped')=0)
                  OR (binding='bound' AND json_extract(data,'$.kind') IN ('material','item')))
                ORDER BY json_extract(data,'$.kind')='equipment' DESC, rowid DESC LIMIT 6""")
            return "\n".join(
                f"[{run} event {event}] {r['item']} x{r['amount']} {r['binding']}"
                for run, event, data in rows
                for r in (json.loads(data),)
            )

    def check_upgrade(self, plan):
        upgrade = plan.get("upgrade")
        if not upgrade:
            return ""
        item = upgrade["item"].strip().casefold()
        if (
            upgrade.get("result") != "unchanged"
            or len(upgrade.get("preview", "").strip()) < 8
            or any(row["item"].strip().casefold() == item for row in plan["costs"])
        ):
            return "Confirm zero destruction and unchanged binding. Never consume the target."
        with self.memory.db() as db:
            found = db.execute(
                """SELECT data FROM assets WHERE run=? AND event=?
                               AND item=? AND binding=?""",
                (self.memory.run, plan["event"], item, upgrade["binding"]),
            ).fetchone()
        if (
            not found
            or json.loads(found[0])["kind"] != "equipment"
            or json.loads(found[0])["amount"] < 1
        ):
            return "Record the exact preserved equipment on this confirmation screen."
        return ""

    def check_stacks(self, plan):
        """Require current exact stacks. Never infer priority from a blank preview."""
        mixed = plan.get("mixed")
        item = mixed["item"].strip().casefold() if mixed else None
        event = plan["event"]
        seen = False
        with self.memory.db() as db:
            for cost in plan["costs"]:
                key = cost["item"].strip().casefold()
                if cost["binding"] != "bound":
                    continue
                protected = self._protected(db, key, event)
                if key != item:
                    if protected is None:
                        last = db.execute(
                            """SELECT data FROM assets WHERE item=?
                            AND binding='tradable' ORDER BY rowid DESC LIMIT 1""",
                            (key,),
                        ).fetchone()
                        if last and json.loads(last[0])["amount"]:
                            return "Previously tradable. Recheck both stacks on this event."
                    if protected:
                        return "Record both stacks and declare mixed recipe and unit count."
                    continue
                seen = True
                if protected is None:
                    return "Record the same item name separately as bound and tradable on this event."
                if not mixed["recipe"].strip():
                    return "Give the exact recipe and variant."
                if mixed["units"] == 1:
                    continue
                probe = db.execute(
                    """SELECT event,cost,before_bound,protected FROM stack_probes
                    WHERE run=? AND event<? AND item=? AND recipe=? ORDER BY event DESC LIMIT 1""",
                    (self.memory.run, event, key, mixed["recipe"]),
                ).fetchone()
                if probe:
                    before, unit, balance, prior = probe
                    if (
                        prior == protected
                        and event - before <= 12
                        and unit * mixed["units"] == cost["cost"]
                        and balance - unit == cost["balance"]
                    ):
                        continue
                return "Batch blocked. Verify one authorized unit first and recheck both balances."
        if mixed and not seen:
            return "No matching bound input for mixed recipe."
        return ""

    def _protected(self, db, key, event):
        row = db.execute(
            """SELECT data FROM assets WHERE run=? AND event=?
                            AND item=? AND binding='tradable'""",
            (self.memory.run, event, key),
        ).fetchone()
        return json.loads(row[0])["amount"] if row else None

    def note_dispatch(self, plan):
        mixed = plan.get("mixed")
        if not mixed or mixed["units"] != 1:
            return
        key = mixed["item"].strip().casefold()
        cost = next(c for c in plan["costs"] if c["item"].strip().casefold() == key)
        with self.memory.db() as db:
            protected = self._protected(db, key, plan["event"])
            db.execute(
                "INSERT OR IGNORE INTO stack_probes VALUES(?,?,?,?,?,?,?)",
                (
                    self.memory.run,
                    plan["event"],
                    key,
                    mixed["recipe"],
                    cost["cost"],
                    cost["balance"],
                    protected,
                ),
            )
