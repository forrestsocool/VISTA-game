"""Append-only observations per lot. This ledger never issues a market action."""

import sqlite3
import time

STAGES = ("acquired", "tradable", "priced", "listed", "sold", "settled", "income_verified")

TRADE_TOOL = {
    "name": "record_trade",
    "description": (
        "Record ONE observed trade stage per lot. Reuse the same unique lot key, item variant and quantity. "
        "priced means actual comparable sale, never an asking price. From priced onward give currency "
        "and total amount for this quantity (net at settlement). existing=true only to import an "
        "already visible listing. For income_verified cite settlement and before_event, with matching "
        "record_asset wallet balances immediately before and after. No action is authorized."
    ),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "required": ["lot", "item", "quantity", "stage", "event", "evidence"],
        "properties": {
            "lot": {"type": "string", "minLength": 1, "maxLength": 80},
            "item": {"type": "string", "minLength": 1, "maxLength": 100},
            "quantity": {"type": "integer", "minimum": 1, "maximum": 10**12},
            "stage": {"type": "string", "enum": [*STAGES, "cancelled", "expired"]},
            "event": {"type": "integer", "minimum": 0},
            "evidence": {"type": "string", "minLength": 6, "maxLength": 220},
            "existing": {"type": "boolean"},
            "currency": {"type": "string", "minLength": 1, "maxLength": 80},
            "amount": {"type": "integer", "minimum": 1, "maximum": 10**15},
            "before_event": {"type": "integer", "minimum": 0},
        },
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": False,
                    "idempotentHint": True, "openWorldHint": False},
}

SCHEMA = """
    CREATE TABLE IF NOT EXISTS trades (
        lot TEXT, item TEXT, quantity INTEGER, stage TEXT, currency TEXT, amount INTEGER,
        run TEXT, event INTEGER, evidence TEXT, saved REAL, before_event INTEGER,
        UNIQUE(lot,stage,run,event));
    CREATE INDEX IF NOT EXISTS by_lot ON trades(lot);
"""


def verify_income(db, previous, run, before, event, currency, amount):
    if (previous["run"] != run or type(before) is not int
            or not before < previous["event"] <= event or previous["amount"] != amount):
        raise ValueError("Need this run's net settlement between the two wallet observations.")
    used = db.execute("""SELECT 1 FROM trades WHERE stage='income_verified' AND run=?
                      AND currency=? AND before_event<? AND event>?""",
                      (run, currency, event, before)).fetchone()
    if used:
        raise ValueError("This wallet interval already supports another payout.")
    rows = db.execute("""SELECT binding,event,json_extract(data,'$.amount') FROM assets
                      WHERE run=? AND item=? AND event IN (?,?)
                      AND json_extract(data,'$.kind')='currency'""", (run, currency, before, event))
    balances = {(b, e): v for b, e, v in rows if b != "unknown"}
    if not any(e == before and balances.get((b, event)) == value + amount
               for (b, e), value in balances.items()):
        raise ValueError("Need matching same-stack record_asset balance delta equal to the net payout.")


def record_trade(memory, args):
    lot, item, evidence = (args[k].strip() for k in ("lot", "item", "evidence"))
    quantity, stage, event = (args[k] for k in ("quantity", "stage", "event"))
    currency = args.get("currency", "").casefold().strip()
    amount = args.get("amount")
    if not lot or not item or len(evidence) < 6:
        raise ValueError("Identify the lot, variant and visible proof.")
    if stage in STAGES[2:] and (not currency or not amount):
        raise ValueError("Supply currency and the observed total for this exact quantity.")
    with memory.db() as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute("SELECT * FROM trades WHERE lot=? ORDER BY rowid DESC LIMIT 1",
                           (lot,)).fetchone()
        if prior:
            if item != prior["item"] or quantity != prior["quantity"]:
                raise ValueError("Different stack or quantity. Use a distinct lot.")
            last = prior["stage"]
            if last == stage and prior["run"] == memory.run and prior["event"] == event:
                if (currency, amount) != (prior["currency"], prior["amount"]):
                    raise ValueError("Conflicting values for the same observation.")
                return "Already recorded."
            if (stage in ("listed", "sold", "settled") and prior["run"] == memory.run
                    and event <= prior["event"]):
                raise ValueError("A new listing, sale or payout needs a later screenshot.")
            if stage == "settled" and last == "sold" and amount > prior["amount"]:
                raise ValueError("Net payout cannot exceed this lot's sale amount.")
            if last in STAGES[2:] and stage in STAGES[2:] and currency != prior["currency"]:
                raise ValueError("Currency changed. Check the lot identity.")
            allowed = set()
            if last in STAGES[:-1]:
                allowed.add(STAGES[STAGES.index(last) + 1])
            if last == "listed":
                allowed.update(("expired", "cancelled", "listed"))
            if last == "priced":
                allowed.add("priced")
        else:
            allowed = {"acquired"}
            if args.get("existing"):
                allowed.add("listed")
        if stage not in allowed:
            raise ValueError(f"Invalid transition. Next possible stages: {sorted(allowed)}.")
        before = None
        if stage == "income_verified":
            before = args.get("before_event")
            verify_income(db, prior, memory.run, before, event, currency, amount)
        db.execute("INSERT INTO trades VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   (lot, item, quantity, stage, currency, amount, memory.run,
                    event, evidence, time.time(), before))
    return f"Recorded {lot}: {stage}."


def trade_summary(db):
    rows = db.execute("""SELECT lot,item,quantity,stage,currency,amount,run,event FROM trades
        WHERE rowid IN (SELECT max(rowid) FROM trades GROUP BY lot)
        ORDER BY stage IN ('cancelled','expired','income_verified'),rowid DESC LIMIT 10""")
    return "\n".join(f"[lot {lot}] {item} x{qty} last seen {stage} {amount or ''} {coin} ({run} event {event})"
                     for lot, item, qty, stage, coin, amount, run, event in rows)
