# -*- coding: utf-8 -*-
# clear-cockpit-reauth-tags - 只检测指定重授权标签下的账号，依据原生授权恢复证据移除该标签；默认预览，--apply执行，保留其他标签及API设置，不启动定时任务。
# 用法: python clear-cockpit-reauth-tags.py --help
import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import hashlib
import json
import math
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import time
import uuid

HERE = Path(__file__).resolve().parent
LOCAL = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
TAGS = ("需要重新授权", "需要重新导入")
RUNTIME = runpy.run_path(str(HERE / "cockpit_review_panel/runtime.py"))
CLI = RUNTIME["CLI"]
LOGS = RUNTIME["HOME"] / "reauth-tags"


class CheckError(Exception):
    """仅使用可公开的固定错误描述，不输出原始账号响应。"""

    def __init__(self, message, *, stats=None, cleared=()):
        super().__init__(message)
        self.stats = stats
        self.cleared = list(cleared)


def require(value, message):
    if not value:
        raise CheckError(message)


def write_json(path, data):
    if path.exists():
        raise FileExistsError("日志已存在")
    temporary = path.with_name("." + path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # 本工具固定运行于 Windows，rename 不覆盖已有文件。
        temporary.rename(path)
    finally:
        if temporary.exists():
            temporary.unlink()


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def accounts(cli):
    try:
        loader = runpy.run_path(str(HERE / "cockpit-api-service-stats.py"))["load_accounts"]
        raw = loader(str(cli), "codex", timeout=20, background=True, strict=True)
        out = {}
        for identifier, record in raw.items():
            tags = record.get("tags")
            tags = [] if tags is None else tags
            require(isinstance(tags, list) and all(isinstance(t, str) for t in tags), "账号标签格式异常。")
            out[identifier] = {"tags": tags, "plan": record.get("plan")}
        return out
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        raise CheckError("无法读取 Cockpit 账号列表，请检查 Cockpit 和命令行组件。") from None


def native(action, *args):
    try:
        executable = runpy.run_path(str(HERE / "maintain-cockpit-account-tags.py"))["BACKEND"]
        proc = subprocess.run(
            [str(executable), action, *map(str, args)],
            capture_output=True,
            encoding="utf-8",
            errors="strict",
            timeout=90,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        raise CheckError("后台超时，结果待核对；不得直接重试写入。") from None
    except (OSError, UnicodeError, KeyError):
        raise CheckError("原生标签工具不可用或返回编码异常。") from None
    require(proc.returncode == 0, "后台核验未通过，可能存在授权、标签或配置变化；请检查本次回读记录。")
    if action in ("read-meta", "read-pool"):
        try:
            return json.loads(proc.stdout)
        except ValueError:
            raise CheckError("后台返回格式异常。") from None
    return True


def observed_failures(log_dir, selected=None):
    """只读此前本工具生成的非秘密授权元数据，保留每个 ID 最高失效代数。"""
    evidence = {}
    for path in sorted(
        [
            *log_dir.glob("*/metadata.json"),
            *log_dir.glob("*/after-metadata.json"),
            *log_dir.glob("*/refresh-metadata.json"),
        ]
    ):
        data = read_json(path)
        require(isinstance(data, dict) and isinstance(data.get("rows"), list), "历史授权证据格式异常。")
        for row in data["rows"]:
            require(isinstance(row, dict), "历史授权证据行格式异常。")
            identifier, generation = row.get("id"), row.get("token_generation")
            if selected is not None and identifier not in selected:
                continue
            require(type(row.get("requires_reauth")) is bool, "历史授权状态格式异常。")
            if row["requires_reauth"]:
                require(
                    type(generation) is int and generation >= 0,
                    "目标账号历史失效代数缺失或无效，保留标签并停止。",
                )
                require(
                    isinstance(identifier, str) and re.fullmatch(r"codex_[0-9a-fA-F]{32}", identifier),
                    "历史证据账号身份异常。",
                )
                previous = evidence.setdefault(identifier, {})
                if generation is not None:
                    previous["generation"] = max(previous.get("generation", -1), generation)
    return evidence


def safe_metadata(data):
    require(isinstance(data, dict) and isinstance(data.get("rows"), list), "授权元数据格式异常。")
    keys = (
        "id",
        "tags",
        "requires_reauth",
        "token_generation",
        "token_updated_at",
        "reauth_clear_candidate",
        "reauth_recovered",
        "reauth_recovery_status",
        "usage_updated_at",
        "quota_refresh_ok",
    )
    require(all(isinstance(row, dict) for row in data["rows"]), "授权元数据行格式异常。")
    # 后读时刻向上取整，避免同一秒内的先后不明被误认为恢复。
    return {
        "observed_at": math.ceil(time.time()),
        "rows": [{key: row.get(key) for key in keys} for row in data["rows"]],
    }


def safe_pool(data):
    required = {
        "configSha256",
        "enabled",
        "routingStrategy",
        "gatewayMode",
        "accountIds",
        "pausedAccountIds",
    }
    require(isinstance(data, dict) and set(data) == required, "服务快照字段不符合已审核格式。")
    require(
        isinstance(data["configSha256"], str) and re.fullmatch(r"[a-fA-F0-9]{64}", data["configSha256"]),
        "服务快照摘要异常。",
    )
    for key in ("accountIds", "pausedAccountIds"):
        require(
            isinstance(data[key], list)
            and all(isinstance(i, str) and re.fullmatch(r"codex_[a-fA-F0-9]{32}", i) for i in data[key]),
            "服务快照成员格式异常。",
        )
    return data


def select(roster, tag):
    selected = {}
    for identifier, row in roster.items():
        if tag not in row["tags"]:
            continue
        require(re.fullmatch(r"codex_[0-9a-fA-F]{32}", identifier), "目标账号身份异常。")
        require(
            str(row.get("plan", "")).upper() != "API_KEY", "目标标签包含 API Key 配置，不能按 OAuth 判断。"
        )
        selected[identifier] = row["tags"]
    return selected


def make_plan(selected, meta, pool, tag, failures, refreshed=None):
    require(tag in TAGS, "只支持明确的重授权标签。")
    require(isinstance(meta, dict) and isinstance(meta.get("rows"), list), "授权元数据格式异常。")
    records = meta["rows"]
    require(
        all(isinstance(r, dict) and isinstance(r.get("id"), str) for r in records), "授权元数据身份异常。"
    )
    index = {row["id"]: row for row in records}
    require(len(index) == len(records) and set(index) == set(selected), "授权元数据名单不一致。")
    rows, retained = [], Counter()
    for identifier, before in selected.items():
        current = index[identifier]
        require(current.get("tags") == before, "读取期间标签发生变化。")
        require(
            all(
                type(current.get(k)) is bool
                for k in ("requires_reauth", "reauth_recovered", "reauth_clear_candidate")
            ),
            "后台缺少恢复判据，请升级原生标签工具。",
        )
        generation = current.get("token_generation")
        failed = failures.get(identifier)
        failed_generation = failed.get("generation") if failed is not None else None
        observed = (
            current["reauth_clear_candidate"]
            and failed is not None
            and type(failed_generation) is int
            and type(generation) is int
            and generation > failed_generation
        )
        require(
            not current["requires_reauth"] or not current["reauth_clear_candidate"], "授权判据自相矛盾。"
        )
        # 有历史失效代数时，必须超过最新失效代数，不能回退到更旧备份证据。
        recovered = observed if failed is not None else current["reauth_recovered"]
        verification = (refreshed or {}).get(identifier, {})
        verified_at = verification.get("at")
        verified_generation = verification.get("generation")
        fresh = (
            type(verified_at) is int
            and type(verified_generation) is int
            and generation == verified_generation
            and current.get("usage_updated_at") == verified_at
            and current.get("quota_refresh_ok") is True
            and current["reauth_clear_candidate"]
        )
        recovered = recovered or fresh
        if not recovered:
            reason = "仍需重新授权" if current["requires_reauth"] else "恢复证据不足"
            retained[reason] += 1
            continue
        require(current["reauth_clear_candidate"], "恢复证据与当前账号状态矛盾。")
        row = {
            "row": len(rows) + 1,
            "accountId": identifier,
            "label": tag,
            "before": before,
            "after": [t for t in before if t != tag],
            "evidenceSource": "encrypted_backup",
        }
        if fresh:
            row["verifiedQuotaAt"] = verified_at
            row["verifiedGeneration"] = verified_generation
            row["evidenceSource"] = "refreshed_quota"
        elif observed:
            row["failedGeneration"] = failed_generation
            row["evidenceSource"] = "observed_generation"
        rows.append(row)
    return {"version": 2, "snapshotPool": pool, "rows": rows}, dict(retained)


def refresh_unproven(cli, metadata, plan):
    """仅对本地状态已清除但缺旧证据者，调用官方 CLI 查询本人已保存账号的额度。"""
    proved = {row["accountId"] for row in plan["rows"]}
    refreshed, receipts = {}, []
    for number, row in enumerate(metadata["rows"], 1):
        if row["id"] in proved or row.get("reauth_clear_candidate") is not True:
            continue
        started = int(time.time())
        try:
            proc = subprocess.run(
                [str(cli), "account", "quota", "codex", row["id"], "--refresh", "--json"],
                capture_output=True,
                encoding="utf-8",
                errors="strict",
                timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            require(proc.returncode == 0, "额度查询失败。")
            data = json.loads(proc.stdout)
            require(
                isinstance(data, dict)
                and data.get("accountId") == row["id"]
                and data.get("platform") == "codex",
                "额度回执身份不符。",
            )
            quota = data.get("quota", {})
            at = quota.get("updatedAt")
            require(
                quota.get("status") == "available"
                and type(at) is int
                and started <= at <= int(time.time())
                and (row.get("usage_updated_at") is None or at > row["usage_updated_at"]),
                "未取得新的成功额度回执。",
            )
            require(type(row.get("token_generation")) is int, "无法绑定额度查询的凭证版本。")
            refreshed[row["id"]] = {"at": at, "generation": row["token_generation"]}
            receipts.append({"行号": number, "成功": True, "配额更新时间": at})
        except (
            CheckError,
            OSError,
            UnicodeError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            subprocess.SubprocessError,
        ):
            receipts.append(
                {"行号": number, "成功": False, "说明": "未取得新的成功额度回执，保留标签，不自动重试。"}
            )
    return refreshed, receipts


def compare(before, after, plan, applied):
    expected = {identifier: row["tags"] for identifier, row in before.items()}
    if applied:
        for row in plan["rows"]:
            expected[row["accountId"]] = row["after"]
    require(set(before) == set(after), "运行期间账号名单变化，请核对回执，不自动重试。")
    require(
        all(after[i]["tags"] == tags for i, tags in expected.items()),
        "最终标签与本次预期不一致，请核对回执，不自动重试。",
    )


def verify_after_metadata(meta, roster, selected, cleared_rows):
    rows = meta["rows"]
    by_id = {r["id"]: r for r in rows}
    require(len(by_id) == len(rows) and set(by_id) == set(selected), "写后授权元数据名单不一致。")
    require(all(by_id[i].get("tags") == roster[i]["tags"] for i in selected),
            "写后原生标签与官方名册不一致。")
    require(all(by_id[r["accountId"]].get("reauth_clear_candidate") is True
                and by_id[r["accountId"]].get("requires_reauth") is False for r in cleared_rows),
            "写后授权状态变化，请核对，不自动重试。")


@contextmanager
def operation_lock(directory):
    import msvcrt

    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "operation.lock").open("a+b") as stream:
        if stream.seek(0, 2) == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise CheckError("另一轮授权标签检测正在运行，请等其完成，不重复启动。") from None
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def execute(args):
    with operation_lock(args.log_dir):
        return execute_locked(args)


class PanelEvidence:
    """自动评估只持久保存加密的失效代数和未完成写入。原生计划仅在临时目录使用。"""

    def __init__(self, root, privacy, tag=TAGS[0]):
        require(tag in TAGS, "不支持的授权标签。")
        self.pending_key = "pending" if tag == TAGS[0] else "pending_reimport"
        self.checks_key = self.pending_key + "_checks"
        self.root, self.privacy = root, privacy
        self.path = root / "panel-state.bin"
        self.cleared = []
        self.reconciled = 0
        self.missing = 0
        self.data = {"failed": {}, "pending": []}
        if self.path.is_file():
            raw = self.path.read_bytes()
            require(raw.startswith(privacy["PREFIX"]), "授权检测记录未加密。")
            self.data = json.loads(privacy["unseal"](raw))
            require(
                isinstance(self.data, dict) and isinstance(self.data.get("failed"), dict)
                and isinstance(self.data.get("pending"), list)
                and isinstance(self.data.get("pending_reimport", []), list)
                and all(type(g) is int and g >= 0 for g in self.data["failed"].values()),
                "授权检测记录格式异常。",
            )
        self.data.setdefault(self.pending_key, [])
        pending = self.data[self.pending_key]
        require(all(isinstance(i, str) and re.fullmatch(r"codex_[0-9a-fA-F]{32}", i) for i in pending),
                "未决授权记录身份异常。")
        self.data[self.pending_key] = list(dict.fromkeys(pending))
        checks = self.data.get(self.checks_key, {})
        require(isinstance(checks, dict) and all(
            i in pending and isinstance(entry, dict) and set(entry) == {"tags", "pool"}
            and all(isinstance(h, str) and re.fullmatch("[0-9a-f]{64}", h) for h in entry.values())
            for i, entry in checks.items()), "未决授权回读记录格式异常。")

    def save(self, data=None):
        data = self.data if data is None else data
        temporary = self.path.with_suffix("." + uuid.uuid4().hex + ".tmp")
        try:
            with temporary.open("xb") as stream:
                stream.write(self.privacy["seal"](json.dumps(data).encode("utf8")))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            self.data = data
        finally:
            temporary.unlink(missing_ok=True)

    def observe(self, meta):
        failed = self.data["failed"]
        for row in meta["rows"]:
            if row.get("requires_reauth") is True:
                generation = row.get("token_generation")
                require(type(generation) is int and generation >= 0, "失效代数不可用，保留原标签。")
                failed[row["id"]] = max(failed.get(row["id"], -1), generation)
        self.save()

    def intent(self, plan):
        pending = self.data[self.pending_key]
        staged = dict(self.data)
        staged[self.pending_key] = list(dict.fromkeys([*pending, *(r["accountId"] for r in plan["rows"])]))
        if "snapshotPool" in plan:
            checks = dict(self.data.get(self.checks_key, {}))
            pool_digest = snapshot_digest(plan["snapshotPool"])
            for row in plan["rows"]:
                checks[row["accountId"]] = dict(tags=snapshot_digest(row["after"]), pool=pool_digest)
            staged[self.checks_key] = checks
        staged[self.pending_key + "_revision"] = uuid.uuid4().hex
        self.save(staged)

    def resolve(self, cleared=(), absent=()):
        cleared = list(cleared)
        resolved = set(cleared) | set(absent)
        if resolved:
            staged = dict(self.data)
            staged[self.pending_key] = [i for i in self.data[self.pending_key] if i not in resolved]
            staged[self.checks_key] = {i: value for i, value in self.data.get(self.checks_key, {}).items()
                                       if i not in resolved}
            self.save(staged)
            self.cleared = list(cleared)
            self.reconciled = len(absent)

    def scope(self, roster, tag):
        pending = set(self.data[self.pending_key])
        missing = pending.difference(roster)
        absent = {i for i in pending.intersection(roster) if tag not in roster[i]["tags"]}
        summary = dict(pending=len(pending), tagged=len(pending - missing - absent),
                       absent=len(absent), missing=len(missing))
        # Bind the confirmation to this intent, the complete official roster and ordered tags.
        scope = [tag, sorted(pending), self.data.get(self.pending_key + "_revision"), roster]
        guard = snapshot_digest(scope)
        return summary, guard, absent

    def confirmed_absences(self, absent, rows, pool):
        checks = self.data.get(self.checks_key, {})
        pool_digest = snapshot_digest(pool)
        confirmed = set()
        for row in rows:
            i = row["id"]
            if i not in absent or row["requires_reauth"] is not False or row["reauth_clear_candidate"] is not True:
                continue
            if i not in checks or (checks[i]["pool"] == pool_digest
                                   and checks[i]["tags"] == snapshot_digest(row["tags"])):
                confirmed.add(i)
        return confirmed


def snapshot_digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode("utf8")).hexdigest()


def preview_pending(cli, privacy, log_dir=LOGS, *, tag=TAGS[0]):
    with operation_lock(log_dir):
        monitor = PanelEvidence(log_dir, privacy, tag)
        summary, guard, _ = monitor.scope(accounts(cli), tag)
        return summary, guard


def finish_readback(cli, directory, before, selected, removed, absent, pool, monitor):
    """Resolve all intents against the same final native metadata and official roster."""
    ids = list(selected) + sorted(absent)
    path = directory / "ids.json"
    if absent:
        path = directory / "readback-ids.json"
        write_json(path, ids)
    meta = safe_metadata(native("read-meta", path))
    after = accounts(cli)
    compare(before, after, {"rows": removed}, True)
    verify_after_metadata(meta, after, ids, removed)
    require(native("read-pool") == pool, "运行期间服务配置变化，请先核对。")
    write_json(directory / "after-metadata.json", meta)
    if monitor:
        confirmed = monitor.confirmed_absences(absent, meta["rows"], pool)
        monitor.observe(meta)
        monitor.resolve((row["accountId"] for row in removed), confirmed)


def execute_panel(cli, privacy, log_dir=LOGS, *, tag=TAGS[0], expected=None, retry_pending=False):
    """仅从已确认同步的入口调用。只返回计数和本轮已回读的内部匹配列表。"""
    with operation_lock(log_dir), tempfile.TemporaryDirectory(prefix="reauth-check-") as scratch:
        require(tag == TAGS[0] or expected, "请先确认单独清理的目标范围。")
        monitor = PanelEvidence(log_dir, privacy, tag)
        initial_pending = len(monitor.data[monitor.pending_key])
        options = argparse.Namespace(cli=cli, tag=tag, apply=True, log_dir=Path(scratch), expected=expected,
                                     retry_pending=retry_pending)
        report, code = execute_locked(options, monitor)
        reasons = report.get("保留原因", {})
        pending = len(monitor.data[monitor.pending_key])
        required, unverified = reasons.get("仍需重新授权", 0), reasons.get("恢复证据不足", 0)
        stats = dict(
            cleared=len(monitor.cleared),
            stillRequired=0 if retry_pending else required,
            unverified=0 if retry_pending else unverified,
            pending=pending,
            pendingRequired=required if retry_pending else 0,
            pendingUnverified=unverified if retry_pending else 0,
            reconciled=monitor.reconciled,
            missing=monitor.missing,
        )
        stats["checked"] = initial_pending - monitor.reconciled
        if not retry_pending:
            stats["checked"] += report.get("已核验元数据", 0)
        if code or not report["成功"]:
            partial = None
            if "已核验元数据" in report:
                partial = {k: stats[k] for k in ("checked", "cleared", "pending")}
                if stats["checked"] == stats["cleared"] + required + unverified + pending and not retry_pending:
                    partial.update(stillRequired=required, unverified=unverified)
            elif report.get("范围已核验") and pending:
                partial = {"pending": pending}
            raise CheckError(report.get("错误", "授权检测未完成，需核对当前标签。"),
                             stats=partial, cleared=monitor.cleared)
        classified = sum(stats[k] for k in ("cleared", "stillRequired", "unverified", "pending"))
        require(stats["checked"] == classified and stats["cleared"] == report["已移除"],
                "授权检测计数不一致。")
        return stats, monitor.cleared


def execute_locked(args, monitor=None):
    now = datetime.now(timezone(timedelta(hours=8)))
    directory = args.log_dir / (now.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8])
    directory.mkdir(parents=True, exist_ok=False)
    report = {
        "时间": now.isoformat(timespec="seconds"),
        "模式": "执行" if args.apply else "预览",
        "目标标签": args.tag,
        "检测账号": 0,
        "可移除": 0,
        "已移除": 0,
        "保留": 0,
        "成功": False,
        "写入已尝试": False,
        "日志目录": str(directory),
    }
    plan, before = None, None
    absent = set()
    write_started = False
    try:
        before = accounts(args.cli)
        retry_pending = getattr(args, "retry_pending", False)
        if retry_pending:
            require(monitor is not None, "未决授权记录不可用。")
            selected = select({i: before[i] for i in monitor.data[monitor.pending_key] if i in before},
                              args.tag)
        else:
            selected = select(before, args.tag)
        if not retry_pending and getattr(args, "expected", None) is not None:
            require({key: frozenset(tags) for key, tags in selected.items()} == args.expected,
                    "待核验的成员或标签已变化，请刷新预览。")
        if monitor:
            summary, guard, absent = monitor.scope(before, args.tag)
            monitor.missing = summary["missing"]
            if retry_pending:
                require(guard == args.expected, "未决记录、账号名单或标签已变化，请刷新预览。")
            else:
                for identifier in monitor.data[monitor.pending_key]:
                    selected.pop(identifier, None)
        report["范围已核验"] = True
        report["检测账号"] = len(selected)
        write_json(directory / "ids.json", list(selected))
        if not selected:
            if monitor and absent:
                pool = safe_pool(native("read-pool"))
                finish_readback(args.cli, directory, before, selected, [], absent, pool, monitor)
            report.update({"成功": True, "说明": "当前没有该标签下的账号。"})
            return report, 0
        failures = observed_failures(monitor.root if monitor else args.log_dir, selected)
        if monitor:
            for identifier, generation in monitor.data["failed"].items():
                if identifier in selected:
                    prior = failures.setdefault(identifier, {})
                    prior["generation"] = max(prior.get("generation", -1), generation)
        pool = safe_pool(native("read-pool"))
        meta = safe_metadata(native("read-meta", directory / "ids.json"))
        # 不保存邮箱、令牌、凭据或原始错误文本；失效代数供后续再次运行时比较。
        write_json(directory / "metadata.json", meta)
        plan, reasons = make_plan(selected, meta, pool, args.tag, failures)
        report["已核验元数据"] = len(selected)
        if monitor:
            monitor.observe(meta)
        refreshed, refresh_receipts = refresh_unproven(args.cli, meta, plan) if args.apply else ({}, [])
        report["官方额度核验"] = refresh_receipts
        if refresh_receipts:
            write_json(directory / "quota-refresh.json", {"results": refresh_receipts})
            meta = safe_metadata(native("read-meta", directory / "ids.json"))
            write_json(directory / "refresh-metadata.json", meta)
            if monitor:
                for identifier in selected:
                    if identifier in monitor.data["failed"]:
                        prior = failures.setdefault(identifier, {})
                        prior["generation"] = max(prior.get("generation", -1), monitor.data["failed"][identifier])
            plan, reasons = make_plan(selected, meta, pool, args.tag, failures, refreshed)
            if monitor:
                monitor.observe(meta)
        count = len(plan["rows"])
        report.update({"可移除": count, "保留": len(selected) - count, "保留原因": reasons})
        path = directory / "plan.json"
        write_json(path, plan)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        report["计划SHA256"] = digest
        if count:
            if args.apply:
                current = accounts(args.cli)
                compare(before, current, plan, False)
                if retry_pending:
                    require(monitor.scope(current, args.tag)[1] == args.expected,
                            "写前账号范围已变化，请刷新预览。")
                require(native("read-pool") == pool, "写前服务配置已变化，请重新评估。")
            native("verify-reauth", path, digest, "0")
            if args.apply:
                write_json(
                    directory / "write-attempt.json",
                    {
                        "计划SHA256": digest,
                        "拟处理": count,
                        "说明": "执行意图；仅凭此记录不能断定成功，须核对结果回执。",
                    },
                )
                if monitor:
                    monitor.intent(plan)
                report["写入已尝试"] = write_started = True
                native("clear-reauth", path, digest, str(count))
                write_started = False
        finish_readback(args.cli, directory, before, selected, plan["rows"] if args.apply else [],
                        absent, pool, monitor)
        if args.apply and count:
            report["已移除"] = count
        report.update({"成功": True, "说明": "仅处理目标标签；其他账号标签与 API 设置回读一致。"})
        return report, 0
    except CheckError as error:
        report.update(
            {
                "错误": str(error),
                "下一步": "查看本次回执和 Cockpit 授权状态；结果不明先核对，不直接重试写入。",
            }
        )
        if report["写入已尝试"] and plan is not None:
            report["写入结果待核实"] = True
            try:
                current = accounts(args.cli)
                removed = [
                    row
                    for row in plan["rows"]
                    if current.get(row["accountId"], {}).get("tags") == row["after"]
                ]
                report.update({"回读已符合行号": [row["row"] for row in removed]})
                # A native batch can stop after committing a prefix. Certify those rows
                # only if the entire official roster, the service and native readback agree.
                if monitor and write_started and removed:
                    finish_readback(args.cli, directory, before, selected, removed, absent, pool, monitor)
                    report["已移除"] = len(removed)
            except (CheckError, OSError, ValueError, KeyError, TypeError):
                report["写入结果待核实"] = True
        return report, 1
    except (OSError, ValueError, KeyError, TypeError):
        report.update(
            {"错误": "本地证据读写或结构校验失败。", "下一步": "先核对本次日志与标签状态，不直接重试写入。"}
        )
        report["写入结果待核实"] = report["写入已尝试"]
        return report, 1
    finally:
        if monitor is None:
            write_json(directory / "result.json", report)


