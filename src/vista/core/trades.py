"""Append-only observations per lot. This ledger never issues a market action."""

import json
import re
import sqlite3
import time

STAGES = ("acquired", "tradable", "priced", "listed", "sold", "settled", "income_verified")

TRADE_TOOL = {
    "name": "record_trade",
    "description": (
        "Record ONE observed trade stage per lot. Reuse the same unique lot key, item variant and quantity. "
        "For priced open the exact item's public market detail, record source=market_last_sale, "
        "unit_price and currency with the visible field label in evidence. Use the lot's own quantity. "
        "From listed onward give total amount for this stack (net at settlement). existing=true only to import an "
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
            "source": {"type": "string", "enum": ["market_last_sale", "personal_history",
                        "asking", "market_average"]},
            "unit_price": {"type": "string", "maxLength": 32,
                           "description": "Exact last public sale price per single unit, decimal string."},
            "market": {"type": "string", "minLength": 1, "maxLength": 64},
            "before_event": {"type": "integer", "minimum": 0},
        },
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": False,
                    "idempotentHint": True, "openWorldHint": False},
}

REPRICE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "description": "Before cancelling to reprice, check minimum TOTAL and intended TOTAL for this stack.",
    "required": ["lot", "event", "quantity", "currency", "target_total", "minimum_total", "basis"],
    "properties": {
        **{k: TRADE_TOOL["inputSchema"]["properties"][k] for k in ("lot", "event", "quantity", "currency")},
        "target_total": {"type": "integer", "minimum": 1, "maximum": 10**15},
        "minimum_total": {"type": "integer", "minimum": 1, "maximum": 10**15},
        "basis": {"type": "string", "minLength": 8, "maxLength": 240,
                  "description": "Proof of minimum, fees, eligibility and PLAYBOOK calculation."},
    },
}

LISTINGS_TOOL = {
    "name": "sync_listings",
    "description": (
        "On every seller screen and after a change, sync all visible rows in ONE call. "
        "Use exact variant including grade/enhancement and total asking amount per stack. "
        "Reuse lot ID only for the same order, new key for a different quantity. "
        "total is observed order count, not capacity. Set complete only if all orders visible."
    ),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "required": ["event", "complete", "rows"],
        "properties": {
            "event": {"type": "integer", "minimum": 0},
            "market": {"type": "string", "minLength": 1, "maxLength": 64},
            "complete": {"type": "boolean"},
            "total": {"type": "integer", "minimum": 0},
            "rows": {"type": "array", "maxItems": 100, "items": {
                "type": "object", "additionalProperties": False,
                "required": ["lot", "item", "quantity", "currency", "amount", "status"],
                "properties": {
                    **{k: TRADE_TOOL["inputSchema"]["properties"][k]
                       for k in ("lot", "item", "quantity", "currency", "amount")},
                    "status": {"type": "string", "enum": ["listed", "pending", "sold", "expired", "cancelled"]},
                    "distinct_order": {"type": "boolean",
                         "description": "True only with proof this is a different order despite identical terms."},
                },
            }},
        },
    },
    "annotations": TRADE_TOOL["annotations"],
}

SCHEMA = """
    CREATE TABLE IF NOT EXISTS trades (
        lot TEXT, item TEXT, quantity INTEGER, stage TEXT, currency TEXT, amount INTEGER,
        run TEXT, event INTEGER, evidence TEXT, saved REAL, before_event INTEGER,
        UNIQUE(lot,stage,run,event));
    CREATE INDEX IF NOT EXISTS by_lot ON trades(lot);
    CREATE TABLE IF NOT EXISTS market_checks (
        task TEXT PRIMARY KEY, market TEXT NOT NULL, proof TEXT NOT NULL, retry TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS lot_markets (lot TEXT PRIMARY KEY, market TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS listing_views (
        market TEXT, run TEXT, event INTEGER, saved REAL, complete INTEGER, data TEXT,
        PRIMARY KEY(market,run,event));
    CREATE TABLE IF NOT EXISTS market_sales (
        lot TEXT, run TEXT, event INTEGER, saved REAL, source TEXT, unit_price TEXT,
        currency TEXT, evidence TEXT, PRIMARY KEY(lot,run,event));
"""


