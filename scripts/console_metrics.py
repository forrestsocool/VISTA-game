"""Incremental, exact trend aggregates. The index writer owns every update."""
from collections import defaultdict

import orjson

WIDTHS = (15, 60, 360, 1440)

SCHEMA = """
CREATE TABLE IF NOT EXISTS bins(
    width INTEGER, start INTEGER, n INTEGER, observed INTEGER, changed INTEGER,
    waits INTEGER, latency INTEGER, taps INTEGER, distinct_taps INTEGER,
    tokens INTEGER, cached INTEGER, streak INTEGER,
    PRIMARY KEY(width,start)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS tap_keys(
    width INTEGER, start INTEGER, x INTEGER, y INTEGER,
    PRIMARY KEY(width,start,x,y)
) WITHOUT ROWID;
"""


def aggregate(db, steps):
    # Width zero holds lifetime counters, including steps without real timestamps.
    groups = defaultdict(list)
    for step in steps:
        groups[0, 0].append(step)
        if step.get("recorded"):
            ts = int(step["ts"])
            for width in WIDTHS:
                groups[width, ts-ts%width].append(step)
    for (width, start), rows in groups.items():
        taps = [r["bucket"] for r in rows if r["bucket"] is not None]
        before = db.total_changes
        db.executemany("INSERT OR IGNORE INTO tap_keys VALUES(?,?,?,?)",
                       ((width, start, x, y) for x, y in set(taps)))
        unique = db.total_changes - before
        db.execute("""
            INSERT INTO bins VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(width,start) DO UPDATE SET
                n=n+excluded.n, observed=observed+excluded.observed, changed=changed+excluded.changed,
                waits=waits+excluded.waits, latency=latency+excluded.latency, taps=taps+excluded.taps,
                distinct_taps=distinct_taps+excluded.distinct_taps, tokens=tokens+excluded.tokens,
                cached=cached+excluded.cached, streak=max(streak,excluded.streak)
        """, (width, start, len(rows), sum(r["observed"] for r in rows), sum(r["changed"] for r in rows),
              sum(r["tool"] == "wait" for r in rows), sum(round(r["latency_s"]*1000) for r in rows),
              len(taps), unique, sum(r["input_tokens"] for r in rows), sum(r["cached_tokens"] for r in rows),
              max(r["streak"] for r in rows)))


def point(n, observed, changed, waits, latency, taps, distinct):
    return dict(steps=n, observed=observed, taps=taps,
                change_rate=round(changed*100/observed, 1) if observed else None,
                wait_rate=round(waits*100/n, 1), avg_latency_s=round(latency/1000/n, 2),
                dup_tap_rate=round((taps-distinct)*100/taps, 1) if taps else None)


def lifetime(db):
    row = db.execute("SELECT * FROM bins WHERE width=0 AND start=0").fetchone()
    if not row:
        return None
    _, _, n, observed, changed, waits, latency, taps, distinct, tokens, cached, streak = row
    first, last = [db.execute("SELECT data FROM steps ORDER BY seq "+order+" LIMIT 1").fetchone()
                   for order in ("ASC", "DESC")]
    seconds = max(latency/1000, orjson.loads(last[0])["ts"] - orjson.loads(first[0])["ts"])
    result = point(n, observed, changed, waits, latency, taps, distinct)
    result.update(max_streak=streak, steps_per_hr=round(n*3600/seconds, 1) if seconds >= 5 else 0.,
                  avg_input_tokens=int(round(tokens/n)), cache_hit_rate=round(cached*100/tokens, 1) if tokens else 0.)
    for key in ("dup_tap_rate", "change_rate"):
        if result[key] is None:
            result[key] = 0.
    return result


def trend(db, span, end):
    width = span // 60
    first = db.execute("SELECT min(ts) FROM steps").fetchone()[0]
    last = db.execute("SELECT max(ts) FROM steps").fetchone()[0]
    if last is None:
        return {"points": []}
    latest = (int(last)//width+1)*width
    end = min(end or latest, latest)
    start = end-span
    if end % width == 0:
        rows = db.execute("""
            SELECT (start-?)/width,n,observed,changed,waits,latency,taps,distinct_taps
            FROM bins WHERE width=? AND start>=? AND start<?
        """, (start, width, start, end))
    else:
        # Arbitrary legacy boundaries cut across bins. Keep exact half-open
        # intervals and count distinct tap coordinates across the entire bin.
        rows = db.execute("""
            WITH samples AS (
              SELECT CAST((ts-?)/? AS INTEGER) AS slot, CAST(data AS TEXT) AS j
              FROM steps WHERE ts>=? AND ts<?
            )
            SELECT slot,count(*),sum(json_extract(j,'$.observed')),sum(json_extract(j,'$.changed')),
                   sum(json_extract(j,'$.tool')='wait'),sum(round(json_extract(j,'$.latency_s')*1000)),
                   count(json_extract(j,'$.bucket')),count(DISTINCT json_extract(j,'$.bucket'))
            FROM samples GROUP BY slot
        """, (start, width, start, end))
    points = [None]*60
    for slot, *counts in rows:
        points[slot] = point(*counts)
    return dict(start=start, end=end, latest=latest, first=first, interval=width, points=points)
