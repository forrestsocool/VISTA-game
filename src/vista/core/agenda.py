"""Persistent, per-game prompts. Only a player receipt advances a deadline."""

import json
import re
import sqlite3
import time

from .trades import SCHEMA, check_market_receipt, trade_summary

_TASKS = "SELECT s.*,m.market,m.proof,m.retry FROM schedule s LEFT JOIN market_checks m USING(task)"

TASK_TOOL = {
    "name": "schedule_task",
    "description": (
        "Plan a recurring eligibility check once per stable task key (scope by character). "
        "1 is highest priority. Use interval_min 1440 daily, 10080 weekly. "
        "Report checked with current screenshot evidence and optional observed gain. "
        "For unavailable market evidence report retry (incomplete, revisit in 30 min). "
        "If a reset countdown is visible give next_in_min. For blocked (or earlier checks on "
        "eligibility changes) watch one or more exact record_fact topic/field or "
        "asset:item keys. Supply 'was' for change or 'at_least' for a numeric threshold."
    ),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["action"],
        "properties": {
            "action": {"type": "string", "enum": ["plan", "checked", "blocked", "list", "retry"]},
            "watch": {"type": "array", "minItems": 1, "maxItems": 5, "items": {
                "type": "object", "additionalProperties": False, "required": ["key"],
                "properties": {
                    "key": {"type": "string", "minLength": 3, "maxLength": 150},
                    "was": {"type": "string", "minLength": 1, "maxLength": 140},
                    "at_least": {"type": "integer", "minimum": 0},
                }}},
            "task": {"type": "string", "minLength": 1, "maxLength": 64,
                     "description": "Copy the exact task key in brackets. Use action=list if unsure."},
            "objective": {"type": "string", "minLength": 3, "maxLength": 200},
            "proof": {"type": "string", "enum": ["listings", "reprice"],
                      "description": "Required for own listing reviews or market-price reviews respectively."},
            "market": {"type": "string", "minLength": 1, "maxLength": 64,
                       "description": "Stable character and market scope. Defaults to default."},
            "priority": {"type": "integer", "minimum": 1, "maximum": 9},
            "interval_min": {"type": "integer", "minimum": 15, "maximum": 525600},
            "next_in_min": {"type": "integer", "minimum": 1, "maximum": 525600},
            "event": {"type": "integer", "minimum": 0},
            "evidence": {"type": "string", "maxLength": 220},
            "gain": {"type": "string", "maxLength": 80},
        },
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": False,
                    "idempotentHint": False, "openWorldHint": False},
}