def sync_listings(memory, args):
    market = args.get("market", "default").strip()
    event, rows, complete = args["event"], args["rows"], args["complete"]
    total = args.get("total")
    if not market or (complete and total != len(rows)) or (total is not None and total < len(rows)):
        raise ValueError("Give the visible market and exact order count for a complete snapshot.")
    payload = json.dumps(args, sort_keys=True, ensure_ascii=False)
    with memory.db() as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT * FROM listing_views WHERE market=? ORDER BY rowid DESC LIMIT 1",
                              (market,)).fetchone()
        if previous and previous["run"] == memory.run and previous["event"] >= event:
            if previous["data"] == payload:
                return "Already synchronized."
            raise ValueError("Conflicting or stale snapshot. Refresh the seller screen.")
        now = time.time()
        latest = {r["lot"]: r for r in db.execute("""SELECT t.*,coalesce(m.market,'default') market
            FROM trades t LEFT JOIN lot_markets m ON m.lot=t.lot
            WHERE t.rowid IN (SELECT max(rowid) FROM trades GROUP BY lot)""")}
        incoming = {row["lot"].strip() for row in rows}
        seen = set()
        for row in rows:
            lot, item, currency = (row[k].strip() for k in ("lot", "item", "currency"))
            currency = currency.casefold()
            quantity, status, amount = row["quantity"], row["status"], row["amount"]
            if not lot or not item or not currency or lot in seen:
                raise ValueError("Provide distinct lot keys and exact item and currency labels.")
            seen.add(lot)
            prior = latest.get(lot)
            if complete and not prior and not row.get("distinct_order") and status in ("listed", "pending"):
                matches = [key for key, old in latest.items()
                           if key not in incoming and old["stage"] in ("listed", "pending")
                           and (old["market"], old["item"], old["quantity"], old["currency"], old["amount"])
                           == (market, item, quantity, currency, amount)]
                if matches:
                    raise ValueError(f"Same terms as missing active lot(s) {matches}. Reuse the matching key "
                                     "or set distinct_order only with independent proof of a new order.")
            if prior:
                if (prior["market"], prior["item"], prior["quantity"], prior["currency"]) != (
                        market, item, quantity, currency):
                    raise ValueError(f"{lot} identifies a different order. Use a new lot key.")
                if prior["stage"] not in ("listed", "pending", "unseen", "priced"):
                    if prior["stage"] == status and prior["amount"] == amount:
                        continue
                    raise ValueError(f"Cannot overwrite {lot} at {prior['stage']}. Verify the order ID.")
                if prior["run"] == memory.run and prior["event"] >= event:
                    if (prior["event"], prior["stage"], prior["amount"]) == (event, status, amount):
                        continue
                    raise ValueError(f"Refresh the listing for {lot}.")
            db.execute("INSERT OR IGNORE INTO lot_markets VALUES(?,?)", (lot, market))
            db.execute("INSERT INTO trades VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
                       (lot, item, quantity, status, currency, amount, memory.run, event,
                        "Visible seller row", now))
        missing = []
        if complete:
            for lot, prior in latest.items():
                if (prior["market"] != market or lot in seen
                        or prior["stage"] not in ("listed", "pending")):
                    continue
                if prior["run"] == memory.run and prior["event"] >= event:
                    raise ValueError("Refresh the seller panel before reconciling absent rows.")
                missing.append(lot)
                db.execute("INSERT INTO trades VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
                           (lot, prior["item"], prior["quantity"], "unseen", prior["currency"],
                            prior["amount"], memory.run, event, "Absent from complete seller list", now))
        db.execute("INSERT INTO listing_views VALUES(?,?,?,?,?,?)",
                   (market, memory.run, event, now, complete, payload))
    return (f"Synced {len(rows)} seller rows. Unseen, outcome unknown: {missing}. "
            "For repricing inspect each listed variant's market last sale and record_trade stage=priced.")


