# -*- coding: utf-8 -*-
"""Read saved subscription expiry from the Cockpit Tools 1.6.2 account summary.

Usage: cockpit-panel-expiry.py --ids ids.json [--audit]
The input is a JSON list of unique local Codex IDs. Stdout is a JSON object
mapping each input ID to Unix seconds or null. An optional aggregate audit goes
to stderr. The command opens only the active local account summary, read-only.
"""

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import sys


CODEX_ID = re.compile(r"codex_[0-9a-fA-F]{32}")
RFC3339 = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})",
    re.ASCII,
)
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
LATEST_UNIX_SECOND = 253402300799


def parse_expiry(raw):
    value = raw.strip()
    if value.isascii() and value.isdigit():
        digits = value.lstrip("0") or "0"
        if len(digits) > 15:
            raise ValueError("Epoch is out of range")
        timestamp = int(digits)
        seconds = timestamp // 1000 if timestamp >= 1_000_000_000_000 else timestamp
        if seconds > LATEST_UNIX_SECOND:
            raise ValueError("Epoch is out of range")
        return seconds
    if not RFC3339.fullmatch(value):
        raise ValueError("Invalid timestamp format")
    elapsed = datetime.fromisoformat(value.upper().replace("Z", "+00:00")) - EPOCH
    return elapsed.days * 86400 + elapsed.seconds


def load_requested_ids(path):
    ids = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(ids, list) or any(
        not isinstance(item, str) or not CODEX_ID.fullmatch(item) for item in ids
    ):
        raise ValueError("Invalid ID list")
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate IDs")
    return ids


def read_index(connection, ids):
    # The native loader also selects summaries from the one completed source.
    # The transaction keeps the state and rows on the same SQLite snapshot.
    connection.execute("BEGIN")
    state = connection.execute("""
        SELECT json_extract(state, '$.source'), json_type(state, '$.complete')
        FROM account_index_state
        WHERE singleton = 1
    """).fetchone()
    if state is None or state[1] != "true" or type(state[0]) is not int:
        raise ValueError("Active account index is unavailable")
    rows = connection.execute(
        """
        SELECT summary.account_id, summary.subscription_active_until
        FROM summaries AS summary
        JOIN json_each(?) AS requested ON requested.value = summary.account_id
        WHERE summary.source = ?
    """,
        (json.dumps(ids), state[0]),
    )

    expiries = dict.fromkeys(ids)
    states = dict.fromkeys(ids, "missing")
    for account_id, raw in rows:
        if states[account_id] != "missing":
            states[account_id] = "duplicate"
            expiries[account_id] = None
        elif raw is None or isinstance(raw, str) and not raw.strip():
            states[account_id] = "blank"
        elif isinstance(raw, str):
            try:
                expiries[account_id] = parse_expiry(raw)
            except (ValueError, OverflowError):
                states[account_id] = "malformed"
            else:
                states[account_id] = "known"
        else:
            states[account_id] = "malformed"
    audit = {"requested": len(ids)}
    for state in ("known", "missing", "blank", "duplicate", "malformed"):
        audit[state] = sum(result == state for result in states.values())
    return expiries, audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ids", required=True, type=Path, help="JSON list of local Codex IDs")
    parser.add_argument("--audit", action="store_true", help="Show aggregate counts on stderr")
    args = parser.parse_args()
    try:
        ids = load_requested_ids(args.ids)
    except (OSError, UnicodeError, ValueError):
        print("Invalid or unreadable local Codex ID list.", file=sys.stderr)
        return 1

    index = Path.home() / ".cockpit_tools" / "codex_accounts.sqlite"
    try:
        with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True, timeout=3)) as reader:
            reader.execute("PRAGMA query_only = ON")
            expiries, audit = read_index(reader, ids)
    except (OSError, sqlite3.Error, ValueError):
        print("Active Cockpit account summary is unavailable.", file=sys.stderr)
        return 1
    print(json.dumps(expiries))
    if args.audit:
        print(json.dumps(audit), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