def self_test():
    identifier, other = "codex_" + "1" * 32, "codex_" + "2" * 32
    before = {
        identifier: {"tags": ["批次A", TAGS[0], "观察使用"], "plan": "PLUS"},
        other: {"tags": ["正常使用"], "plan": "PLUS"},
    }
    chosen = select(before, TAGS[0])
    row = {
        "id": identifier,
        "tags": chosen[identifier],
        "requires_reauth": False,
        "reauth_clear_candidate": True,
        "reauth_recovered": False,
        "token_generation": 9,
        "token_updated_at": 20,
    }
    plan, _ = make_plan(chosen, {"rows": [row]}, {}, TAGS[0], {identifier: {"generation": 8}})
    assert plan["rows"][0]["after"] == ["批次A", "观察使用"]
    assert plan["rows"][0]["failedGeneration"] == 8
    for changed, history in [
        (row, {}),
        (row, {identifier: {"generation": 9}}),
        (dict(row, requires_reauth=True, reauth_clear_candidate=False), {identifier: {"generation": 8}}),
    ]:
        assert not make_plan(chosen, {"rows": [changed]}, {}, TAGS[0], history)[0]["rows"]
    recovered = dict(row, reauth_recovered=True)
    assert make_plan(chosen, {"rows": [recovered]}, {}, TAGS[0], {})[0]["rows"]
    assert not make_plan(chosen, {"rows": [recovered]}, {}, TAGS[0], {identifier: {"generation": 9}})[0][
        "rows"
    ]
    fresh = dict(row, usage_updated_at=20, quota_refresh_ok=True)
    assert (
        make_plan(chosen, {"rows": [fresh]}, {}, TAGS[0], {}, {identifier: {"at": 20, "generation": 9}})[0][
            "rows"
        ][0]["evidenceSource"]
        == "refreshed_quota"
    )
    assert not make_plan(
        chosen, {"rows": [fresh]}, {}, TAGS[0], {}, {identifier: {"at": 19, "generation": 9}}
    )[0]["rows"]
    assert not make_plan(
        chosen, {"rows": [fresh]}, {}, TAGS[0], {}, {identifier: {"at": 20, "generation": 8}}
    )[0]["rows"]
    after = {identifier: {"tags": ["批次A", "观察使用"]}, other: before[other]}
    compare(before, before, plan, False)
    compare(before, after, plan, True)
    assert not select(after, TAGS[0])
    invalid = [
        {"rows": [row, row]},
        {"rows": []},
        {"rows": [dict(row, tags=[])]},
        {"rows": [dict(row, reauth_clear_candidate=None)]},
    ]
    for meta in invalid:
        try:
            make_plan(chosen, meta, {}, TAGS[0], {identifier: {"generation": 8}})
        except CheckError:
            continue
        raise AssertionError("未拒绝异常输入")
    with tempfile.TemporaryDirectory(prefix="cockpit-reauth-test-") as path:
        root = Path(path)
        (root / "run1").mkdir()
        write_json(root / "run1/metadata.json", {"rows": [dict(row, requires_reauth=True)]})
        assert observed_failures(root) == {identifier: {"generation": 9}}
        try:
            write_json(root / "run1/metadata.json", {})
        except FileExistsError:
            pass
        else:
            raise AssertionError("覆盖了原日志")
    # 完整入口采用模拟适配器：失效留证 -> 恢复预览 -> 执行 -> 幂等。
    real_accounts, real_native = globals()["accounts"], globals()["native"]
    current = json.loads(json.dumps(before))
    status = {"failed": True, "generation": 8}
    calls = []

    def fake_accounts(cli):
        return json.loads(json.dumps(current))

    def fake_native(action, *arguments):
        calls.append(action)
        if action == "read-pool":
            return {
                "configSha256": "a" * 64,
                "accountIds": [],
                "pausedAccountIds": [],
                "enabled": True,
                "routingStrategy": "auto",
                "gatewayMode": "native",
            }
        if action == "read-meta":
            return {
                "rows": [
                    dict(
                        row,
                        tags=current[identifier]["tags"],
                        requires_reauth=status["failed"],
                        token_generation=status["generation"],
                        reauth_clear_candidate=not status["failed"],
                        token_updated_at=math.ceil(time.time()) + (5 if not status["failed"] else -5),
                    )
                ]
            }
        candidate = read_json(Path(arguments[0]))
        assert arguments[1] == hashlib.sha256(Path(arguments[0]).read_bytes()).hexdigest()
        assert candidate["rows"][0]["failedGeneration"] == 8
        if action == "clear-reauth":
            assert calls[-2] == "verify-reauth"
            current[identifier]["tags"] = candidate["rows"][0]["after"]
        else:
            assert action == "verify-reauth"
        return True

    try:
        globals()["accounts"], globals()["native"] = fake_accounts, fake_native
        with tempfile.TemporaryDirectory(prefix="cockpit-reauth-flow-") as path:
            options = argparse.Namespace(cli=CLI, log_dir=Path(path), tag=TAGS[0], apply=True)
            result, code = execute(options)
            assert code == 0 and result["保留"] == 1 and not result["写入已尝试"]
            status.update(failed=False, generation=9)
            options.apply = False
            result, code = execute(options)
            assert code == 0 and result["可移除"] == 1 and result["已移除"] == 0
            options.apply = True
            result, code = execute(options)
            assert code == 0 and result["已移除"] == 1
            result, code = execute(options)
            assert code == 0 and result["检测账号"] == 0 and calls.count("clear-reauth") == 1
        # 自动面板与桌面独立工具共用原生写前、写后校验。面板不留明文计划。
        privacy = runpy.run_path(str(HERE / "cockpit_review_panel/privacy.py"))
        with tempfile.TemporaryDirectory(prefix="panel-reauth-test-") as path:
            root = Path(path)
            current[identifier]["tags"] = ["自定义", TAGS[0], TAGS[1]]
            status.update(failed=True, generation=8)
            stats, ids = execute_panel(CLI, privacy, root)
            assert stats["stillRequired"] == 1 and not ids
            assert (root / "panel-state.bin").read_bytes().startswith(privacy["PREFIX"])
            assert not list(root.rglob("*.json"))
            status.update(failed=False, generation=9)
            stats, ids = execute_panel(CLI, privacy, root)
            assert stats["cleared"] == 1 and ids == [identifier]
            assert current[identifier]["tags"] == ["自定义", TAGS[1]]
            assert execute_panel(CLI, privacy, root)[0]["checked"] == 0
            current[identifier]["tags"].append(TAGS[0])
            guard = PanelEvidence(root, privacy)
            guard.intent({"rows": [{"accountId": identifier}]})
            assert execute_panel(CLI, privacy, root)[0]["pending"] == 1
            assert calls.count("clear-reauth") == 2
            current[identifier]["tags"].remove(TAGS[0])
            assert execute_panel(CLI, privacy, root)[0]["pending"] == 0
            # A dedicated reimport cleanup must match the preview and preserve all other tags.
            try:
                execute_panel(CLI, privacy, root, tag=TAGS[1], expected={"stale": frozenset([TAGS[1]])})
            except CheckError:
                pass
            else:
                raise AssertionError("Stale tag membership accepted")
            assert calls.count("clear-reauth") == 2
            current[identifier]["tags"].append(TAGS[0])
            guard = PanelEvidence(root, privacy)
            guard.intent({"rows": [{"accountId": identifier}]})
            scope = {identifier: frozenset(current[identifier]["tags"])}
            stats, ids = execute_panel(CLI, privacy, root, tag=TAGS[1], expected=scope)
            assert stats["cleared"] == 1 and ids == [identifier]
            assert current[identifier]["tags"] == ["自定义", TAGS[0]]
            assert execute_panel(CLI, privacy, root)[0]["pending"] == 1
    finally:
        globals()["accounts"], globals()["native"] = real_accounts, real_native
    print(
        json.dumps(
            {
                "离线自测": "通过",
                "范围": "授权版本证据、证据不足保留、仅目标标签、幂等、并发差异、日志留存",
            },
            ensure_ascii=False,
        )
    )


def main():
    parser = argparse.ArgumentParser(
        description="检测重授权标签账号，确认授权恢复才移除；默认预览。无模型调用、无定时任务。",
        allow_abbrev=False,
    )
    parser.add_argument("--apply", action="store_true", help="检查并执行一次标签移除")
    parser.add_argument("--tag", choices=TAGS, default=TAGS[0], help="精确标签名")
    parser.add_argument("--cli", type=Path, default=CLI)
    parser.add_argument("--self-test", action="store_true", help="只运行合成数据测试")
    args = parser.parse_args()
    if args.apply and os.environ.get("COCKPIT_REVIEW_ALLOW_WRITE") != "1":
        parser.error("写入未开启。请通过面板明确授权。")
    args.log_dir = LOGS
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if args.self_test:
        if args.apply:
            parser.error("离线自测不能同时执行写入")
        self_test()
        return 0
    try:
        result, code = execute(args)
        print(json.dumps(result, ensure_ascii=False))
        return code
    except (OSError, ValueError, CheckError):
        print(
            json.dumps(
                {
                    "成功": False,
                    "错误": "工具或日志不可用；如已开始执行，先核对当次回执和标签，不自动重试。",
                },
                ensure_ascii=False,
            )
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
