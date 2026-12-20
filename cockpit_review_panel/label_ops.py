"""本地面板标签操作。调用方持有跨窗口排他锁，所有账号写入均由原生适配器核验。"""

import copy
import re
import tempfile
import time
from pathlib import Path


REAUTH = "需要重新授权"
PROTECTED = {REAUTH, "需要重新导入"}
MANAGED = {"正常使用", "观察使用", "待评估", "优先复测", "暂缓使用", REAUTH}
VISIBLE = MANAGED | PROTECTED
READY = "可回滚"


def _original_label(row):
    """原生后端只能生成“原顺序自定义标签 + 一个管理标签”的目标。"""
    before, after = row["before"], row["after"]
    if PROTECTED.intersection(after) or PROTECTED.intersection(before):
        return None, "保留授权保护标签"
    labels = [t for t in before if t in MANAGED]
    if len(labels) != 1 or [t for t in after if t not in MANAGED] + labels != before:
        return None, "原生接口无法完整还原原标签"
    return labels[0], READY


def _display(ctx, rows):
    return [
        dict(
            key=ctx["code"](r["accountId"]),
            before=[t for t in r["before"] if t in VISIBLE],
            after=[t for t in r["after"] if t in VISIBLE],
            rollbackStatus=_original_label(r)[1],
        )
        for r in rows
    ]


def _validate_plan(ctx, folder, panel, before):
    need = ctx["need"]
    path = folder / "plan.json"
    need(ctx["digest"](path) == panel["planSha"], "原预览摘要变化，请重新评估。")
    plan = ctx["read"](path)
    need(plan["version"] == 2 and isinstance(plan["snapshotPool"], dict), "原生服务快照缺失。")
    accounts = {a["id"]: a for a in before["accounts"]}
    panel_rows = {r["key"]: r for r in panel["rows"]}
    need(
        len(accounts) == len(before["accounts"]) and len(panel_rows) == len(panel["rows"]),
        "账号或匿名编号重复。",
    )
    rows = {}
    for index, r in enumerate(plan["rows"], 1):
        ident = r["accountId"]
        key = ctx["code"](ident)
        a, shown = accounts.get(ident), panel_rows.get(key)
        need(
            key not in rows
            and a
            and a["plan"] != "API_KEY"
            and shown
            and shown["change"] is True
            and r["row"] == index
            and r["label"] == shown["suggest"]
            and r["label"] in MANAGED
            and a["tags"] == r["before"]
            and r["before"] != r["after"],
            "原计划与逐户预览不一致。",
        )
        need(
            [t for t in r["before"] if t not in MANAGED] + [r["label"]] == r["after"]
            and PROTECTED.intersection(r["before"]) <= set(r["after"]),
            "标签计划改变了自定义或授权保护标签。",
        )
        rows[key] = r
    need(rows.keys() == {k for k, v in panel_rows.items() if v["change"]}, "变更名单与预览不一致。")
    return plan, rows


def _receipt(ctx, plan_path, plan_sha, count, apply=False):
    """仅保留原生回执中的计数，避免把未来后端新增的字段透传到界面。"""
    result = ctx["tagcheck"](plan_path, plan_sha, count if apply else 0)
    action = "apply" if apply else "verify"
    messages = result.get("messages") or []
    start = re.fullmatch(r"名册 (\d+)，已符合 (\d+)，待补 (\d+)。", messages[0]) if messages else None
    end = re.fullmatch(r"此次变更 (\d+)，未处理 (\d+)。", messages[-1]) if messages else None
    ctx["need"](
        result.get("ok") is True
        and result.get("action") == action
        and start
        and end
        and tuple(map(int, start.groups())) == (count, 0, count)
        and tuple(map(int, end.groups())) == ((count, 0) if apply else (0, count)),
        "原生标签操作回执与核准条数不一致。",
    )
    return dict(action=action, verified=count, changed=int(end[1]), pending=int(end[2]))


