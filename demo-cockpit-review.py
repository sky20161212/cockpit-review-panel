# -*- coding: utf-8 -*-
"""Generate an interactive anonymous report from synthetic Cockpit data.

Windows / Python 3.10+ / pywin32. Run beside the panel:
    python demo-cockpit-review.py --output demo.html
A separately installed copy accepts --root PATH_TO_REPOSITORY.
"""
import argparse
import copy
import io
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing, redirect_stdout
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace
from unittest.mock import patch

# All timestamps and inputs are illustrative. Seven rolling days end on 2030-01-08 UTC.
END = 1_894_060_800
MODEL = "gpt-6.3-astra"
EFFORT = "xhigh"
DAY = 86_400


def require(condition, message):
    if not condition:
        raise ValueError(message)


def roster_fixture():
    accounts = []
    for i in range(8):
        account = f"fixture-account-{i}"
        team = i in (1, 2, 3, 4)
        tags = ["需要重新授权"] if i == 4 else ["待评估"]
        accounts.append(dict(id=account, memberId=account if i != 7 else None,
                             email=f"member{i}@example.invalid", plan="Team" if team else "Plus",
                             name=f"fixture-team-{i // 3}" if team else "",
                             space=f"fixture-team-{i // 3}" if team else "个人空间",
                             tags=tags, paused=i == 6, mode="codex", hourly=15 if i == 1 else 20,
                             weekly=5))
    return dict(accounts=accounts, order=[a["memberId"] for a in accounts if a["memberId"]],
                enabled=True, routingStrategy="auto", gatewayMode="codex",
                at="2029-12-31 08:00:00")


def build_logs(db, accounts):
    """Write metadata-only logs, including retained first attempts and six earlier windows."""
    counts = dict(n=0, ok=0, fail=0, cancel=0, hits=0)
    with closing(sqlite3.connect(db)) as con:
        con.executescript("""
            CREATE TABLE request_logs(id INTEGER PRIMARY KEY, request_id TEXT, account_id TEXT,
                timestamp INTEGER, success INTEGER, http_status INTEGER, error_category TEXT,
                requested_model TEXT, upstream_model TEXT, reasoning_effort TEXT,
                first_response_ms INTEGER, latency_ms INTEGER, input_tokens INTEGER,
                output_tokens INTEGER, reasoning_tokens INTEGER, official_account_id TEXT,
                model_id TEXT, api_key_id TEXT);
            CREATE TABLE overload_attempts_v1(request_id TEXT, account_id TEXT, timestamp INTEGER,
                sequence INTEGER, model TEXT, outcome TEXT);
            CREATE TABLE request_diagnostics(request_id TEXT, attempts_json TEXT);
            CREATE TABLE request_session_lookup(request_id TEXT, effective_session_id TEXT);
        """)
        for days_ago in range(6, -1, -1):
            for i, account in enumerate(accounts):
                samples = (82, 66, 57, 42, 8, 23, 4, 2)[i] if days_ago == 0 else 2 + (i + days_ago) % 5
                for j in range(samples):
                    rid = f"fixture-request-{days_ago}-{i}-{j}"
                    aid = account["id"]
                    # Place alternating samples in the short window and across the rest of the day.
                    age = (1 + 3*j) * 60 if j % 2 == 0 else 18_100 + 791*j
                    ts = (END - DAY*days_ago - age) * 1000
                    fixed = j % 7 != 0
                    model, effort = (MODEL, EFFORT) if fixed else ("gpt-4o-mini", "low")
                    failed = i in (2, 3) and j % (13 if i == 2 else 5) == 1
                    status = 503 if failed else 499 if j == 17 else 200
                    ok = status == 200
                    overloaded = failed or (i == 1 and j in (2, 4))
                    cause = "server_is_overloaded" if failed else None
                    con.execute("INSERT INTO request_logs VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (rid, aid, ts, ok, status, cause, model, model, effort, 800+i*40,
                                 2000+j*11, 210, 74 if ok else 0, 20 if ok else 0,
                                 account["name"], model, "fixture-client"))
                    con.execute("INSERT INTO request_session_lookup VALUES(?,?)",
                                (rid, f"fixture-session-{i}-{j%3}"))
                    attempt = dict(accountId=aid, sequence=1, status=503 if overloaded else status,
                                   success=ok and not overloaded, modelId=model, responseModel=model,
                                   clientReasoning=dict(mode=effort), upstreamReasoning=dict(mode=effort),
                                   errorCategory="server_is_overloaded" if overloaded else None)
                    attempts = [attempt]
                    if overloaded:
                        con.execute("INSERT INTO overload_attempts_v1 VALUES(?,?,?,?,?,?)",
                                    (rid, aid, ts, 1, model, "failed" if failed else "recovered"))
                        if ok:
                            attempts.append(dict(attempt, sequence=2, status=200, success=True,
                                                 errorCategory=None))
                    con.execute("INSERT INTO request_diagnostics VALUES(?,?)", (rid, json.dumps(attempts)))
                    if days_ago == 0:
                        counts["n"] += 1
                        counts["ok" if ok else "cancel" if status == 499 else "fail"] += 1
                        counts["hits"] += int(overloaded)
        con.commit()
    return counts


