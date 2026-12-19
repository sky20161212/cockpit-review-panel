"""生成 Cockpit 标签计划。默认只评新增账号，加 --all-members 复核所有在用成员。只读输入，不连接服务。"""

import argparse
from collections import Counter
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

LABELS = {"正常使用", "观察使用", "待评估", "优先复测", "暂缓使用", "需要重新授权"}


def require(check, message):
    if not check:
        raise ValueError(message)


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def mapping(rows, key):
    out = {r[key]: r for r in rows}
    require(len(out) == len(rows), "账号身份重复")
    return out


# Only an explicitly supplied, validated profile changes these defaults.
DEFAULT_CRITERIA = dict(
    shortMin=20, sampleMin=50, normalMax=2, allMax=3, hitMax=5, retestAt=5, holdAt=10, holdHit=20
)


def criteria(values=None):
    v = DEFAULT_CRITERIA.copy() if values is None else values
    require(
        type(v) is dict and set(v) == set(DEFAULT_CRITERIA) and all(type(x) is int for x in v.values()),
        "评级规则字段必须是完整的整数集合",
    )
    require(5 <= v["shortMin"] < v["sampleMin"] <= 1000, "样本门槛需满足 5 ≤ 短期门槛 < 充分样本 ≤ 1000")
    require(
        0 <= v["normalMax"] <= v["allMax"] < v["retestAt"] < v["holdAt"] <= 100,
        "失败率需满足 0 ≤ 同档正常上限 ≤ 全模型正常上限 < 复测线 < 暂缓线 ≤ 100",
    )
    require(0 <= v["hitMax"] < v["holdHit"] <= 100, "首次满载率须满足 0 ≤ 正常上限 < 暂缓线 ≤ 100")
    return dict(v)


def decide(row, policy=None):
    """按风险优先顺序，以整数乘法判断临界值。"""
    day, fixed, recent = row["day"], row["dayFixed"], row["recent"]
    n, f = fixed["n"], fixed["failed"]
    all_n, all_f = day["n"], day["failed"]
    rn, rh, rf = recent["n"], recent["hit"], recent["after"]["failed"]
    for count, failures in ((n, f), (all_n, all_f), (rn, rh), (rn, rf)):
        require(type(count) is int and type(failures) is int and 0 <= failures <= count, "评估计数不合法")
    v = criteria(policy)
    mn = v["shortMin"]
    s = v["sampleMin"]
    if (n >= mn and f >= 3 and f * 100 >= n * v["holdAt"]) or (
        rn >= mn and rh * 100 >= rn * v["holdHit"] and rf >= 3
    ):
        return "暂缓使用", "同档失败率或短时首次满载与失败数达到暂缓线"
    if (
        (n >= mn and f >= 2 and f * 100 >= n * v["retestAt"])
        or (rn >= mn and rf >= 2 and rf * 100 >= rn * v["retestAt"])
        or (all_n >= s and all_f * 100 >= all_n * v["retestAt"])
    ):
        return "优先复测", "24 小时或 5 小时失败率达到复测线"
    if all_n == 0 or n < s:
        return "待评估", "无全模型样本或同档请求不足 " + str(s) + " 次"
    if fixed.get("cancel") == n:
        return "待评估", "24 小时同档请求全部取消，尚无完成样本"
    if (
        f * 100 <= n * v["normalMax"]
        and all_f * 100 <= all_n * v["allMax"]
        and (rn < mn or (rh * 100 <= rn * v["hitMax"] and rf * 100 <= rn * v["normalMax"]))
    ):
        if rn < mn:
            return "正常使用", "24 小时失败率达标，5 小时首发样本不足，未判定首次满载率"
        return "正常使用", "同档样本达标，失败率和首次满载率符合当前规则"
    return "观察使用", "样本充足但表现有波动"