class Agenda:
    def __init__(self, memory):
        self.memory = memory
        with memory.db() as db:
            db.executescript(SCHEMA + """
                CREATE TABLE IF NOT EXISTS schedule (
                    task TEXT PRIMARY KEY, objective TEXT UNIQUE, priority INTEGER, minutes INTEGER,
                    due REAL, checked REAL, gain TEXT, evidence TEXT, run TEXT, event INTEGER,
                    reminded REAL DEFAULT 0, blocker TEXT DEFAULT '', watch TEXT DEFAULT '[]',
                    wake TEXT DEFAULT '');
                CREATE TABLE IF NOT EXISTS schedule_receipts (
                    task TEXT, run TEXT, event INTEGER, checked REAL, status TEXT,
                    gain TEXT, evidence TEXT, PRIMARY KEY(task,run,event));
            """)

    def update(self, request: dict) -> str:
        if request.get("action") == "list":
            return self.summary() or "No scheduled checks or trades."
        task = request.get("task")
        task = task.strip().casefold() if isinstance(task, str) else ""
        title = request.get("objective")
        title = " ".join(title.split()) if isinstance(title, str) else ""
        now = time.time()
        with self.memory.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.row_factory = sqlite3.Row
            row = db.execute(_TASKS + " WHERE s.task=?", (task,)).fetchone()
            # Only the full unique objective can recover a renamed key.
            if not row and title:
                row = db.execute(_TASKS + " WHERE objective=?", (title,)).fetchone()
                if row:
                    task = row["task"]
            if request.get("action") == "plan":
                proof = request.get("proof")
                if proof is not None:
                    market = request.get("market", "default")
                    if (proof not in ("listings", "reprice") or not isinstance(market, str)
                            or not 1 <= len(market.strip()) <= 64):
                        raise ValueError("Use proof=listings or reprice and a stable market.")
                    bound = db.execute("INSERT OR IGNORE INTO market_checks(task,market,proof) VALUES(?,?,?)",
                                       (task, market.strip(), proof))
                    if row and bound.rowcount and not row["blocker"]:
                        # Legacy prose receipts remain archived but do not prove this check.
                        db.execute("""UPDATE schedule SET due=?,checked=NULL,evidence=NULL,gain=NULL,
                                   run=NULL,event=NULL,reminded=0 WHERE task=?""", (now, task))
                        return f"Reopened {task} for {proof} evidence."
                if row:
                    return f"Already scheduled {task}. Existing timing retained."
                if not re.fullmatch(r"[\w.-]{1,64}", task):
                    raise ValueError("Use a stable task key without spaces.")
                priority, minutes = request.get("priority", 5), request.get("interval_min")
                if (not 3 <= len(title) <= 200
                        or type(priority) is not int or not 1 <= priority <= 9
                        or type(minutes) is not int or not 15 <= minutes <= 525600):
                    raise ValueError("Provide objective, priority 1-9 and interval_min 15-525600.")
                if db.execute("SELECT count(*) FROM schedule").fetchone()[0] >= 32:
                    raise ValueError("Schedule full. Reuse existing tasks.")
                db.execute("""INSERT INTO schedule
                    (task,objective,priority,minutes,due) VALUES(?,?,?,?,?)""",
                    (task, title, priority, minutes, now))
                return self.summary_row(db.execute(_TASKS + " WHERE s.task=?",
                                                   (task,)).fetchone(), now)
            if not row:
                keys = ", ".join(r[0] for r in db.execute("SELECT task FROM schedule LIMIT 12"))
                raise ValueError(f"Copy an existing task key ({keys}) or plan a new check first.")
            event, evidence = request.get("event"), request.get("evidence", "").strip()
            if type(event) is not int or len(evidence) < 6:
                raise ValueError("Give an event and observable completion evidence.")
            if request["action"] == "checked":
                refs = check_market_receipt(db, task, self.memory.run, event, now)
                if refs:
                    evidence = f"{evidence} · {', '.join(refs)}"
            watch = request.get("watch", [])
            if (request["action"] == "blocked" and not watch) or any(
                    not ("/" in w["key"] or w["key"].startswith("asset:"))
                    or ("was" in w) == ("at_least" in w) for w in watch):
                raise ValueError("Provide watch keys with either was or at_least.")
            if not db.execute("INSERT OR IGNORE INTO schedule_receipts VALUES(?,?,?,?,?,?,?)",
                              (task, self.memory.run, event, now, request["action"],
                               request.get("gain"), evidence)).rowcount:
                return "Already recorded this receipt."
            conditions = json.dumps(watch, ensure_ascii=False)
            if request["action"] == "retry" and row["proof"] and not row["blocker"]:
                db.execute("UPDATE market_checks SET retry=? WHERE task=?", (evidence, task))
                db.execute("UPDATE schedule SET due=?, reminded=0 WHERE task=?",
                           (now + min(30, row["minutes"]) * 60, task))
                return f"{task} incomplete. Retry scheduled."
            if row["proof"]:
                db.execute("UPDATE market_checks SET retry='' WHERE task=?", (task,))
            if request["action"] == "blocked":
                db.execute("""UPDATE schedule SET checked=?,due=NULL,run=?,event=?,blocker=?,
                           evidence=?,watch=?,wake='',reminded=0 WHERE task=?""",
                           (now, self.memory.run, event, evidence, evidence, conditions, task))
            elif request["action"] == "checked" and not row["blocker"]:
                delay = request.get("next_in_min", row["minutes"])
                db.execute("""UPDATE schedule SET checked=?,due=?,run=?,event=?,gain=?,evidence=?,
                           wake='',watch=?,reminded=0 WHERE task=?""", (now, now + delay * 60,
                           self.memory.run, event, request.get("gain"), evidence, conditions, task))
            else:
                raise ValueError("Record changed eligibility evidence before completing blocked work.")
        return f"Recorded {task} as {request['action']}."

    def needs_market_receipt(self, task, since):
        with self.memory.db() as db:
            return bool(db.execute(_TASKS + """ WHERE s.task=? AND proof IS NOT NULL AND
                (checked IS NULL OR checked<? OR blocker<>'' OR retry<>'' OR due<=?)""",
                (task, since, time.time())).fetchone())

    @staticmethod
    def signal(db, key: str, value: str):
        """Reopen a check in the observation transaction, never infer eligibility."""
        woke = []
        for task, watch in db.execute("SELECT task,watch FROM schedule WHERE watch<>'[]'").fetchall():
            for condition in json.loads(watch):
                if condition["key"].strip().casefold() != key.casefold():
                    continue
                if "was" in condition:
                    if value.casefold() == condition["was"].strip().casefold():
                        continue
                elif not value.isdecimal() or int(value) < condition["at_least"]:
                    continue
                db.execute("""UPDATE schedule SET due=?,blocker='',wake=?,watch='[]',
                              reminded=0 WHERE task=?""", (time.time(), f"{key}={value}", task))
                woke.append(task)
                break
        return " Eligibility changed. Recheck only: " + ", ".join(woke) if woke else ""

    @staticmethod
    def summary_row(row, now):
        proof = f' proof={row["proof"]} market={row["market"]}' if row["proof"] else ""
        if row["blocker"]:
            return (f'[{row["task"]} BLOCKED{proof}] {row["objective"]} · {row["blocker"]} '
                    f'watch={row["watch"]}')
        due = "DUE" if row["due"] <= now else f'in {int((row["due"]-now)/60)}m'
        result = f'[{row["task"]} P{row["priority"]} {due}{proof}] {row["objective"]}'
        if row["retry"]:
            result += f' · INCOMPLETE {row["retry"]}'
        if row["wake"]:
            result += f' · recheck after {row["wake"]}'
        if row["watch"] != "[]":
            result += f' · watch={row["watch"]}'
        if row["checked"]:
            result += (f' · last {int((now-row["checked"])/60)}m ago {row["run"]} '
                       f'event {row["event"]} {row["evidence"]} reported_gain={row["gain"] or "unknown"}')
        return result

    def summary(self, *, compact=False):
        with self.memory.db() as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(_TASKS + " ORDER BY coalesce(due>?,0),priority,due",
                              (time.time(),))
            tasks = "\n".join(self.summary_row(row, time.time()) for row in rows)
            trades = trade_summary(db)
            if compact and trades:
                tasks = tasks.encode()[:1800].decode(errors="ignore")
            return "\n".join(filter(None, (tasks, trades)))

    def reconcile(self, ledger, *, promote=False):
        """Match by exact key. A schedule receipt can close only a same-run observation."""
        with self.memory.db() as db:
            db.row_factory = sqlite3.Row
            rows = {r["task"]: r for r in db.execute(_TASKS)}
        now = time.time()
        due = {k for k, r in rows.items() if r["due"] is not None and r["due"] <= now}
        for item in ledger.read() if rows else ():
            key = item.get("task")
            if key not in rows or key in due or item["status"] not in ("open", "in_progress", "deferred"):
                continue
            row = rows[key]
            if row["retry"]:
                ledger.update(dict(todo_id=item["id"], status="blocked",
                                   evidence=f'Incomplete market review · {row["retry"]}'))
            elif row["blocker"]:
                ledger.update(dict(todo_id=item["id"], status="blocked",
                                   evidence=f'{row["run"]} · {row["blocker"]}'))
            elif (item.get("kind") == "observation" and not item.get("gain") and row["checked"]
                  and row["run"] == self.memory.run and row["checked"] >= item["created_at"]):
                ledger.update(dict(todo_id=item["id"], status="verified",
                                   evidence=f'event {row["event"]} · {row["evidence"]}'))
        if promote:
            urgent = [r for r in rows.values() if r["task"] in due and r["priority"] == 1]
            if urgent:
                top = min(urgent, key=lambda r: r["due"])
                key = top["task"]
                ledger.ensure_checkpoint(
                    f'[schedule {key}] {self.summary_row(top, now)} At next safe break, verify eligibility. '
                    f'Report schedule_task task="{key}" checked or blocked with evidence. '
                    'No spending authority. A check alone proves no gain.',
                    top["objective"], task=key, due=top["due"])
        return set(rows) - due

    def reminder(self):
        now = time.time()
        with self.memory.db() as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(_TASKS + """ WHERE due<=? AND reminded<?
                             ORDER BY reminded,priority,due LIMIT 1""", (now, now - 900)).fetchone()
            if not row:
                return ""
            db.execute("UPDATE schedule SET reminded=? WHERE task=?", (now, row["task"]))
        return ("Due at next safe break. Check live eligibility and PLAYBOOK first. "
                "Report via schedule_task. No spend authority.\n" + self.summary_row(row, now))