def _subplan(ctx, path, pool, rows):
    ctx["write"](
        path, dict(version=2, snapshotPool=pool, rows=[dict(row, row=n) for n, row in enumerate(rows, 1)])
    )
    return ctx["digest"](path)


def _verify_after(ctx, before, rows, pool):
    expected = copy.deepcopy(before)
    target = {r["accountId"]: r["after"] for r in rows}
    for a in expected["accounts"]:
        if a["id"] in target:
            a["tags"] = target[a["id"]]
    after = ctx["roster"]()
    ctx["need"](
        ctx["same"](expected, after) and ctx["meta"]("read-pool") == pool, "标签或成员配置回读不一致。"
    )
    return after


def _fresh(ctx, panel):
    ctx["need"](0 <= time.time() - panel["epoch"] <= 900, "预览已超过 15 分钟或时间无效，请重新评估。")


def _now(ctx):
    return ctx["clock"](time.time())


def _assert_live_authorization(ctx, panel, before):
    """Fail closed if a login, recovery or tag edit raced the current review."""
    members = {a["id"]: a for a in before["accounts"] if a["plan"] != "API_KEY"}
    expected = {r["key"]: r for r in panel["rows"]}
    with tempfile.TemporaryDirectory(dir=ctx["HOME"], prefix="tag-status-") as tmp:
        file = Path(tmp) / "ids.json"
        ctx["write"](file, list(members))
        current = ctx["meta"]("read-meta", file)["rows"]
    ok = len(current) == len(members) == len(expected) and {v["id"] for v in current} == members.keys()
    ctx["need"](ok, "授权名单与本次评估不一致，已停止同步。")
    for entry in current:
        row = expected.get(ctx["code"](entry["id"]))
        ctx["need"](
            row
            and type(entry.get("requires_reauth")) is bool
            and entry["requires_reauth"] is row["auth"]
            and entry["tags"] == members[entry["id"]]["tags"],
            "授权状态或原标签已变化，已停止同步。请重新评估。",
        )
        if row["change"]:
            ctx["need"](
                (row["suggest"] == REAUTH) is row["auth"], "重新授权标记与当前授权证据不符，已停止同步。"
            )


def sync_all(ctx, panel, origin, progress):
    """Consume just the fresh plan returned by collect, once. The caller holds the panel lock."""
    need = ctx["need"]
    need(
        origin in ("manual", "scheduled")
        and panel.get("version") == 2
        and panel.get("id") == ctx["choose"]().name
        and panel.get("criteria") == ctx["criteria_now"](),
        "本轮评估或规则已变化，未同步标签。",
    )
    if panel.get("locked"):
        # A locked plan is an assessment verification failure, not a generic
        # backend failure. Keep anonymous coverage counts for the scheduler/UI.
        diag = panel.get("diag") if isinstance(panel.get("diag"), dict) else {}
        stats = {
            key: diag[key]
            for key in ("fixedObserved", "fixedTotal")
            if type(diag.get(key)) is int and diag[key] >= 0
        }
        raise ctx["Problem"](
            "标签预检未通过，已保存本轮评估，未自动更新标签。",
            "verification_failed",
            stage="assessment",
            stats=stats,
        )
    selected = [r for r in panel["rows"] if r["change"]]
    if not selected:
        need(
            not any(r["auth"] and REAUTH not in r["tag"].split("、") for r in panel["rows"]),
            "授权标记与当前计划未对齐，请重新评估。",
        )
        return 0
    need(
        panel.get("canApply") is True and all(r["suggest"] in MANAGED for r in selected),
        "本轮没有有效的同步预览，未更新标签。",
    )
    args = dict(
        confirm="apply-reviewed-labels",
        id=panel["id"],
        count=len(selected),
        sha=panel["planSha"],
        keys=[r["key"] for r in selected],
    )
    apply_selected(ctx, args, progress, origin=origin)
    return len(selected)


