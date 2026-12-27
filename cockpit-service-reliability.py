# -*- coding: utf-8 -*-
"""Read-only service quality diagnostics. This never reads prompts, completions or auth data.
Use --start/--since/--end ISO local times. --since is the shorter comparison window.
A frozen --snapshot supports repeatable analysis after recent diagnostics roll off.
"""

import argparse, sqlite3, json, subprocess, datetime as dt, sys, html, statistics, math
from pathlib import Path
from collections import Counter, defaultdict
from contextlib import closing
from runpy import run_path


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

ZONE = dt.timezone(dt.timedelta(hours=8))


def ms(t):
    return int(dt.datetime.fromisoformat(t).replace(tzinfo=ZONE).timestamp() * 1000)


def fmt(t):
    return dt.datetime.fromtimestamp(t / 1000, ZONE).strftime("%Y-%m-%d %H:%M:%S")


def capture(p):
    load = run_path(str(Path(__file__).with_name("cockpit-api-service-stats.py")))["load_accounts"]
    meta = load(p.cli, "codex", background=True)
    members = json.loads(
        subprocess.run(
            [p.cli, "api-service", "members", "--json"],
            capture_output=True,
            encoding="utf8",
            check=True,
            timeout=15,
            creationflags=NO_WINDOW,
        ).stdout
    )
    if isinstance(members, dict):
        members = members["members"]
    acct = {}
    if getattr(p, "all_imported", False):
        # Include former service members while retaining their own historical log identity.
        active = {r.get("sourceAccountId") or r["accountId"] for r in members}
        if len(active) != len(members) or not active <= meta.keys():
            raise ValueError("Ambiguous service mapping")
        members = [dict(m, member=True) for m in members] + [
            dict(accountId=i, sourceAccountId=i, member=False, paused=None) for i in meta if i not in active
        ]
        if len({m["accountId"] for m in members}) != len(meta):
            raise ValueError("Duplicate log identity")
    quotas = (
        json.loads(p.cached_quota.read_text(encoding="utf-8-sig"))
        if getattr(p, "cached_quota", None)
        else None
    )
    if quotas is not None and set(quotas) != set(meta):
        raise ValueError("Quota/roster mismatch")
    for m in members:
        a = meta[m.get("sourceAccountId") or m["accountId"]]
        label = (
            a.get("name")
            if a["plan"].lower() in ("team", "chatgptteamplan")
            else "Plus"
            if a["plan"].lower() in ("plus", "chatgptplusplan")
            else a["plan"]
        )
        acct[m["accountId"]] = dict(
            email=a["email"],
            space=label or "未命名",
            tagged=any("降智" in t for t in a.get("tags", [])),
            paused=m["paused"],
        )
        if getattr(p, "all_imported", False):
            v = acct[m["accountId"]]
            v.update(
                member=m["member"],
                plan="Team" if a["plan"].lower() in ("team", "chatgptteamplan") else label,
                tags=a.get("tags") or [],
                quota=quotas.get(m["sourceAccountId"] or m["accountId"]) if quotas else None,
            )
            if v["plan"] == "API_KEY":
                v["email"] = "API Key 配置"
    start, since, end = map(ms, (p.start, p.since, p.end))
    if not start <= since < end:
        raise ValueError("Invalid review window")
    with closing(sqlite3.connect(p.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        db.row_factory = sqlite3.Row

        def select(sql, params=()):
            return [dict(r) for r in db.execute(sql, params)]

        # Anonymous integer keys allow repeatable joins with no request identifiers in snapshots.
        idmap = {}

        def anonymize(r):
            req = r.pop("rid")
            if not req:
                raise ValueError("Missing request ID")
            r["k"] = idmap.setdefault(req, len(idmap) + 1)
            return r

        logs = [
            anonymize(r)
            for r in select(
                """SELECT request_id rid,account_id a,timestamp t,success ok,http_status status,
          error_category cat,requested_model model,upstream_model up,reasoning_effort effort,
          first_response_ms first,latency_ms latency,input_tokens inp,output_tokens outp,reasoning_tokens reason
          FROM request_logs WHERE timestamp>=? and timestamp<? ORDER BY timestamp,id""",
                (start, end),
            )
            if r["a"] in acct
        ]
        if len(logs) != len(idmap):
            raise ValueError("Duplicate request ID in final logs")
        ov = [
            anonymize(r)
            for r in select(
                """SELECT o.request_id rid,o.account_id a,o.timestamp t,o.sequence seq,o.model model
           FROM overload_attempts_v1 o where o.timestamp>=? AND o.timestamp<?""",
                (start, end),
            )
            if r["a"] in acct
        ]
        attempts = [
            anonymize(r)
            for r in select(
                """SELECT l.request_id rid,l.timestamp t, j.key pos,
           json_extract(j.value,'$.accountId') a,json_extract(j.value,'$.sequence') seq,
           json_extract(j.value,'$.startedAtMs') began,json_extract(j.value,'$.status') status,
           json_extract(j.value,'$.success') ok,json_extract(j.value,'$.errorCategory') cat,
           json_extract(j.value,'$.modelId') model,json_extract(j.value,'$.responseModel') resp,
           json_extract(j.value,'$.clientReasoning.mode') client,json_extract(j.value,'$.upstreamReasoning.mode') up,
           json_extract(j.value,'$.requestSize') sz,
           exists(SELECT 1 FROM overload_attempts_v1 o WHERE o.request_id=l.request_id AND
             o.sequence=json_extract(j.value,'$.sequence') AND o.account_id=json_extract(j.value,'$.accountId')) hit
           FROM request_diagnostics d JOIN request_logs l ON d.request_id=l.request_id,
             json_each(CASE WHEN json_valid(d.attempts_json) then d.attempts_json else '[]' end) j
           WHERE l.timestamp>=? and l.timestamp<? ORDER BY l.timestamp,l.id,j.key""",
                (start, end),
            )
            if r["a"] in acct
        ]
        for a in attempts:
            if not isinstance(a["sz"], (int, float)):
                a["sz"] = None
        return dict(start=start, since=since, end=end, meta=acct, logs=logs, ov=ov, attempts=attempts)


def med(values):
    xs = [x for x in values if x is not None]
    return round(statistics.median(xs) / 1000, 2) if xs else None


def stats(rows):
    done = [r for r in rows if r["ok"]]
    return dict(
        n=len(rows),
        success=len(done),
        cancel=sum(r["status"] == 499 for r in rows),
        failed=sum(not r["ok"] and r["status"] != 499 for r in rows),
        final503=sum(r["status"] == 503 for r in rows),
        median=med(r["first"] for r in done if r["first"] is not None and r["first"] > 0),
        totalMedian=med(r["latency"] for r in done),
        nonzeroReason=sum(r["reason"] > 0 for r in done),
        noOutput=sum(not r["outp"] for r in done),
        modelKnown=sum(bool(r["model"] and r["up"]) for r in rows),
        different=sum(bool(r["model"] and r["up"] and r["model"] != r["up"]) for r in rows),
    )


def compare(rows):
    return dict(
        n=len(rows),
        hit=sum(r["hit"] for r in rows),
        overloadCode=sum(r["cat"] == "server_is_overloaded" for r in rows),
        first503=sum(r["status"] == 503 for r in rows),
        recover=sum(r["hit"] and r["final"]["ok"] for r in rows),
        switchedOk=sum(r["hit"] and r["final"]["ok"] and r["a"] != r["final"]["a"] for r in rows),
        hitCancel=sum(r["hit"] and r["final"]["status"] == 499 for r in rows),
        after=stats([r["final"] for r in rows]),
        hitFinal=stats([r["final"] for r in rows if r["hit"]]),
        clearFinal=stats([r["final"] for r in rows if not r["hit"]]),
        inputsMedian=statistics.median([r["final"]["inp"] for r in rows if r["final"]["ok"]])
        if any(r["final"]["ok"] for r in rows)
        else None,
    )


def analyze(d, a):
    meta = d["meta"]
    logs = d["logs"]
    ov = d["ov"]
    attempts = d["attempts"]
    if a.refresh_labels:
        load = run_path(str(Path(__file__).with_name("cockpit-api-service-stats.py")))["load_accounts"]
        labels = load(a.cli, "codex")
        for i, m in meta.items():
            if labels[i]["email"] != m["email"]:
                raise ValueError("Source identity changed")
            if m["space"] == "chatgptteamplan" and labels[i]["name"]:
                m["space"] = labels[i]["name"]
    byid = {r["k"]: r for r in logs}
    periods = [fmt(d[k]) for k in ["start", "since", "end"]]

    def target(r):
        return r["model"] == a.model and r["effort"] == a.effort

    recent = [r for r in logs if r["t"] >= d["since"]]
    first = [
        dict(r, final=byid[r["k"]])
        for r in attempts
        if r["pos"] == 0 and r["k"] in byid and r["t"] >= d["since"]
    ]
    known = {r["k"] for r in first}
    if (
        len(known) != len(first)
        or any(r["seq"] != 1 or r["t"] != r["final"]["t"] for r in first)
        or not known <= {r["k"] for r in recent}
    ):
        raise ValueError("Invalid or ambiguous first-attempt identities")
    missing = [r for r in recent if r["k"] not in known]
    if missing and (not getattr(a, "allow_partial_diagnostics", False) or a.html):
        raise ValueError("Insufficient first attempt coverage. Choose a more recent window.")
    sub = [r for r in first if target(r["final"])]
    primary = [r for r in logs if target(r)]
    if len({r["k"] for r in sub}) != len(sub):
        raise ValueError("Duplicate first attempt")
    # Do not substitute final accounts for unknown first attempts. Record the
    # missing outcomes separately so the planner can test every possible denominator.
    gaps = [r for r in missing if target(r)]
    overloaded = {r["k"] for r in ov}
    diag_coverage = dict(
        total=len(recent),
        observed=len(first),
        fixedTotal=len(sub) + len(gaps),
        fixedObserved=len(sub),
        fixedMissing=stats(gaps),
        fixedMissingOverloads=sum(r["k"] in overloaded for r in gaps),
        lastMissing=fmt(max(r["t"] for r in missing)) if missing else None,
        firstObserved=fmt(min(r["t"] for r in first)) if first else None,
    )
    groups = defaultdict(list)
    for i, m in meta.items():
        groups[m["space"]].append(i)

    def bygroup(ids):
        ids = set(ids)
        h = [r for r in ov if r["a"] in ids]
        selected = [r for r in logs if r["a"] in ids]
        result = dict(
            count=len(ids),
            overloads=len(h),
            uniqueAffected=len({r["k"] for r in h}),
            all=stats(selected),
            fixed=stats([r for r in primary if r["a"] in ids]),
            recent=compare([r for r in sub if r["a"] in ids]),
        )
        if any("member" in x for x in meta.values()):
            cutoff = d["end"] - 86400000
            if cutoff < d["start"]:
                raise ValueError("Include a full day for imported account review")
            day = [r for r in selected if r["t"] >= cutoff]
            hd = [r for r in h if r["t"] >= cutoff]
            fixedday = [r for r in day if target(r)]

            def reasons(items):
                return dict(
                    Counter(
                        (r["cat"] or str(r["status"])) for r in items if not r["ok"] and r["status"] != 499
                    )
                )

            result.update(
                day=stats(day),
                dayFixed=stats(fixedday),
                dayErrors=reasons(day),
                dayFixedErrors=reasons(fixedday),
                dayOverloads=len(hd),
                dayUnique=len({r["k"] for r in hd}),
                lastLog=fmt(max(r["t"] for r in selected)) if selected else None,
                lastHit=fmt(max(r["t"] for r in h)) if h else None,
                lastFixedSuccess=fmt(max((r["t"] for r in fixedday if r["ok"]), default=0))
                if any(r["ok"] for r in fixedday)
                else None,
                members=sum(bool(meta[i]["member"]) for i in ids),
                pausedCount=sum(bool(meta[i]["paused"]) for i in ids),
            )
        return result

    def diagnostics(items):
        returned = [r for r in items if r["ok"] and r["resp"] and r["k"] in byid]
        effort = [r for r in items if r["client"] and r["up"]]
        return dict(
            n=len(items),
            requests=len({r["k"] for r in items}),
            accounts=len({r["a"] for r in items}),
            success=sum(r["ok"] for r in items),
            modelCovered=len(returned),
            differentResponse=sum(r["resp"] != byid[r["k"]]["model"] for r in returned),
            effortCovered=len(effort),
            effortChanged=sum(r["client"] != r["up"] for r in effort),
            first=fmt(min(r["t"] for r in items)) if items else None,
            last=fmt(max(r["t"] for r in items)) if items else None,
            overloadCategories=dict(Counter(r["cat"] for r in items if r["hit"])),
            modes=dict(Counter(str(r["client"]) + "->" + str(r["up"]) for r in items)),
        )

    report = dict(
        periods=periods,
        model=a.model,
        effort=a.effort,
        all=bygroup(meta),
        errors=dict(Counter(r["cat"] for r in logs if not r["ok"])),
        diag=diagnostics(attempts),
        recentDiag=diagnostics([r for r in attempts if r["t"] >= d["since"]]),
        recentLogs=stats(recent),
        coverage=len({r["a"] for r in sub}),
        groups={name: bygroup(ids) for name, ids in groups.items()},
        accounts=[dict(accountId=i, **m, **bygroup([i])) for i, m in meta.items()],
    )
    report["firstAttemptCoverage"] = diag_coverage
    if any("member" in x for x in meta.values()):
        report.update(
            dayStart=fmt(d["end"] - 86400000),
            segments={
                k: bygroup([i for i, v in meta.items() if f(v)])
                for k, f in [
                    ("active", lambda v: v["member"] and not v["paused"]),
                    ("outside", lambda v: not v["member"] and v["plan"] != "API_KEY"),
                    ("regular", lambda v: v["plan"] != "API_KEY"),
                    ("team", lambda v: v["plan"] == "Team"),
                    ("plus", lambda v: v["plan"] == "Plus"),
                ]
            },
        )
    # Compare each workspace against all other members in the same 5-minute strata.
    # This is descriptive. No independent-random-trial or causal claim is made.
    report["windows"] = {}
    for name, ids in groups.items():
        bins = []
        for t in range(d["since"], d["end"], 300000):
            b = [r for r in sub if t <= r["t"] < t + 300000]
            b1 = [r for r in b if r["a"] in ids]
            b2 = [r for r in b if r["a"] not in ids]
            bins.append(
                [fmt(t)[11:16], len(b1), sum(r["hit"] for r in b1), len(b2), sum(r["hit"] for r in b2)]
            )
        report["windows"][name] = bins
    report["request_observed_hit"] = len(
        set(
            r["k"]
            for r in attempts
            if r["hit"] and r["t"] >= d["since"] and r["k"] in byid and target(byid[r["k"]])
        )
    )
    report["full_comparisons"] = {
        k: stats([r for r in primary if r["k"] in active])
        for k, active in [
            ("affected", set(x["k"] for x in ov)),
            ("unaffected", set(byid) - set(x["k"] for x in ov)),
        ]
    }
    if a.out:
        a.out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    if a.html:
        render(report, a)
    # 供离线调度评估直接复用，避免为传递结果额外落盘带邮箱的中间报告。
    return report


def render(d, a):
    """Offline report. The interactive controls only change the local table view."""
    e = html.escape
    fmtpc = lambda x, y: f"{100 * x / y:.1f}%" if y else "—"
    fmtsec = lambda x: f"{x:.2f}" if x is not None else "—"
    short = {"Plus": "Plus 个人空间"}

    def name(x):
        return e(short.get(x, x))

    def cells(vals):
        return "".join("<td>" + str(v) + "</td>" for v in vals)

    s, t, u = d["periods"]
    m = d["diag"]
    totals = d["all"]
    recent = totals["recent"]
    fixed = totals["fixed"]
    g = sorted(d["groups"], key=lambda k: -d["groups"][k]["recent"]["n"])
    data = sorted(d["accounts"], key=lambda r: (g.index(r["space"]), -r["recent"]["n"], -r["fixed"]["n"]))

    def recent_cells(v):
        q = v["recent"]
        final = q["after"]
        n = q["n"]
        return cells(
            [
                n,
                q["hit"] if n else "—",
                "<b>" + fmtpc(q["hit"], n) + "</b>",
                q["recover"] if q["hit"] else "—",
                final["success"] if n else "—",
                final["failed"] if n else "—",
                final["cancel"] if n else "—",
                fmtsec(final["totalMedian"]),
            ]
        )

    def full_cells(v):
        z = v["fixed"]
        return cells(
            [
                z["n"],
                z["success"],
                z["failed"],
                z["cancel"],
                "<b>" + fmtpc(z["failed"], z["n"]) + "</b>",
                fmtsec(z["totalMedian"]),
                v["overloads"],
            ]
        )

    def table(view):
        isnew = view == "recent"
        fields = (
            [
                "首发请求",
                "首次满载",
                "首次满载率",
                "满载后成功",
                "最终成功",
                "最终失败",
                "客户端取消",
                "耗时中位数（秒）",
            ]
            if isnew
            else [
                "归属请求",
                "成功",
                "失败",
                "客户端取消",
                "失败占比",
                "耗时中位数（秒）",
                "全模型满载次数",
            ]
        )
        cellsfor = recent_cells if isnew else full_cells

        def header(first):
            return (
                "<thead><tr><th>"
                + first
                + "</th>"
                + "".join(f"<th>{v}</th>" for v in fields)
                + "</tr></thead>"
            )

        summary = "".join(
            "<tr><td>"
            + name(k)
            + f" <small>（{d['groups'][k]['count']} 个）</small></td>"
            + cellsfor(d["groups"][k])
            + "</tr>"
            for k in g
        )
        summary += '<tr class="sum"><td>合计</td>' + cellsfor(totals) + "</tr>"
        accounts = "".join(
            f'<tr data-space="{g.index(r["space"])}"><td><strong>{e(r["email"])}</strong><small>{name(r["space"])}</small></td>'
            + cellsfor(r)
            + "</tr>"
            for r in data
        )
        blurb = (
            f"{t} 至 {u}。按每个请求的首发账号归组，跟踪重试后的最终结果。{d['coverage']} 个账号有首发记录；其余账号用横线标出，不能据此判为稳定。"
            if isnew
            else f"{s} 至 {u}。按最终请求日志中的账号计数。不同账号接入时间、流量和任务不同。最后一列单独统计所有模型的满载尝试，不能除以归属请求数。"
        )
        return f'<section id="{view}" class="view"><p>{blurb}</p><div class="scroll"><table>{header("空间及当前账号数")}<tbody>{summary}</tbody></table></div><h2>账号明细</h2><div class="scroll details"><table>{header("账号及所属空间")}<tbody>{accounts}</tbody></table></div></section>'

    options = "".join(f'<option value="{i}">{name(k)}</option>' for i, k in enumerate(g))
    page = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Codex API 服务可靠性与模型核对</title>
<style>
*{box-sizing:border-box}body{background:#f5f7fa;color:#203545;margin:0;font:15px/1.65 "Microsoft YaHei",system-ui,sans-serif}
main{max-width:1240px;margin:auto;padding:32px 26px 48px}h1{font-size:clamp(23px,3vw,32px);letter-spacing:-.6px;margin:4px 0 8px}h2{font-size:19px;margin:24px 0 10px}
header{padding-bottom:16px;border-bottom:2px solid #11665f}p{margin:8px 0 14px;color:#486074}b{color:#174c5a}small{color:#536e7f;font-size:12px;font-weight:400}
strong+small{display:block}strong{font-weight:550}nav{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:16px}button,select,input{font:inherit;font-size:14px;background:white;border:1px solid #b4c3d0;padding:7px 12px;border-radius:6px;color:#254659}
button{cursor:pointer}button.active{color:white;background:#155f60;border-color:#155f60}select{max-width:100%}input{min-width:180px;max-width:100%}nav label{font-size:14px}nav span{flex:1}
.scroll{overflow:auto;border:1px solid #dae3ea;border-radius:8px;background:#fff}.details{max-height:635px}table{width:100%;border-collapse:separate;border-spacing:0;white-space:nowrap;font-size:14px;font-variant-numeric:tabular-nums}
td,th{padding:10px 12px;text-align:right;border-bottom:1px solid #e1e8ee}td:first-child,th:first-child{text-align:left;position:sticky;left:0;background:#fff;z-index:1}
th,th:first-child{position:sticky;top:0;color:#304c60;background:#e2ebf2;font-weight:600;font-size:13px;z-index:2}th:first-child{z-index:3}
tbody tr:nth-child(even) td{background:#f8fafc}tbody tr:hover td{background:#edf6f6}tr.sum td,tr.sum:nth-child(even) td{background:#dcefe9;font-weight:600}tr:last-child td{border-bottom:0}
details{margin-top:17px;background:white;border:1px solid #dce5eb;border-radius:8px;padding:12px 16px}summary{font-weight:600;cursor:pointer}li{margin:6px 0}a{color:#00645d}footer{font-size:13px;color:#52677c;margin-top:22px}
@media(max-width:700px){main{padding:18px 12px}td,th{padding:8px 9px}.details td:first-child{max-width:180px;white-space:normal;overflow-wrap:anywhere}nav span{display:none}}
@media print{main{padding:0;max-width:none}nav{display:none}.details,.scroll{max-height:none;overflow:visible}table{font-size:8pt}td,th{padding:3px;font-size:8pt}tr{break-inside:avoid}body{background:white}@page{size:landscape;margin:9mm}}
</style><main>"""
    page += f"""<header><small>COCKPIT　 /　{u[:10]}　北京时间</small><h1>Codex API 服务可靠性与模型核对</h1>
    <div>本次核对覆盖 <b>{totals["count"]} 个当前账号</b>。全期 {totals["all"]["modelKnown"]:,} 条可比日志中，请求和上游模型名称有 <b>{totals["all"]["different"]} 条不一致</b>。日志没有答案评分，无法凭满载记录判定推理能力下降。</div></header>
    <h2>同模型、同推理档位的请求表现</h2><p>固定为 <b>{e(a.model)} / {e(a.effort)}</b>，按请求编号去重。失败与客户端取消分列，耗时仅统计成功请求。切换视图可查看各账号在不同时间段的表现。</p>
    <nav><button id="brec" class="active" onclick="showView(true)">最近时段 · 首发账号</button><button id="ball" onclick="showView(false)">全期 · 最终归属账号</button><span></span><label for="space">筛选明细</label><select id="space"><option value="">全部空间</option>{options}</select><input id="needle" type="search" placeholder="搜索账号邮箱" aria-label="搜索账号邮箱"><small id="count"></small></nav>"""
    page += table("recent") + table("full").replace('id="full"', 'id="full" hidden')
    page += f"""<details open><summary>怎样读这些数据</summary><p>最近时段共 {recent["n"]} 个同模型、同档位请求，其中 {recent["hit"]} 个首次尝试被 Cockpit 记为满载，{recent["recover"]} 个在重试后成功，{recent["hitFinal"]["failed"]} 个最终失败，{recent["hitCancel"]} 个被取消。首次满载且最终成功的请求耗时中位数为 {fmtsec(recent["hitFinal"]["totalMedian"])} 秒，首次未满载且成功的请求为 {fmtsec(recent["clearFinal"]["totalMedian"])} 秒。</p>
    <p>满载按 Cockpit 的满载表认定，其中包括部分上游错误。首次满载率为首次满载请求数除以首发请求数。全期失败占比为最终失败数除以归属请求数，分母保留客户端取消。重试可能由其他账号完成，两个视图的归属不同。</p>
    <p>近期诊断明细覆盖 {m["accounts"]} 个账号、{m["requests"]:,} 个请求。能读取返回模型名的 {m["modelCovered"]:,} 条成功记录中，{m["differentResponse"]} 条与请求不符。可比较推理档位的 {m["effortCovered"]:,} 次尝试中，{m["effortChanged"]} 次不一致。记录仅能核对可见字段，不能验证服务端内部执行过程。</p></details>"""
    page += """<details><summary>如何区分服务拥塞和回答质量变化</summary>
    <ol><li>先固定客户端、模型、推理档位、工具权限和上下文，分别统计首发满载率、最终失败占比及成功耗时。避免在多个环节同时大量重试。</li>
    <li>选取至少 20 道有确定答案的常用任务，如能运行单元测试的代码题、能复算的数值题和有逐项要求的表格处理题。两组使用相同题目，先随机交错做一轮，分歧题换时段各复查两次。评分时隐藏组名，使用自动测试或事先写好的评分标准。</li>
    <li>分别计算成功返回后的答对率和全部任务的完成率。前者稳定、后者下降时，先排查服务可用性。若相同条件下正确率反复下降，保留脱敏样例、时间、请求编号和测试结果，提交支持渠道。</li></ol></details>
    <footer>数据来自本机 Cockpit 的 API 服务成员、请求日志、满载记录和尝试诊断。统计时间按日志落库记录的时间字段划分，截止时间不含末端时点。此页为离线快照，筛选只影响账号明细。</footer>
    </main><script>
    function showView(recent){document.getElementById('recent').hidden=!recent;document.getElementById('full').hidden=recent; document.getElementById('brec').classList.toggle('active',recent);document.getElementById('ball').classList.toggle('active',!recent);filterRows()}
    function filterRows(){let n=0;const group=document.getElementById('space').value,q=document.getElementById('needle').value.toLowerCase().trim();document.querySelectorAll('tr[data-space]').forEach(row=>{row.hidden=!!((group&&row.dataset.space!==group)||!row.querySelector('strong').textContent.toLowerCase().includes(q));if(!row.hidden&&!row.closest('section').hidden)n++});document.getElementById('count').textContent=n+' 个账号'}
    document.getElementById('space').onchange=filterRows;document.getElementById('needle').oninput=filterRows;filterRows()
    </script></html>"""
    a.html.write_text(page, encoding="utf-8")


def complete_from_earlier(d, source):
    """Reuse local attempt metadata after diagnostic rotation, only with an identical log prefix."""
    prev = json.loads(source.read_text(encoding="utf8"))
    if d["start"] != prev["start"] or prev["end"] > d["end"] or set(d["meta"]) != set(prev["meta"]):
        raise ValueError("Incompatible diagnostic windows or identities")
    if not prev["logs"] or prev["logs"] != d["logs"][: len(prev["logs"])]:
        raise ValueError("Anonymous log keys lack a verified prefix")
    # Only take complete earlier attempts for requests without any retained attempt rows.
    # Never reuse anonymous IDs of unpaired overload rows.
    current = {v["k"] for v in d["attempts"]}
    paired = {v["k"] for v in prev["logs"]}
    add = [
        v for v in prev["attempts"] if v["k"] in paired and v["k"] not in current and v["t"] >= d["since"]
    ]
    d["attempts"] = sorted(add + d["attempts"], key=lambda r: (r["t"], r["k"], r["pos"]))
    d["restored_attempt_count"] = len(add)
    print("Earlier attempt rows restored:", len(add))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--db", type=Path, default=Path.home() / ".cockpit_tools" / "codex_local_access_logs.sqlite"
    )
    p.add_argument("--cli", default="cockpit-cli")
    p.add_argument("--start")
    p.add_argument("--since")
    p.add_argument("--end")
    p.add_argument("--model", default="gpt-6.3-astra")
    p.add_argument("--effort", default="xhigh")
    p.add_argument("--snapshot", type=Path, required=True)
    p.add_argument("--offline", action="store_true")
    p.add_argument(
        "--all-imported",
        action="store_true",
        help="Include saved nonmembers and 24h totals. Separate API_KEY configurations.",
    )
    p.add_argument(
        "--cached-quota", type=Path, help="Optional id-keyed saved quota metadata from Cockpit MCP"
    )
    p.add_argument(
        "--previous-diagnostics",
        type=Path,
        help="Backfill recent attempts from an earlier snapshot only after full prefix verification",
    )
    p.add_argument(
        "--allow-partial-diagnostics",
        action="store_true",
        help="JSON only: keep known first attempts and report missing counts separately. Do not infer missing first accounts.",
    )
    p.add_argument("--out", type=Path)
    p.add_argument("--html", type=Path)
    p.add_argument(
        "--refresh-labels",
        action="store_true",
        help="Resolve legacy team plan aliases against the same account IDs",
    )
    a = p.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    if a.offline:
        d = json.loads(a.snapshot.read_text(encoding="utf8"))
    else:
        d = capture(a)
        with a.snapshot.open("x", encoding="utf8") as f:
            json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
    print([len(d[k]) for k in ("meta", "logs", "ov", "attempts")])
    if a.previous_diagnostics:
        complete_from_earlier(d, a.previous_diagnostics)
    if a.out or a.html:
        analyze(d, a)


if __name__ == "__main__":
    main()