def generate(repo, sandbox, report):
    before = roster_fixture()
    accounts = before["accounts"]
    ids = [a["id"] for a in accounts]
    pool = dict(enabled=True, routingStrategy="auto", accountIds=before["order"])
    home, db, cli = sandbox / "history-root", sandbox / "fixture.sqlite", sandbox / "fixture-cli"
    cli.touch()  # Presence check only. Every subprocess call is intercepted below.
    expected = build_logs(db, accounts)
    db.with_name("codex_local_access.json").write_text(json.dumps(dict(
        sessionAffinity=True, sessionAffinityTtlMs=1800000, customRoutingRules=[])), encoding="utf-8")
    layers = {name: run_path(str(repo / (name + ".py"))) for name in (
        "plan-cockpit-member-labels", "cockpit-service-reliability", "cockpit-quota-guard",
        "cockpit-api-service-stats")}
    def quota(item):
        i = ids.index(item[0])
        if i == 5:
            return dict(status="stale")
        return dict(status="available", updatedAt=END-60, data=dict(
            hourly=dict(windowMinutes=300, remainingPercent=(93,77,18,56,64,0,41,52)[i], resetAt=END+7200),
            weekly=dict(windowMinutes=10080, remainingPercent=8 if i == 1 else 75, resetAt=END+DAY*3)))
    layers["cockpit-quota-guard"]["read_quota"] = quota

    def fake_cli(argv, **kwargs):
        require(str(argv[0]) == str(cli), "Unexpected executable")
        if list(argv[1:]) == ["account", "list", "codex", "--json"]:
            payload = accounts
        elif list(argv[1:]) == ["api-service", "members", "--json"]:
            payload = [dict(accountId=a["id"], sourceAccountId=a["id"], paused=a["paused"])
                       for a in accounts if a["memberId"]]
        else:
            raise ValueError("Unexpected CLI operation")
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload))

    def adapter(action, *args):
        if action == "read-pool":
            return copy.deepcopy(pool)
        if action == "read-meta":
            require(json.loads(args[0].read_text(encoding="utf-8")) == ids, "Metadata scope changed")
            return dict(rows=[dict(id=a["id"], tags=a["tags"], requires_reauth=i == 3,
                                   reauth_recovered=i == 4, reauth_clear_candidate=i == 4)
                              for i, a in enumerate(accounts)])
        if action == "verify":
            plan = json.loads(args[0].read_text(encoding="utf-8"))
            require(plan["snapshotPool"] == pool and args[-1] == "0", "Unexpected verification mode")
            for row in plan["rows"]:
                require(accounts[ids.index(row["accountId"])]["tags"] == row["before"],
                        "Plan and fixture roster disagree")
            return dict(verified=True)
        raise ValueError("Unexpected adapter operation")

    def tool(name, *args, **kwargs):
        if name == "cockpit-panel-expiry":
            return json.dumps({aid: END + (i+1)*DAY*2 for i, aid in enumerate(ids)})
        require(name in ("plan-cockpit-member-labels", "cockpit-api-service-stats"),
                "Unexpected tool request")
        argv = [name, *map(str, args)]
        if name == "cockpit-api-service-stats":
            argv.extend(["--db", str(db)])
        out = io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(out):
            layers[name]["main"]()
        return out.getvalue()

    def denied(*args, **kwargs):
        raise ValueError("Unexpected external operation")

    with patch.object(subprocess, "run", fake_cli), patch.object(subprocess, "Popen", denied), \
         patch.object(socket, "socket", denied):
        ctx = run_path(str(repo / "cockpit-review-panel.py"))["collect"].__globals__
        ctx.update(HOME=home, HIST=home / "history", DB=db, CLI=cli, WRITES_ENABLED=False,
                   MODEL=MODEL, EFFORT=EFFORT, roster=lambda: copy.deepcopy(before), meta=adapter,
                   loadmod=layers.__getitem__, tool=tool, patch_status=lambda: False,
                   time=SimpleNamespace(time=lambda: END), stamp=lambda: "20300108-080000-000000")
        # A synthetic scratch directory needs no Windows profile keys. Keep the real
        # aliaser and anonymous projection, replacing only the DPAPI storage boundary.
        privacy = ctx["PRIV"]
        def clear_bytes(value):
            return value
        privacy.update(seal=clear_bytes, unseal=clear_bytes)
        privacy["aliaser"].__globals__.update(seal=clear_bytes, unseal=clear_bytes)
        initial_db = db.read_bytes()
        panel = ctx["collect"]()
        require(initial_db == db.read_bytes(), "Read-only collection modified source logs")
        require(not panel["locked"] and len(panel["rows"]) == len(accounts), "Incomplete fixture collection")
        require(any(r["change"] for r in panel["rows"]) and panel["alerts"]["auth"] == 1 and
                panel["alerts"]["recovery"] == 1, "Rating or authorization fixtures were lost")
        require(len(panel["models"]) >= 2 and all(d["n"] for d in panel["days"]) and
                len(panel["days"]) == 7, "Model or history coverage mismatch")
        require(panel.get("sessionUsage", {}).get("sessions", 0) > 0 and
                panel["diag"]["fixedTotal"] == panel["diag"]["fixedObserved"] > 0,
                "Missing synthetic session or first-attempt diagnostics")
        panel["demo"] = True
        ctx["write"](ctx["choose"]() / "panel.json", panel)
        ctx["offline_file"](report)
    html = report.read_text(encoding="utf-8")
    marker = "const INITIAL="
    require(marker in html, "Offline data missing")
    packet, _ = json.JSONDecoder().raw_decode(html.split(marker, 1)[1].lstrip())
    public = packet["data"]
    require(public["demo"] and public["privacy"] == "anonymous-v2" and not public["canApply"]
            and "planSha" not in public and not public["written"], "Offline privacy/write state mismatch")
    for key, value in expected.items():
        require(value == public["service"][key] == packet["history"][0][key] ==
                sum(row[key] for row in public["rows"]) == public["days"][-1][key], "Count mismatch: " + key)
    payload = json.dumps(packet, ensure_ascii=False)
    require(not any(raw in html for raw in ("@example.invalid", "fixture-", str(sandbox), str(repo))),
            "A private fixture value reached the exported HTML")
    require(not re.search(r"[A-Za-z]:[/\\]|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", payload),
            "Identity or absolute path in the exported report")
    require(all(re.fullmatch(r"账号 [A-F0-9]{10}", r["email"]) for r in public["rows"]),
            "Missing account aliases")
    return expected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="new .html file")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent,
                        help="directory containing cockpit-review-panel.py")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("The review panel requires Windows and pywin32.")
    repo, out = args.root.resolve(), args.output.resolve()
    if not (repo / "cockpit-review-panel.py").is_file():
        parser.error("Panel source missing. Point --root to the repository directory.")
    if out.suffix.lower() != ".html" or out.exists() or not out.parent.is_dir():
        parser.error("Choose a new .html file in an existing directory.")
    with tempfile.TemporaryDirectory(prefix="cockpit-demo-", dir=out.parent) as tmp:
        box = Path(tmp)
        env = {key: str(box) for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP")}
        env.update({key: value for key, value in os.environ.items()
                    if key in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE")})
        with patch.dict(os.environ, env, clear=True):
            temp_report = box / "public.html"
            totals = generate(repo, box, temp_report)
        # Same-volume Windows rename atomically publishes the validated file and refuses
        # to overwrite a file created by another writer while the demo was running.
        temp_report.rename(out)
    print(f"Demo verified: 8 accounts, {totals['n']} requests, {totals['hits']} overload attempts.")


if __name__ == "__main__":
    main()