def apply_selected(ctx, args, progress, origin="selected"):
    ctx["require_write"]()
    need, read, write = ctx["need"], ctx["read"], ctx["write"]
    folder = ctx["choose"]()
    panel = read(folder / "panel.json")
    intent = folder / "write-intent.json"
    need(
        args.get("confirm") == "apply-reviewed-labels"
        and folder.name == args.get("id") == panel["id"]
        and panel["canApply"]
        and not intent.exists(),
        "仅最新、未执行、已确认的预览可提交。",
    )
    _fresh(ctx, panel)
    count, keys = args.get("count"), args.get("keys")
    need(
        args.get("sha") == panel["planSha"]
        and type(count) is int
        and count > 0
        and isinstance(keys, list)
        and len(keys) == count
        and all(isinstance(k, str) and re.fullmatch("[0-9a-f]{14}", k) for k in keys)
        and len(set(keys)) == count,
        "勾选编号、条数或摘要不符。",
    )
    before = read(folder / "before.json")
    plan, rows = _validate_plan(ctx, folder, panel, before)
    selected = set(keys)
    need(selected <= rows.keys(), "勾选项混入了原预览之外的账号。")
    selected_rows = [r for k, r in rows.items() if k in selected]
    pool = plan["snapshotPool"]
    need(
        ctx["same"](before, ctx["roster"]()) and ctx["meta"]("read-pool") == pool,
        "成员、配置或标签已发生变化。请重新评估。",
    )
    progress("正在核验勾选账号的原生标签计划")
    with tempfile.TemporaryDirectory(dir=ctx["HOME"], prefix="review-tags-") as tmp:
        path = Path(tmp) / "selected.json"
        sha = _subplan(ctx, path, pool, selected_rows)
        verified = _receipt(ctx, path, sha, count)
        _assert_live_authorization(ctx, panel, before)
        _fresh(ctx, panel)
        write(
            intent,
            dict(
                version=2,
                at=_now(ctx),
                origin=origin,
                count=count,
                sha=panel["planSha"],
                selectedSha=sha,
                beforeSha=ctx["digest"](folder / "before.json"),
                rows=_display(ctx, selected_rows),
                verify=verified,
            ),
        )
        readback_verified = False
        try:
            receipt = _receipt(ctx, path, sha, count, apply=True)
            after = _verify_after(ctx, before, selected_rows, pool)
            readback_verified = True
            write(ctx["HOME"] / "baseline.json", after)
            write(
                folder / "applied.json",
                dict(
                    version=2,
                    at=_now(ctx),
                    count=count,
                    sha=sha,
                    intentSha=ctx["digest"](intent),
                    receipt=receipt,
                ),
            )
        except Exception as exc:
            raise ctx["Problem"](
                "标签已回读核验，但保存回执失败。" if readback_verified else
                "写入未完整核验，可能已有部分标签更新。请重新评估核对，切勿直接重试。",
                "receipt_failed" if readback_verified else "write_pending",
                stage="receipt" if readback_verified else "labels",
                stats={"synced": count, "labelsPending": 0} if readback_verified else {"labelsPending": count},
            ) from exc
    return f"已写入并回读核对 {count} 个勾选账号。"