def check_coverage(report, allow_partial, policy=None):
    """Only accept gaps if no possible allocation of missing firsts can change a grade."""
    policy = criteria(policy)
    cov = report.get("firstAttemptCoverage")
    if cov is None:
        require(not allow_partial, "旧报告不含缺口核验数据")
        return
    known = sum(item["recent"]["n"] for item in report["accounts"])
    gaps = cov["fixedMissing"]
    require(
        known == cov["fixedObserved"] == report["all"]["recent"]["n"]
        and known + gaps["n"] == cov["fixedTotal"]
        and 0 <= gaps["n"] <= cov["total"] - cov["observed"]
        and cov["total"] == report["recentLogs"]["n"],
        "首发覆盖统计不一致",
    )
    if not gaps["n"]:
        return
    require(
        allow_partial
        and gaps["failed"] == 0
        and cov["fixedMissingOverloads"] == 0
        and gaps["success"] + gaps["cancel"] == gaps["n"],
        "缺失首发存在失败或满载，无法安全评级",
    )
    for item in report["accounts"]:
        r = item["recent"]
        # Below the short-term sample gate the rule is dormant. At and above the gate, both rates can only fall
        # as the missing, non-failed and non-overloaded requests are assigned.
        minimum = max(policy["shortMin"], r["n"])
        require(
            r["n"] + gaps["n"] < policy["shortMin"]
            or (
                r["hit"] * 100 <= minimum * policy["hitMax"]
                and r["after"]["failed"] * 100 <= minimum * policy["normalMax"]
            ),
            "缺失首发可能改变短期评级，请补充诊断",
        )


def retain_risk(tags, result, row, prior_at):
    """A rolled-off incident alone does not clear a previously flagged account."""
    if not {"暂缓使用", "优先复测"}.intersection(tags) or result[0] in {"暂缓使用", "优先复测"}:
        return result
    require("lastFixedSuccess" in row, "复测恢复需要含同档最近成功时间的报告")
    zone = timezone(timedelta(hours=8))
    previous = datetime.fromisoformat(prior_at)
    if previous.tzinfo is None:
        previous = previous.replace(tzinfo=zone)
    latest = row["lastFixedSuccess"]
    if not latest or datetime.fromisoformat(latest).replace(tzinfo=zone) <= previous:
        return "优先复测", "上轮风险尚无新增同档成功证据"
    return result


