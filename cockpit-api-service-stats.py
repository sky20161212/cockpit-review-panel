# -*- coding: utf-8 -*-
"""Read-only Cockpit Codex API Service overload-attempt statistics."""

import argparse
import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def load_accounts(cli: str, platform: str, *, timeout=None, background=True, strict=False):
    """Read the CLI roster without creating a console window in GUI/background callers."""
    p = subprocess.run(
        [cli, "account", "list", platform, "--json"],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        creationflags=NO_WINDOW if background else 0,
    )
    payload = json.loads(p.stdout)
    accounts = payload.get("accounts", payload) if isinstance(payload, dict) else payload
    if strict and (
        not isinstance(accounts, list)
        or any(not isinstance(a, dict) or not isinstance(a.get("id"), str) or not a["id"] for a in accounts)
        or len({a["id"] for a in accounts}) != len(accounts)
    ):
        raise ValueError("Unexpected or incomplete account list")
    return {a.get("id"): a for a in accounts if a.get("id")}


def main():
    parser = argparse.ArgumentParser(
        description="统计 Cockpit Codex API Service 的账号负载尝试次数并关联计划与邮箱"
    )
    parser.add_argument(
        "--db", type=Path, default=Path.home() / ".cockpit_tools" / "codex_local_access_logs.sqlite"
    )
    parser.add_argument("--cli", default="cockpit-cli")
    parser.add_argument("--threshold", type=int, default=100)
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--through-ms", type=int, help="Include records through the given Unix millisecond (inclusive)"
    )
    parser.add_argument(
        "--workspace-groups",
        action="store_true",
        help="Compare observed workspace identifiers, returning only local group numbers",
    )
    parser.add_argument(
        "--members-only",
        action="store_true",
        help="Select only the current Codex API Service members, keeping historical accounts out",
    )
    parser.add_argument(
        "--compare",
        type=Path,
        help="Compare with a prior account report using the same threshold and log start",
    )
    parser.add_argument("--output", type=Path, help="Save a UTF-8 JSON snapshot")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    accounts = load_accounts(args.cli, "codex")
    members = None
    if args.members_only:
        raw = json.loads(
            subprocess.run(
                [args.cli, "api-service", "members", "--json"],
                check=True,
                capture_output=True,
                encoding="utf-8",
                timeout=15,
                creationflags=NO_WINDOW,
            ).stdout
        )
        entries = raw["members"] if isinstance(raw, dict) else raw
        members = {m["accountId"]: (m.get("sourceAccountId") or m["accountId"]) for m in entries}
        if len(members) != len(entries) or not all(a in accounts for a in members.values()):
            raise ValueError("Unresolved service member metadata")
        checked_ms = time.time_ns() // 1000000
    if args.compare and not args.members_only:
        parser.error("--compare requires --members-only")
    prior = json.loads(args.compare.read_text(encoding="utf-8-sig")) if args.compare else None
    groups = {}
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        start, end = con.execute(
            "SELECT min(timestamp),max(timestamp) FROM overload_attempts_v1 WHERE (? IS NULL OR timestamp<=?)",
            (args.through_ms, args.through_ms),
        ).fetchone()
        if prior:
            if (
                prior["first_seen_ms"] != start
                or prior["threshold_exclusive"] != args.threshold
                or prior["last_seen_ms"] > end
            ):
                raise ValueError(
                    "Cannot compare different thresholds, reversed snapshots or different log starts"
                )
            previous_counts = dict(
                con.execute(
                    "SELECT account_id,count(*) FROM overload_attempts_v1 WHERE timestamp BETWEEN ? AND ? GROUP BY account_id",
                    (start, prior["last_seen_ms"]),
                )
            )
        rows = con.execute(
            """
            SELECT account_id, COUNT(*) AS attempts,
                   SUM(outcome='recovered'), SUM(outcome='failed'), SUM(outcome='cancelled'),
                   MIN(timestamp), MAX(timestamp)
            FROM overload_attempts_v1
            WHERE timestamp BETWEEN ? AND ?
            GROUP BY account_id
            HAVING COUNT(*) > ?
            ORDER BY attempts DESC, account_id
        """,
            (start, end, args.threshold),
        ).fetchall()
        if args.workspace_groups and rows:
            # Only return equality groups. Do not emit the underlying workspace identifiers.
            groups = {
                a: (n, g)
                for a, n, g in con.execute(
                    """
                SELECT account_id,count(DISTINCT nullif(official_account_id,'')),
                       dense_rank() OVER (ORDER BY max(nullif(official_account_id,'')))
                FROM request_logs WHERE timestamp BETWEEN ? AND ?
                GROUP BY account_id
            """,
                    (start, end),
                )
            }
    result = []
    for account_id, attempts, recovered, failed, cancelled, first_ms, last_ms in rows:
        if members is not None and account_id not in members:
            continue
        a = accounts.get(members[account_id] if members is not None else account_id, {})
        result.append(
            {
                "account_id": account_id,
                "email": a.get("email", ""),
                "plan": a.get("plan", "unknown"),
                "name": a.get("name"),
                "tags": a.get("tags", []),
                "overload_attempts": attempts,
                "recovered": recovered or 0,
                "failed": failed or 0,
                "cancelled": cancelled or 0,
                "first_seen_ms": first_ms,
                "last_seen_ms": last_ms,
            }
        )
        if args.workspace_groups:
            n, g = groups.get(account_id, (0, None))
            result[-1].update(workspace_matches=n, workspace_group=g if n == 1 else None)
    payload = {
        "threshold_exclusive": args.threshold,
        "first_seen_ms": start,
        "last_seen_ms": end,
        "rows": result,
    }
    if members is not None:
        payload.update(member_count=len(members), membership_checked_ms=checked_ms)
    if prior:
        old = {r["account_id"]: r for r in prior["rows"]}
        if any(previous_counts.get(k, 0) != v["overload_attempts"] for k, v in old.items()):
            raise ValueError("Historical counts differ from saved snapshot")
        current = {r["account_id"]: r for r in result}
        changes = {
            "from_ms": prior["last_seen_ms"],
            "prior_count": len(old),
            "retained": len(old.keys() & current.keys()),
            "removed": [r for k, r in old.items() if k not in members],
            "entered": [
                dict(r, previous_attempts=previous_counts.get(k, 0))
                for k, r in current.items()
                if k not in old
            ],
        }
        payload["changes"] = changes
    if args.output:
        args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    elif args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        for r in result:
            print(
                "\t".join(
                    str(r[k])
                    for k in (
                        "plan",
                        "email",
                        "account_id",
                        "overload_attempts",
                        "recovered",
                        "failed",
                        "cancelled",
                        "name",
                    )
                )
            )


if __name__ == "__main__":
    main()