def _entry(ctx, folder):
    read, digest = ctx["read"], ctx["digest"]
    intent = folder / "write-intent.json"
    if not intent.exists():
        return None
    item = read(intent)
    entry = dict(
        id=folder.name,
        at=item.get("at"),
        count=item["count"],
        sha="",
        canRollback=False,
        rollbackCount=0,
        status="待核查",
        message="写入缺少完整回读回执。",
        rows=[],
    )
    applied = folder / "applied.json"
    if item.get("version") != 2:
        if applied.exists():
            entry.update(status="旧版已写入", message="旧版回执仅记录批次条数。")
        return entry
    rows = item["rows"]
    if (
        not isinstance(rows, list)
        or len(rows) != entry["count"]
        or not all(
            isinstance(r, dict)
            and isinstance(r.get("key"), str)
            and re.fullmatch("[0-9a-f]{14}", r["key"])
            and all(
                isinstance(r.get(k), list) and all(isinstance(t, str) and t in VISIBLE for t in r[k])
                for k in ("before", "after")
            )
            and r.get("rollbackStatus") in (READY, "保留授权保护标签", "原生接口无法完整还原原标签")
            for r in rows
        )
        or len({r["key"] for r in rows}) != len(rows)
    ):
        entry["message"] = "写入记录中的逐户清单无法核验。"
        return entry
    entry["rows"] = [
        dict(key=r["key"], before=r["before"], after=r["after"], rollbackStatus="待核查") for r in rows
    ]
    if not applied.exists():
        return entry
    applied_data = read(applied)
    expected = dict(action="apply", verified=entry["count"], changed=entry["count"], pending=0)
    if (
        applied_data.get("version") != 2
        or applied_data.get("intentSha") != digest(intent)
        or applied_data.get("sha") != item.get("selectedSha")
        or applied_data.get("count") != entry["count"]
        or applied_data.get("receipt") != expected
    ):
        return entry
    for shown, r in zip(entry["rows"], rows):
        shown["rollbackStatus"] = r["rollbackStatus"]
    source = {"manual": "评估并同步", "scheduled": "定时同步"}.get(item.get("origin"), "勾选更新")
    entry.update(sha=digest(applied), status="已写入", message=source + " · 已按原生回执逐户核对。")
    entry["origin"] = source
    entry["receipt"] = expected
    undo = folder / "rollback-intent.json"
    if not undo.exists():
        entry["rollbackCount"] = sum(r["rollbackStatus"] == READY for r in entry["rows"])
        entry["canRollback"] = entry["rollbackCount"] > 0
        return entry
    done = folder / "rolled-back.json"
    entry.update(status="待核查", message="回滚缺少完整回读回执。")
    for row in entry["rows"]:
        row["rollbackStatus"] = "待核查"
    if done.exists():
        result = read(done)
        if result.get("intentSha") == digest(undo) and read(undo).get("appliedSha") == entry["sha"]:
            entry.update(status=result["status"], message=result["message"])
            for row in entry["rows"]:
                row["rollbackStatus"] = result["outcomes"][row["key"]]
            entry["rollbackReceipt"] = result["receipt"]
    return entry


def journal(ctx):
    """按评估时间倒序返回匿名写入回执，包括中断批次及 V1 回执。"""
    entries = []
    for folder in ctx["history"]():
        try:
            entry = _entry(ctx, folder)
        except (KeyError, TypeError, ValueError, OSError):
            entry = dict(
                id=folder.name,
                at="",
                count=0,
                sha="",
                canRollback=False,
                rollbackCount=0,
                status="待核查",
                message="写入记录无法核验。",
                rows=[],
            )
        if entry is not None:
            entries.append(entry)
    return entries


def _without_tags(snapshot):
    result = dict(snapshot)
    result["accounts"] = [{k: v for k, v in a.items() if k != "tags"} for a in snapshot["accounts"]]
    return result