def build(args):
    policy = criteria(read(args.criteria) if getattr(args, "criteria", None) else None)
    before, previous, meta, report, pool = map(
        read, (args.before, args.previous, args.meta, args.report, args.pool)
    )
    accounts = mapping(before["accounts"], "id")
    baseline = mapping(previous["accounts"], "id")
    auth = mapping(meta["rows"], "id")
    reports = mapping(report["accounts"], "accountId")
    require(report["model"] == "gpt-6.3-astra" and report["effort"] == "xhigh", "同档评估对象不一致")
    require(
        before["enabled"]
        and before["routingStrategy"] in {"auto", "expiry_soon_first"}
        and pool["enabled"]
        and pool["routingStrategy"] == before["routingStrategy"],
        "原生调度策略未识别或在复核期间改变",
    )
    require(before["order"] == pool["accountIds"], "服务成员或顺序变化")
    require(set(auth) == {i for i, a in accounts.items() if a["plan"] != "API_KEY"}, "授权元数据范围不一致")
    require(set(reports) == {a["memberId"] or i for i, a in accounts.items()}, "报告账号范围不一致")
    new_ids = set(accounts) - set(baseline)
    full = getattr(args, "all_members", False)
    if full:
        start, since, end = map(datetime.fromisoformat, report["periods"])
        check_coverage(report, getattr(args, "allow_verified_gaps", False), policy)
        require(
            end - start == timedelta(hours=24) and end - since == timedelta(hours=5),
            "全量复核需要完整的24小时和近5小时窗口",
        )
        require(
            {a["memberId"] for a in accounts.values() if a["memberId"]} == set(before["order"]),
            "服务成员映射与快照不一致",
        )
    rows, audit = [], []
    final_tags = {}
    for i, account in accounts.items():
        if account["plan"] == "API_KEY":
            final_tags[i] = account["tags"]
            continue
        source = auth[i]
        require(
            source["tags"] == account["tags"] and type(source["requires_reauth"]) is bool,
            "标签或授权快照格式不一致",
        )
        if source["requires_reauth"]:
            label, reason = "需要重新授权", "Cockpit requires_reauth 明确为 true"
        elif any(t in ("需要重新授权", "需要重新导入") for t in source["tags"]):
            # 授权恢复必须由专用清理程序先核实，普通分级不移除授权标签。
            final_tags[i] = account["tags"]
            continue
        elif (full or i in new_ids) and account["memberId"] and not account["paused"]:
            label, reason = decide(reports[account["memberId"]], policy)
            if full and {"暂缓使用", "优先复测"}.intersection(source["tags"]):
                label, reason = retain_risk(
                    source["tags"], (label, reason), reports[account["memberId"]], previous["at"]
                )
        elif i in new_ids or (full and not LABELS.intersection(source["tags"])):
            label, reason = "待评估", "当前不在服务或已暂停，缺少既定评估条件"
        elif full and len(LABELS.intersection(source["tags"])) == 1:
            label, reason = next(iter(LABELS.intersection(source["tags"]))), "池外或暂停，保留既有评级"
            final_tags[i] = account["tags"]
            audit.append(
                dict(
                    accountId=i,
                    new=i in new_ids,
                    member=bool(account["memberId"]),
                    label=label,
                    reason=reason,
                    changed=False,
                    dayFixed=reports[account["memberId"] or i]["dayFixed"],
                    recent=reports[account["memberId"] or i]["recent"],
                )
            )
            continue
        else:
            final_tags[i] = account["tags"]
            continue
        after = [tag for tag in source["tags"] if tag not in LABELS] + [label]
        require(len(after) <= 10, "标签数量超过上限")
        final_tags[i] = after
        changed = after != source["tags"]
        audit.append(
            dict(
                accountId=i,
                new=i in new_ids,
                member=bool(account["memberId"]),
                label=label,
                reason=reason,
                changed=changed,
                dayFixed=reports[account["memberId"] or i]["dayFixed"],
                recent=reports[account["memberId"] or i]["recent"],
            )
        )
        if changed:
            rows.append(
                dict(row=len(rows) + 1, accountId=i, label=label, before=source["tags"], after=after)
            )
    if not full:
        require(rows, "无需修改标签")
    plan = dict(version=2, snapshotPool=pool, rows=rows)
    summary = dict(
        criteria=policy,
        scope="全量在用成员" if full else "新增成员",
        reviewed=len(audit),
        imported=len(accounts),
        members=len(before["order"]),
        newImported=len(new_ids),
        newMembers=sum(bool(accounts[i]["memberId"]) for i in new_ids),
        reauth=sum(a["requires_reauth"] for a in auth.values()),
        reauthInPool=sum(auth[i]["requires_reauth"] and bool(accounts[i]["memberId"]) for i in auth),
        changed=len(rows),
        newLabels=dict(Counter(a["label"] for a in audit if a["new"])),
        expectedLabels=dict(Counter(t for tags in final_tags.values() for t in tags if t in LABELS)),
        periods=report["periods"],
        sourceFiles={
            name: hashlib.sha256(path.read_bytes()).hexdigest()
            for name, path in (
                ("before", args.before),
                ("previous", args.previous),
                ("meta", args.meta),
                ("report", args.report),
                ("pool", args.pool),
            )
        },
    )
    for path, value in ((args.out, plan), (args.audit, dict(summary=summary, decisions=audit))):
        with path.open("x", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=2)
            f.write("\n")
    summary["planSha256"] = hashlib.sha256(args.out.read_bytes()).hexdigest()
    print(json.dumps(summary, ensure_ascii=False))