def check_market_receipt(db, task, run, event, now):
    requirement = db.execute("""SELECT market,proof,checked FROM market_checks
                                JOIN schedule USING(task) WHERE task=?""", (task,)).fetchone()
    if not requirement:
        return
    market, proof, last_check = requirement
    cutoff = max(now - 1800, last_check or 0)
    view = db.execute("""SELECT * FROM listing_views WHERE market=?
                         ORDER BY rowid DESC LIMIT 1""", (market,)).fetchone()
    if (not view or view["run"] != run or not view["complete"] or view["event"] > event
            or view["saved"] < cutoff):
        raise ValueError(f"Use sync_listings for the complete current seller panel ({market}) first.")
    if db.execute("""SELECT 1 FROM trades t LEFT JOIN lot_markets m USING(lot)
                     WHERE coalesce(m.market,'default')=? AND t.saved>?
                     AND t.stage IN ('listed','pending','sold','cancelled','expired') LIMIT 1""",
                  (market, view["saved"])).fetchone():
        raise ValueError("Orders changed since that view. Refresh with sync_listings.")
    references = [f"seller event {view['event']}"]
    if proof == "listings":
        return references
    rows = json.loads(view["data"])["rows"]
    active = [r for r in rows if r["status"] == "listed"]
    if not active and any(r["status"] == "pending" for r in rows):
        raise ValueError("Registration pending. Keep the review open until listings are confirmed.")
    missing = []
    for row in active:
        # A fresh seller snapshot after repricing preserves comparisons for unchanged lots.
        # Never carry a quote through a disappearance or a new registration.
        sale = db.execute("""SELECT unit_price,event,currency FROM market_sales s WHERE lot=? AND run=?
            AND currency=? AND source='market_last_sale' AND event<=? AND saved>=?
            AND EXISTS (SELECT 1 FROM trades t WHERE t.lot=s.lot AND t.run=s.run
                        AND t.stage='listed' AND t.event<s.event)
            AND NOT EXISTS (SELECT 1 FROM trades t WHERE t.lot=s.lot AND t.run=s.run
                            AND t.stage<>'listed' AND t.event>=s.event)
            ORDER BY rowid DESC LIMIT 1""",
            (row["lot"].strip(), run, row["currency"].strip().casefold(), event, cutoff)).fetchone()
        if not sale:
            missing.append(row["lot"])
        else:
            references.append(f"{row['lot']} {sale[0]} {sale[2]}/unit event {sale[1]}")
    if missing:
        raise ValueError(f"Still due for {missing}. Open each exact variant's public market detail. "
                         "Use record_trade stage=priced, source=market_last_sale, unit_price. "
                         "Personal history, asks and averages do not prove the last sale.")
    return references