def rollback(ctx, args, progress):
    ctx["require_write"]()
    need, read, write = ctx["need"], ctx["read"], ctx["write"]
    ident = args.get("id")
    need(isinstance(ident, str) and re.fullmatch(r"\d{8}-\d{6}-\d{6}", ident), "回执编号无效。")
    folder = ctx["choose"](ident)
    entry = _entry(ctx, folder)
    need(
        entry
        and entry["canRollback"]
        and args.get("confirm") == "rollback-reviewed-labels"
        and args.get("sha") == entry["sha"]
        and type(args.get("count")) is int
        and args["count"] == entry["rollbackCount"],
        "回滚确认、回执摘要或条数无效，或该批次已使用。",
    )
    intent = read(folder / "write-intent.json")
    panel = read(folder / "panel.json")
    need(
        intent["sha"] == panel["planSha"] and ctx["digest"](folder / "before.json") == intent["beforeSha"],
        "原始成员快照或计划摘要变化。",
    )
    before = read(folder / "before.json")
    plan, original = _validate_plan(ctx, folder, panel, before)
    keys = [r["key"] for r in entry["rows"]]
    need(
        len(set(keys)) == len(keys) == entry["count"] and set(keys) <= original.keys(), "原始勾选名单不符。"
    )
    source_rows = [original[k] for k in keys]
    pool = plan["snapshotPool"]
    progress("核验原服务配置、逐户标签和实时授权保护")
    current = ctx["roster"]()
    need(
        ctx["same"](_without_tags(before), _without_tags(current)) and ctx["meta"]("read-pool") == pool,
        "服务成员或配置已变化，无法回滚本批次。",
    )
    current_tags = {a["id"]: a["tags"] for a in current["accounts"]}
    with tempfile.TemporaryDirectory(dir=ctx["HOME"], prefix="review-rollback-") as tmp:
        path = Path(tmp) / "plan.json"
        need(
            _subplan(ctx, path, pool, source_rows) == intent["selectedSha"]
            and _display(ctx, source_rows) == entry["rows"],
            "逐户回执与原始勾选计划不符。",
        )
        ids_path = Path(tmp) / "ids.json"
        ids = [r["accountId"] for r in source_rows]
        write(ids_path, ids)
        meta = ctx["meta"]("read-meta", ids_path)["rows"]
        auth = {a["id"]: a for a in meta}
        need(len(auth) == len(meta) and set(auth) == set(ids), "实时授权核验范围变化。")
        undo_rows, outcomes = [], {}
        for key, row in zip(keys, source_rows):
            account = row["accountId"]
            a = auth[account]
            need(
                type(a.get("requires_reauth")) is bool and a["tags"] == current_tags[account],
                "实时标签或授权快照变化。",
            )
            label, reason = _original_label(row)
            if PROTECTED.intersection(a["tags"]) or a["requires_reauth"]:
                reason = "保留授权保护标签或实时授权状态"
            elif a["tags"] != row["after"]:
                reason = "当前标签与写入后快照不符"
            if reason == READY:
                undo_rows.append(
                    dict(accountId=account, before=row["after"], after=row["before"], label=label)
                )
            outcomes[key] = reason
        count = len(undo_rows)
        sha = _subplan(ctx, path, pool, undo_rows) if count else ""
        verified = _receipt(ctx, path, sha, count) if count else None
        undo = folder / "rollback-intent.json"
        write(
            undo,
            dict(
                at=_now(ctx),
                count=count,
                sha=sha,
                appliedSha=entry["sha"],
                verify=verified,
                outcomes=outcomes,
            ),
        )
        try:
            receipt = _receipt(ctx, path, sha, count, apply=True) if count else None
            if count:
                after = _verify_after(ctx, current, undo_rows, pool)
                write(ctx["HOME"] / "baseline.json", after)
            for key in keys:
                if outcomes[key] == READY:
                    outcomes[key] = "已回滚"
            skipped = len(keys) - count
            message = f"已回滚 {count} 个账号，跳过 {skipped} 个账号。"
            status = "已跳过" if not count else "部分回滚" if skipped else "已回滚"
            write(
                folder / "rolled-back.json",
                dict(
                    at=_now(ctx),
                    intentSha=ctx["digest"](undo),
                    receipt=receipt,
                    status=status,
                    message=message,
                    outcomes=outcomes,
                ),
            )
        except Exception as exc:
            raise ctx["Problem"](
                "回滚未完整核验，可能已有部分标签恢复。请重新评估核对，切勿直接重试。"
            ) from exc
    return message