def selftest():
    def row(n=100, f=0, an=100, af=0, rn=100, rh=0, rf=0):
        return dict(
            day=dict(n=an, failed=af),
            dayFixed=dict(n=n, failed=f),
            recent=dict(n=rn, hit=rh, after=dict(failed=rf)),
        )

    tests = [
        (row(n=20, f=3), "暂缓使用"),
        (row(rn=20, rh=4, rf=3), "暂缓使用"),
        (row(n=40, f=2), "优先复测"),
        (row(rn=40, rf=2), "优先复测"),
        (row(an=100, af=5), "优先复测"),
        (row(n=0, an=0, rn=0), "待评估"),
        (row(n=49), "待评估"),
        (row(n=50, f=1, an=100, af=3, rn=100, rh=5, rf=2), "正常使用"),
        (row(n=100, f=3), "观察使用"),
        (row(rn=100, rh=6), "观察使用"),
        (row(rn=19, rh=10, rf=0), "正常使用"),
    ]
    for data, expected in tests:
        require(decide(data)[0] == expected, "阈值测试失败")
    cancelled = row(n=50, an=50, rn=0)
    cancelled["dayFixed"]["cancel"] = cancelled["day"]["cancel"] = 50
    require(decide(cancelled)[0] == "待评估", "全部取消不应评为正常")
    require("未判定" in decide(row(rn=19, rh=10))[1], "短窗未达标时应说明依据")
    try:
        decide(row(n=3, f=4))
    except ValueError:
        pass
    else:
        raise AssertionError("未拒绝无效分母")
    base = "2026-12-17T19:41:02+08:00"
    for ts, expected in [
        (None, "优先复测"),
        ("2026-12-17 19:41:02", "优先复测"),
        ("2026-12-17 19:41:03", "正常使用"),
    ]:
        require(
            retain_risk(["优先复测"], ("正常使用", ""), {"lastFixedSuccess": ts}, base)[0] == expected,
            "恢复核验失败",
        )
    for n, failed, hit, fail_gap, hit_gap, allowed in [
        (50, 1, 0, 0, 0, True),
        (49, 1, 0, 0, 0, False),
        (19, 0, 2, 0, 0, False),
        (20, 0, 1, 0, 0, True),
        (50, 0, 0, 1, 0, False),
        (50, 0, 0, 0, 1, False),
    ]:
        data = row(rn=n, rh=hit, rf=failed)
        report = dict(
            accounts=[data],
            all=data,
            recentLogs=dict(n=n + 10),
            firstAttemptCoverage=dict(
                fixedObserved=n,
                fixedTotal=n + 10,
                total=n + 10,
                observed=n,
                fixedMissingOverloads=hit_gap,
                fixedMissing=dict(n=10, failed=fail_gap, success=10 - fail_gap, cancel=0),
            ),
        )
        try:
            check_coverage(report, True)
        except ValueError:
            require(not allowed, "错误拒绝可判定的首发缺口")
        else:
            require(allowed, "未拒绝可能改变评级的首发缺口")
    print(json.dumps({"通过": len(tests) + 10, "总数": len(tests) + 10}, ensure_ascii=False))


def main():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("--self-test", action="store_true")
    p.add_argument("--criteria", type=Path, help="可选，使用经过边界验证的本机面板规则 JSON")
    p.add_argument(
        "--all-members",
        action="store_true",
        help="按原阈值复核全部在用成员，保留池外既有评级和未核实的授权标签",
    )
    p.add_argument(
        "--allow-verified-gaps",
        action="store_true",
        help="仅在缺失首发的任意归属均不改变短期分级时允许部分诊断",
    )
    for name in ("before", "previous", "meta", "report", "pool", "out", "audit"):
        p.add_argument("--" + name, type=Path)
    args = p.parse_args()
    if args.self_test:
        selftest()
    else:
        require(not args.allow_verified_gaps or args.all_members, "首发缺口核验仅适用全量复核")
        require(
            all(getattr(args, n) for n in ("before", "previous", "meta", "report", "pool", "out", "audit")),
            "缺少计划输入或输出路径",
        )
        build(args)


if __name__ == "__main__":
    main()
