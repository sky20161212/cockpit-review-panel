"""Read-only model breakdowns and rolling daily counts for the review panel."""

import datetime as dt
import hashlib
import json
import re
import sqlite3
from contextlib import closing


DAY_MS = 86_400_000
RECENT_MS = 18_000_000
DAY_COUNT = 7
ZONE = dt.timezone(dt.timedelta(hours=8))
TREND_FIELDS = ("n", "ok", "fail", "cancel", "hits")
MODEL_FIELDS = ("n", "ok", "fail", "cancel", "e503")
MODEL_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._/:-]{0,159}")
EFFORTS = frozenset(
    (
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "ultra",
        "auto",
        "persistent",
        "disabled",
        "enabled",
        "adaptive",
    )
)


def _stamp(timestamp):
    return dt.datetime.fromtimestamp(timestamp / 1000, ZONE).strftime("%Y-%m-%d %H:%M:%S")


def _model_name(value):
    name = value.strip() if isinstance(value, str) else ""
    # The original request can set this field. Retain only model-shaped names.
    if MODEL_NAME.fullmatch(name) and "://" not in name and not name.lower().startswith("sk-"):
        return name
    return None


def _effort_name(value):
    name = value.strip().lower() if isinstance(value, str) else ""
    return name if name in EFFORTS else None


def _count_request(counts, outcome):
    counts["n"] += 1
    counts[outcome] += 1


def _read_history(db, account_ids, start, stop):
    """Fetch the six older buckets and their tables' observed coverage boundary."""
    params = (start, DAY_MS, start, stop, json.dumps(list(account_ids)))
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as con:
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        first_request, first_hit = con.execute("""
            SELECT (SELECT min(timestamp) FROM request_logs),
                   (SELECT min(timestamp) FROM overload_attempts_v1)
        """).fetchone()
        requests = con.execute(
            """
            SELECT (timestamp - ?) / ? AS bucket, account_id, count(*),
                   sum(CASE WHEN success THEN 1 ELSE 0 END),
                   sum(CASE WHEN success THEN 0 WHEN http_status = 499 THEN 1 ELSE 0 END)
              FROM request_logs
             WHERE timestamp >= ? AND timestamp < ?
               AND account_id IN (SELECT value FROM json_each(?))
             GROUP BY bucket, account_id
        """,
            params,
        ).fetchall()
        hits = con.execute(
            """
            SELECT (timestamp - ?) / ? AS bucket, account_id, count(*)
              FROM overload_attempts_v1
             WHERE timestamp >= ? AND timestamp < ?
               AND account_id IN (SELECT value FROM json_each(?))
             GROUP BY bucket, account_id
        """,
            params,
        ).fetchall()
    coverage = (
        max(first_request, first_hit) if first_request is not None and first_hit is not None else None
    )
    return requests, hits, coverage


def enrich(panel, before, snap, db):
    """Add aggregate model and daily stats in place, using the existing final-log snapshot."""
    day_start, since, end = (snap[field] for field in ("start", "since", "end"))
    if day_start != end - DAY_MS or since != end - RECENT_MS:
        raise ValueError("Model and trend windows differ from the review windows")

    accounts = [a for a in before["accounts"] if a["plan"] != "API_KEY"]
    keys = {a["memberId"] or a["id"]: hashlib.sha256(a["id"].encode()).hexdigest()[:14] for a in accounts}
    rows = {row["key"]: row for row in panel["rows"]}
    if len(keys) != len(accounts) or len(rows) != len(accounts) or rows.keys() != set(keys.values()):
        raise ValueError("Model and trend account scope differs from the review roster")

    start = end - DAY_COUNT * DAY_MS
    try:
        old_requests, old_hits, coverage = _read_history(db, keys, start, day_start)
    except sqlite3.OperationalError:
        # The review's frozen day stays usable if the historical database rolls over.
        old_requests, old_hits, coverage = (), (), None

    days = []
    for i in range(DAY_COUNT):
        lower = start + i * DAY_MS
        days.append(
            dict(
                start=_stamp(lower),
                end=_stamp(lower + DAY_MS),
                complete=coverage is not None and coverage <= lower,
                **dict.fromkeys(TREND_FIELDS, 0),
            )
        )
    account_days = {account: [day.copy() for day in days] for account in keys}
    for bucket, account, n, ok, cancel in old_requests:
        account_days[account][bucket].update(n=n, ok=ok, cancel=cancel, fail=n - ok - cancel)
    for bucket, account, hits in old_hits:
        account_days[account][bucket]["hits"] = hits

    def counts_by_window():
        return {window: dict.fromkeys(MODEL_FIELDS, 0) for window in ("day", "recent")}

    models = {}
    for log in snap["logs"]:
        account, timestamp = log["a"], log["t"]
        if account not in keys or not day_start <= timestamp < end:
            continue
        status = log["status"]
        outcome = "ok" if log["ok"] else "cancel" if status == 499 else "fail"
        _count_request(account_days[account][-1], outcome)

        model, effort = _model_name(log["model"]), _effort_name(log["effort"])
        group = models.get((model, effort))
        if group is None:
            group = models[model, effort] = dict(
                model=model, effort=effort, accounts={}, **counts_by_window()
            )
        key = keys[account]
        detail = group["accounts"].get(key)
        if detail is None:
            detail = group["accounts"][key] = dict(key=key, **counts_by_window())
        for window in ("day", "recent") if timestamp >= since else ("day",):
            for stats in (group[window], detail[window]):
                _count_request(stats, outcome)
                stats["e503"] += status == 503

    for log in snap["ov"]:
        account = log["a"]
        if account in keys and day_start <= log["t"] < end:
            account_days[account][-1]["hits"] += 1

    for account, key in keys.items():
        buckets = account_days[account]
        if any(buckets[-1][field] != rows[key][field] for field in TREND_FIELDS):
            raise ValueError("Latest trend bucket differs from the current review counts")
        for total, bucket in zip(days, buckets):
            for field in TREND_FIELDS:
                total[field] += bucket[field]

    for account, key in keys.items():
        rows[key]["days"] = account_days[account]
    for group in models.values():
        group["accounts"] = [value for _, value in sorted(group["accounts"].items())]
    panel["days"] = days
    panel["models"] = sorted(
        models.values(), key=lambda m: (-m["day"]["n"], m["model"] or "", m["effort"] or "")
    )