def reprice_error(memory, plan, event):
    """Validate an explicitly declared cancellation or edit before dispatch."""
    if not plan or plan["event"] != event or len(plan["basis"].strip()) < 8:
        return "Keep the listing. Supply current reprice evidence including the minimum and fees."
    if plan["target_total"] < plan["minimum_total"]:
        return "Target total below registration minimum. Keep the listing."
    with memory.db() as db:
        db.row_factory = sqlite3.Row
        lot = plan["lot"].strip()
        prior = db.execute("SELECT * FROM trades WHERE lot=? ORDER BY rowid DESC LIMIT 1", (lot,)).fetchone()
        cutoff = time.time() - 1800
        if (not prior or prior["run"] != memory.run or prior["stage"] != "listed"
                or prior["saved"] < cutoff or prior["quantity"] != plan["quantity"]
                or prior["currency"] != plan["currency"].strip().casefold()):
            return "Keep the listing. Use sync_listings to verify this active order and stack."
        if prior["amount"] == plan["target_total"]:
            return "Already listed at this total. Do not cancel."
        sale = db.execute("""SELECT 1 FROM market_sales s WHERE s.lot=? AND s.run=? AND s.saved>=?
            AND s.event<=? AND s.source='market_last_sale' AND s.currency=?
            AND NOT EXISTS (SELECT 1 FROM trades t WHERE t.lot=s.lot AND t.run=s.run
                            AND t.stage<>'listed' AND t.event>=s.event)""",
            (lot, memory.run, cutoff, event, prior["currency"])).fetchone()
        if not sale:
            return "Keep the listing. Verify a fresh market last sale for this lot."
    return ""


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
    if stage in STAGES[3:] and (not currency or not amount):
        raise ValueError("Supply currency and the observed total for this exact quantity.")
    if stage == "priced":
        price = args.get("unit_price", "")
        if (args.get("source") != "market_last_sale" or not currency
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", price) or not price.strip("0.")):
            raise ValueError("Need a positive market_last_sale unit_price from the exact public market item.")
        amount = None  # sale units can be fractional and are not the listing total
    with memory.db() as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        market = args.get("market", "default").strip()
        prior = db.execute("SELECT * FROM trades WHERE lot=? ORDER BY rowid DESC LIMIT 1",
                           (lot,)).fetchone()
        scope = db.execute("SELECT market FROM lot_markets WHERE lot=?", (lot,)).fetchone()
        if not market or (prior and market != (scope[0] if scope else "default")):
            raise ValueError("Market scope does not match this order.")
        if prior:
            if item != prior["item"] or quantity != prior["quantity"]:
                raise ValueError("Different stack or quantity. Use a distinct lot.")
            last = prior["stage"]
            if stage == "priced":
                if last not in ("tradable", "priced", "listed"):
                    raise ValueError("Only confirmed tradable or listed items can be compared.")
                if last in ("priced", "listed") and currency != prior["currency"]:
                    raise ValueError("Compare prices in the same currency.")
                if last == "listed" and prior["run"] == memory.run and event <= prior["event"]:
                    raise ValueError("Open the market detail on a separate screen after the seller list.")
                inserted = db.execute("INSERT OR IGNORE INTO market_sales VALUES(?,?,?,?,?,?,?,?)",
                    (lot, memory.run, event, time.time(), args["source"], price, currency, evidence))
                if not inserted.rowcount:
                    previous = db.execute("SELECT unit_price FROM market_sales WHERE lot=? AND run=? AND event=?",
                                          (lot, memory.run, event)).fetchone()
                    if previous[0] != price:
                        raise ValueError("Conflicting price for the same observation.")
                    return "Already recorded."
                if last == "listed":
                    return (f"Market last sale for {lot}: {price} {currency}/unit. Listing unchanged. "
                            "Before cancelling, verify minimum total, fees and relisting eligibility. "
                            "If uncertain or below minimum, retain the current order.")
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
            if last in ("listed", "pending", "unseen"):
                allowed.update(("expired", "cancelled", "listed"))
                allowed.add("sold")
            if last == "priced":
                allowed.add("priced")
        else:
            allowed = {"acquired"}
            if args.get("existing"):
                allowed.add("listed")
        if stage not in allowed:
            raise ValueError(f"Invalid transition. Next possible stages: {sorted(allowed)}.")
        if stage in ("cancelled", "expired"):
            # A failed replacement price is never the price of the withdrawn order.
            currency, amount = prior["currency"], prior["amount"]
        before = None
        if stage == "income_verified":
            before = args.get("before_event")
            verify_income(db, prior, memory.run, before, event, currency, amount)
        db.execute("INSERT OR IGNORE INTO lot_markets VALUES(?,?)", (lot, market))
        db.execute("INSERT INTO trades VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   (lot, item, quantity, stage, currency, amount, memory.run,
                    event, evidence, time.time(), before))
    return f"Recorded {lot}: {stage}."


def trade_summary(db):
    rows = db.execute("""SELECT lot,item,quantity,stage,currency,amount,run,event,
        (SELECT unit_price || ' ' || currency || '/unit (' || run || ' event ' || event || ')'
         FROM market_sales WHERE lot=trades.lot ORDER BY rowid DESC LIMIT 1) FROM trades
        WHERE rowid IN (SELECT max(rowid) FROM trades GROUP BY lot)
        ORDER BY stage IN ('cancelled','expired','income_verified'),rowid DESC LIMIT 10""")
    return "\n".join(f"[lot {lot}] {item} x{qty} last seen {stage} {amount or ''} {coin} ({run} event {event})"
                     + (f" · historical market last sale {price}" if price else "")
                     for lot, item, qty, stage, coin, amount, run, event, price in rows)
