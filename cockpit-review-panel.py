# -*- coding: utf-8 -*-
"""本机 Cockpit 账号评估。serve 打开面板，review 只读采集，demo 生成合成演示。
review-sync 需显式传入 --allow-write。账号标签写入前核对本机状态，服务成员、路由与额度配置保持不变。
"""

import argparse, hashlib, json, os, sys, time, datetime as dt, secrets, re, sqlite3, webbrowser
from pathlib import Path
import subprocess as sp
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from runpy import run_path
from threading import Lock, Thread
from urllib.parse import urlsplit
from types import SimpleNamespace
import tempfile, shutil

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "cockpit_review_panel"
_RUNTIME = run_path(str(ASSETS / "runtime.py"))
HOME = _RUNTIME["HOME"]
DB = Path.home() / ".cockpit_tools" / "codex_local_access_logs.sqlite"
HIST = HOME / "history"
TZ = dt.timezone(dt.timedelta(hours=8))
CLI = _RUNTIME["CLI"]
BACKEND = _RUNTIME["BACKEND"]
APP_VERSION = _RUNTIME["APP_VERSION"]
WRITES_ENABLED = False
MODEL = "gpt-6.3-astra"
EFFORT = "xhigh"
CFLAGS = getattr(sp, "CREATE_NO_WINDOW", 0)
LABELS = ["需要重新授权", "需要重新导入", "暂缓使用", "优先复测", "观察使用", "正常使用", "待评估"]


def require_write():
    need(WRITES_ENABLED, "此会话只读。如需更改标签，请以 --allow-write 重新启动并确认操作。")
    need(BACKEND.is_file(), "未找到原生标签适配器。")


def set_write_permission(enabled):
    global WRITES_ENABLED
    WRITES_ENABLED = enabled is True
    # Only the panel flag or a verified, deliberately configured task grants consent.
    os.environ.pop("COCKPIT_REVIEW_ALLOW_WRITE", None)
    if WRITES_ENABLED:
        os.environ["COCKPIT_REVIEW_ALLOW_WRITE"] = "1"


BUSY = Lock()


class Problem(Exception):
    def __init__(self, message, code="operation_failed", *, stage="", stats=None):
        super().__init__(message)
        self.code = code
        self.stage = stage
        self.stats = stats or {}


def need(test, msg):
    if not test:
        raise Problem(msg)


PRIV = run_path(str(ASSETS / "privacy.py"))


def read(path):
    return json.loads(PRIV["unseal"](path.read_bytes()).decode("utf-8-sig"))


def protected(path):
    return (
        path.parent.parent == HIST
        and path.name
        in (
            "before.json",
            "panel.json",
            "plan.json",
            "write-intent.json",
            "rollback-intent.json",
            "applied.json",
            "rolled-back.json",
        )
    ) or path in (HOME / "baseline.json", HOME / "recovery-last.json")


def safe_view(o, local=False):
    public = PRIV["public_view"](globals(), o)
    if local:
        public["privacy"] = "local-confirmed"
        for row, orig in zip(public["rows"], o["rows"]):
            # Local, authenticated identity view. The only allowed identity fields are email and visible workspace.
            row["email"] = orig["email"]
            row["space"] = orig["space"]
    return public


def write(path, data):
    temp = path.with_name(path.name + "." + secrets.token_hex(4) + ".tmp")
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf8")
    temp.write_bytes(PRIV["seal"](body) if protected(path) else body)
    os.replace(temp, path)


def digest(path):
    sha = hashlib.sha256()
    with path.open("rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            sha.update(b)
    return sha.hexdigest()


def code(value):
    return hashlib.sha256(value.encode()).hexdigest()[:14]


def clock(sec):
    if not isinstance(sec, (float, int)) or sec <= 0:
        return None
    return dt.datetime.fromtimestamp(sec, TZ).strftime("%Y-%m-%d %H:%M:%S")


def stamp():
    return dt.datetime.now(TZ).strftime("%Y%m%d-%H%M%S-%f")


def call(args, seconds=100):
    p = sp.run(
        [str(a) for a in args],
        capture_output=True,
        encoding="utf-8-sig",
        errors="replace",
        timeout=seconds,
        creationflags=CFLAGS,
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
    )
    if p.returncode:
        msg = next((s for s in reversed((p.stderr or "").splitlines()) if "ValueError:" in s), "")
        for key in [
            "缺失首发",
            "未识别或在复核期间改变",
            "未核实",
            "服务成员或顺序变化",
            "授权快照格式不一致",
        ]:
            if key in msg:
                raise Problem(msg.split("ValueError:")[-1].strip()[:130])
        raise Problem(
            "本地步骤未通过校验：" + Path(args[1] if str(args[1]).endswith(".py") else args[0]).stem
        )
    return p.stdout


def tool(name, *args, seconds=100):
    interpreter = Path(sys.executable).with_name("python.exe")
    return call([interpreter, "-X", "utf8", "-B", ROOT / (name + ".py"), *args], seconds)


def meta(action, *args):
    if action in ("apply", "clear-reauth"):
        require_write()
    need(
        BACKEND.is_file(), "未找到适配器。源码版请先构建 native，或使用 GitHub Release 的 Windows 单 EXE。"
    )
    return json.loads(tool("maintain-cockpit-account-tags", action, *args))


def loadmod(name):
    return run_path(str(ROOT / (name + ".py")))


def reauth_module():
    """Load the optional reauthorization manager without copying its logic here."""
    try:
        from cockpit_review_panel import reauth
        return reauth
    except (ImportError, AttributeError):
        path = ASSETS / "reauth.py"
        need(path.is_file(), "重新授权模块不可用。")
        return SimpleNamespace(**run_path(str(path)))


def reauth_alias(email, aliaser):
    """Return the existing per-install anonymous identity namespace."""
    return aliaser(email, "login-account")


def runtime_status():
    """Explicit, bounded health check. Never request account records or return raw diagnostics."""
    def probe(path, args):
        if not path.is_file():
            return "missing", None
        try:
            reply = sp.run([str(path), *args], capture_output=True, encoding="utf-8-sig",
                           errors="strict", timeout=5, creationflags=CFLAGS)
            if reply.returncode:
                return "unavailable", None
            value = json.loads(reply.stdout)
            return ("ok", value) if isinstance(value, dict) else ("invalid", None)
        except sp.TimeoutExpired:
            return "timeout", None
        except (UnicodeError, ValueError):
            return "invalid", None
        except (OSError, sp.SubprocessError):
            return "unavailable", None

    cli_state, cli = probe(CLI, ["doctor", "--json"])
    if cli_state == "ok":
        cli_state = ("connected" if cli["connected"] else "disconnected") if type(cli.get("connected")) is bool else "invalid"
    adapter_state, adapter = probe(BACKEND, ["capabilities"])
    version = None
    if adapter_state == "ok":
        value = adapter.get("version")
        if isinstance(value, str) and re.fullmatch(r"\d{1,5}\.\d{1,5}\.\d{1,5}", value):
            version = value
        features = adapter.get("features")
        supported = (type(adapter.get("protocol")) is int and adapter["protocol"] == 1
                     and isinstance(features, list) and all(isinstance(f, str) for f in features)
                     and {"credential_export", "metadata"}.issubset(features) and version is not None)
        adapter_state = "ready" if supported else "incompatible"
    elif adapter_state == "invalid":
        adapter_state = "incompatible"
    return dict(appVersion=APP_VERSION, cli=dict(state=cli_state),
                adapter=dict(state=adapter_state, version=version))


def roster():
    return loadmod("backup-cockpit-members")["capture"](str(CLI), DB.with_name("codex_local_access.json"))


def same(a, b):
    return all(a[k] == b[k] for k in ("accounts", "order", "enabled", "routingStrategy", "gatewayMode"))


def tagcheck(path, sha, apply=0):
    if apply:
        require_write()
    need(digest(path) == sha, "预览已变化，请重新评估。")
    return meta("apply" if apply else "verify", path, "--sha256", sha, "--max-changes", str(apply))


def history():
    return [
        p
        for p in sorted(HIST.glob("*"), reverse=True)
        if re.fullmatch(r"\d{8}-\d{6}-\d{6}", p.name) and (p / "panel.json").is_file()
    ]


def choose(k=None):
    for p in history():
        if not k or p.name == k:
            return p
    raise Problem("尚无评估记录，请先执行完整评估。")


@contextmanager
def exclusive():
    import msvcrt

    if not BUSY.acquire(False):
        raise Problem("另一项操作正在运行。", "busy")
    try:
        HOME.mkdir(exist_ok=True, parents=True)
        with (HOME / "operation.lock").open("a+b") as fp:
            fp.seek(0)
            try:
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise Problem("另一窗口正在运行，请稍后重试。", "busy")
            try:
                yield
            finally:
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
    finally:
        BUSY.release()


def session_usage(end_ms, members, ttl_ms, db):
    """Aggregate only: the effective session ID stays in SQLite. No request text or identities are returned."""
    if not members or type(ttl_ms) is not int or not (60000 <= ttl_ms <= 7 * 86400000):
        return None
    start_ms = end_ms - 18000000
    sql = """WITH work AS (
      SELECT l.timestamp AS ts, l.model_id AS model, l.api_key_id AS caller,
             s.effective_session_id AS sid
      FROM request_logs AS l LEFT JOIN request_session_lookup AS s ON s.request_id=l.request_id
      WHERE l.timestamp>=? AND l.timestamp<? AND l.account_id IN (SELECT value FROM json_each(?))
    ), cadence AS (
      SELECT ts, sid, lag(ts) OVER (PARTITION BY caller, model, sid ORDER BY ts) AS prior
      FROM work
    ) SELECT count(*),count(nullif(sid,'')),count(distinct nullif(sid,'')),
        coalesce(sum(CASE WHEN nullif(sid,'') IS NOT NULL AND ts-prior<=? THEN 1 ELSE 0 END),0)
        FROM cadence WHERE ts>=?"""
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as con:
            con.execute("PRAGMA query_only=ON")
            n, known, sessions, repeated = con.execute(
                sql, (start_ms - ttl_ms, end_ms, json.dumps(sorted(members)), ttl_ms, start_ms)
            ).fetchone()
        if not 0 <= repeated <= known <= n or not 0 <= sessions <= known:
            return None
        return dict(
            total=n,
            identified=known,
            sessions=sessions,
            recent=repeated,
            windowMinutes=round(ttl_ms / 60000, 2),
        )
    except sqlite3.Error:
        return None


def extra_stats(end, start):
    # Service totals can include retired accounts and unassigned failures. Never mix scopes.
    with closing(sqlite3.connect(DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=8)) as con:
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")
        a = con.execute(
            """SELECT count(*),coalesce(sum(success),0),coalesce(sum(http_status=499),0)
             FROM request_logs WHERE timestamp>=? AND timestamp<?""",
            (start, end),
        ).fetchone()
        ov = dict(
            con.execute(
                "SELECT outcome,count(*) FROM overload_attempts_v1 WHERE timestamp>=? AND timestamp<? GROUP BY outcome",
                (start, end),
            )
        )
        spaces = {
            i: code("s:" + v)
            for i, v, n in con.execute(
                """SELECT account_id,max(nullif(official_account_id,'')),
              count(distinct nullif(official_account_id,'')) FROM request_logs WHERE timestamp<? AND timestamp>=?
              GROUP BY account_id""",
                (end, end - 30 * 86400000),
            )
            if v and n == 1
        }
    return dict(
        n=a[0], ok=a[1], cancel=a[2], fail=a[0] - a[1] - a[2], hits=sum(ov.values()), outcomes=ov
    ), spaces


def patch_status():
    # The public panel never assumes a custom desktop scheduler is installed.
    return False


def expiry_bucket(exp, end):
    if not exp:
        return "未知"
    diff = exp - end
    return (
        "已到期"
        if diff <= 0
        else "24 小时内"
        if diff <= 86400
        else "1–3 天"
        if diff <= 259200
        else "3–7 天"
        if diff <= 604800
        else "7 天以上"
    )


def addon(module):
    return run_path(str(ASSETS / (module + ".py")))


def defaults():
    return loadmod("plan-cockpit-member-labels")["criteria"]()


def validate_criteria(v):
    need(type(v) is dict, "规则需要完整填写。")
    try:
        return loadmod("plan-cockpit-member-labels")["criteria"](v)
    except ValueError as exc:
        raise Problem(str(exc))


def criteria_now():
    path = HOME / "criteria.json"
    if not path.is_file():
        return defaults()
    return validate_criteria(read(path))


def safe_status():
    try:
        return addon("schedule")["get_status"](globals())
    except Exception:
        return dict(
            enabled=False,
            available=False,
            hours=0,
            notify=False,
            last=None,
            error="暂时无法核验 Windows 任务状态。",
        )


def configure_schedule_request(args):
    need(args.get("confirm") == "set-reviewed-schedule"
         and type(args.get("hours")) is int and args["hours"] in (0, 1, 3, 6, 12, 24)
         and type(args.get("notify")) is bool and "syncLabels" in args
         and (args["syncLabels"] is None or type(args["syncLabels"]) is bool),
         "未确认定时评估选项。")
    sync = args["syncLabels"]
    if sync is True:
        require_write()
        need(args.get("confirmLabels") == "sync-all-reviewed-labels", "未确认定时更新管理标签。")
    need(args["hours"] != 0 or sync is False, "关闭定时评估时请明确停用同步。")
    saved = addon("schedule")["configure"](globals(), args["hours"], args["notify"], sync)
    need(saved["available"] and not saved["error"] and saved["hours"] == args["hours"]
         and (sync is None or saved["syncLabels"] is sync), "计划回读不一致，请重新打开设置核对。")
    return saved


def saved_note(rules):
    return hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest()


def enrich_status(panel, auth, policy, before, report_map):
    # These dimensions are independent. An expired quota alone never changes authorization.
    source = {code(a["id"]): a for a in before["accounts"] if a["plan"] != "API_KEY"}
    planner = loadmod("plan-cockpit-member-labels")
    index = {r["key"]: r for r in panel["rows"]}
    m = policy["shortMin"]
    normal = policy["sampleMin"]
    for r in panel["rows"]:
        a = source[r["key"]]
        ad = auth[a["id"]]
        tagged = any(t in ("需要重新授权", "需要重新导入") for t in a["tags"])
        r["authState"] = (
            "需要重新授权"
            if r["auth"]
            else "恢复待清标"
            if "需要重新授权" in a["tags"]
            and ad.get("reauth_clear_candidate")
            and ad.get("reauth_recovered")
            else "恢复待核实"
            if tagged
            else "未标记异常"
        )
        r["reliability"] = (
            r["suggest"]
            if r["suggest"] in planner["LABELS"] - {"需要重新授权"} and not panel.get("locked")
            else "待核实"
        )
        if not panel.get("locked") and (r["auth"] or tagged) and r["member"] and not r["paused"]:
            # A performance-only indication does not certify restored access or authorize changing tags.
            r["reliability"] = planner["decide"](report_map[a["memberId"] or a["id"]], policy)[0]
        if not r["member"] or r["paused"]:
            r["reliability"] = "未在用"
        r["quotaState"] = r["quotaCheck"]
        if (
            r["status"] == "available"
            and r["w"] is not None
            and r["w"] <= 10
            and r["quotaCheck"] == "余额高于下限"
        ):
            r["quotaState"] = "周额度预警"
        rf = r["first"]
        r["confidence"] = "无样本" if rf == 0 else "不足" if rf < m else "一般" if rf < normal else "充足"
        r["flags"] = []
        if r["authState"] != "未标记异常":
            r["flags"].append(r["authState"])
        if r["quotaState"] != "余额高于下限" and not (r["auth"] and r["status"] == "stale"):
            r["flags"].append(r["quotaState"])
        if r["expiry"] not in ["7 天以上", "未知"]:
            r["flags"].append(r["expiry"] + ("到期" if r["expiry"] != "已到期" else ""))
        r["modelAlerts"] = []
    for j, model in enumerate(panel.get("models", [])):
        for a in model["accounts"]:
            for field, period in [("recent", "5h"), ("day", "24h")]:
                z = a[field]
                if z["n"] >= m and z["fail"] >= 2 and z["fail"] * 100 >= policy["retestAt"] * z["n"]:
                    t = (model.get("model") or "未记录模型") + " / " + (model.get("effort") or "未记录档位")
                    index[a["key"]]["modelAlerts"].append(
                        dict(
                            index=j,
                            period=period,
                            n=z["n"],
                            fail=z["fail"],
                            e503=z["e503"],
                            text=f"{t} · {period} 失败 {z['fail']}/{z['n']}",
                        )
                    )
                    break
    for r in panel["rows"]:
        r["alertText"] = "；".join(r["flags"] + [e["text"] for e in r["modelAlerts"]])
    panel["alerts"] = dict(
        auth=sum(r["auth"] for r in panel["rows"]),
        models=sum(bool(r["modelAlerts"]) for r in panel["rows"]),
        expiring=sum(r["expiry"] in ("24 小时内", "1–3 天", "3–7 天") for r in panel["rows"]),
        recovery=sum(r["authState"] == "恢复待清标" for r in panel["rows"]),
    )


def operations():
    entries = addon("label_ops")["journal"](globals())
    alias = PRIV["aliaser"](HOME)
    for batch in entries:
        if not WRITES_ENABLED:
            batch["canRollback"] = False
        for r in batch["rows"]:
            r["key"] = alias(r["key"])
    return entries


def dispatch_sensitive(act, args, progress):
    if act == "criteria":
        need(args.get("confirm") == "save-review-rules", "请先确认新的评估规则。")
        old = criteria_now()
        need(args.get("previous") == saved_note(old), "其他窗口已修改规则，请重新载入。")
        value = validate_criteria(args.get("values"))
        write(HOME / "criteria.json", value)
        try:
            collect(progress)
        except Exception:
            write(HOME / "criteria.json", old)
            raise Problem("未能完成新规则评估，已恢复原规则。请检查 Cockpit 或本地日志。")
        return "已保存本机评估规则并重新评估。服务、额度和账号标签保持不变。"
    if act == "apply":
        need(WRITES_ENABLED, "默认只读。请通过启动器显式开启写入后再执行同步。")
        current = read(choose() / "panel.json")
        need(
            current.get("version") == 2 and current.get("criteria") == criteria_now(),
            "预览与当前规则不一致，请先重新评估。",
        )
        decoded = dict(args, keys=PRIV["resolve"](globals(), current, args.get("keys")))
        msg = addon("label_ops")["apply_selected"](globals(), decoded, progress)
    elif act == "rollback":
        need(WRITES_ENABLED, "默认只读。请通过启动器显式开启写入后再执行同步。")
        msg = addon("label_ops")["rollback"](globals(), args, progress)
    else:
        raise Problem("操作不支持。")
    try:
        collect(progress)
    except Exception:
        raise Problem("操作已处理，但新评估未完成。请查看变更记录并重新评估，不要重复提交。")
    return msg or "操作已核验，最新快照已生成。"


def export_subset(p, keys, scope, local=False):
    need(scope in ("all", "filtered", "selected"), "未选择导出范围。")
    if scope == "all":
        need(keys is None, "导出全部时无需发送勾选项。")
        return xlsx(p, local=local)
    o = safe_view(read(p / "panel.json"), local)
    need(
        isinstance(keys, list)
        and 0 < len(keys) <= len(o["rows"])
        and all(isinstance(k, str) for k in keys)
        and len(set(keys)) == len(keys),
        "账号选择为空、重复或无效。",
    )
    chosen = set(keys)
    o["rows"] = [r for r in o["rows"] if r["key"] in chosen]
    need(len(o["rows"]) == len(chosen), "部分账号不在本次记录内，请重新选择。")
    o["scopeText"] = (
        ("仅勾选" if scope == "selected" else "筛选结果") + " · " + str(len(chosen)) + " 个订阅账号"
    )
    for model in o.get("models", []):
        model["accounts"] = [v for v in model["accounts"] if v["key"] in chosen]
        for t in ("day", "recent"):
            model[t] = {
                k: sum(r[t][k] for r in model["accounts"]) for k in ("n", "ok", "fail", "cancel", "e503")
            }
    o["models"] = [v for v in o.get("models", []) if v["accounts"]]
    for j, b in enumerate(o.get("days", [])):
        for k in ("n", "ok", "fail", "cancel", "hits"):
            b[k] = sum(r["days"][j][k] for r in o["rows"])
    for k in (
        "service",
        "diag",
        "observed",
        "overall",
        "trend",
        "errors",
        "unique",
        "planSha",
        "alerts",
        "sessionUsage",
    ):
        o.pop(k, None)
    o["notes"] = [o["scopeText"]]
    o["canApply"] = False
    with tempfile.TemporaryDirectory(prefix="filtered-", dir=HOME) as td:
        dest = Path(td)
        write(dest / "panel.json", o)
        return xlsx(dest, sanitized=True, local=local)


def recovery_counts(stats):
    """Only anonymous, verified counts cross the scheduler boundary."""
    return {target: stats[source] for source, target in (
        ("checked", "reauthChecked"), ("cleared", "reauthCleared"),
        ("unverified", "reauthUnverified"), ("pending", "reauthPending"),
    ) if type(stats.get(source)) is int and stats[source] >= 0}


def operation_error(exc, stage, stats=None, message="本轮核验未完成，请核对当前状态。"):
    counts = dict(stats or {})
    counts.update(getattr(exc, "stats", None) or {})
    return Problem(str(exc) if isinstance(exc, Problem) else message,
                   getattr(exc, "code", "operation_failed"),
                   stage=getattr(exc, "stage", "") or stage, stats=counts)


def check_recovery(progress, origin):
    """Only explicit full-sync entry points call this while holding exclusive()."""
    require_write()
    need(
        origin in ("manual", "scheduled") and CLI.is_file() and DB.is_file(),
        "授权检测入口或本机组件不可用。",
    )
    criteria_now()
    progress("核验需要重新授权的账号，仅对缺少恢复证据的候选查询额度")
    try:
        stats, ids = loadmod("clear-cockpit-reauth-tags")["execute_panel"](CLI, PRIV)
    except Exception as exc:
        raise Problem("授权核验未完成。请先只读评估核对现有标签，未继续写入评级。",
                      "verification_failed", stage="authorization",
                      stats=recovery_counts(getattr(exc, "stats", None) or {})) from exc
    stats.update(at=clock(time.time()), source=origin)
    try:
        write(HOME / "recovery-last.json", dict(stats=stats, keys=[code(i) for i in ids]))
    except Exception as exc:
        raise Problem(
            f"已确认清除 {stats['cleared']} 个授权标签，但未能保存检测记录。请先只读复核。",
            "receipt_failed", stage="receipt", stats=recovery_counts(stats),
        ) from exc
    return stats


def quick_recovery(progress=lambda s: None, origin="scheduled"):
    """The opted-in scheduler checks tagged accounts without a full assessment."""
    require_write()
    stats = check_recovery(progress, origin)
    if stats["cleared"]:
        # A fresh rating plan is needed only after confirmed recovery changed a tag.
        try:
            panel = sync_ratings(progress, origin, stats)
            stats["synced"] = panel["syncResult"]["changed"]
        except Exception as exc:
            raise operation_error(exc, "assessment", recovery_counts(stats)) from exc
    return stats


def resolve_pending_recovery(expected, progress=lambda s: None):
    """Use a one-use preview to build a new plan for interrupted clearing."""
    require_write()
    need(isinstance(expected, str) and bool(expected), "请先重新预览待核实账号。")
    progress("重新读取未完成清标的账号，核对最新授权证据")
    try:
        stats, ids = loadmod("clear-cockpit-reauth-tags")["execute_panel"](
            CLI, PRIV, expected=expected, retry_pending=True)
    except Exception as exc:
        raise Problem("未完成清标的重新核验未通过，请刷新并核对当前状态。",
                      "verification_failed", stage="recovery",
                      stats=recovery_counts(getattr(exc, "stats", None) or {})) from exc
    stats.update(at=clock(time.time()), source="manual")
    try:
        write(HOME / "recovery-last.json", dict(stats=stats, keys=[code(i) for i in ids]))
        if stats["cleared"]:
            sync_ratings(progress, "manual", stats)
        else:
            collect(progress)
    except Exception as exc:
        raise operation_error(exc, "receipt", recovery_counts(stats)) from exc
    return stats


def add_recovery(panel):
    """Keep the most recent completed check visible through read-only refreshes."""
    path = HOME / "recovery-last.json"
    if not path.is_file():
        return
    info = read(path)
    stats = info["stats"]
    cleared = set(info["keys"])
    need(
        stats["source"] in ("manual", "scheduled")
        and len(cleared) == stats["cleared"]
        and all(
            type(stats[k]) is int and stats[k] >= 0
            for k in ("checked", "cleared", "stillRequired", "unverified", "pending")
        )
        and stats["checked"]
        == sum(stats[k] for k in ("cleared", "stillRequired", "unverified", "pending")),
        "最近一次授权核验记录不完整。",
    )
    panel["recovery"] = {
        k: stats[k]
        for k in ("at", "source", "checked", "cleared", "stillRequired", "unverified", "pending")
    }
    for row in panel["rows"]:
        row["lastCleared"] = row["key"] in cleared


def floor_targets(before):
    """Target only native in-pool subscriptions. Keep the higher floor and every weekly setting."""
    return [
        a
        for a in before["accounts"]
        if a["memberId"] and a["plan"] != "API_KEY" and type(a["hourly"]) is int and 0 <= a["hourly"] < 20
    ]


def review_and_sync(progress=lambda s: None, origin="manual"):
    """Never reuse a pre-recovery rating plan or repeat an ambiguous write."""
    require_write()
    criteria_now()
    floors = 0
    recovery = check_recovery(progress, origin)
    try:
        return sync_ratings(progress, origin, recovery, floors)
    except Exception as exc:
        if recovery["cleared"]:
            raise Problem(
                f"已核验并清除 {recovery['cleared']} 个授权标签，后续评级未完成。请先只读评估核对。",
                getattr(exc, "code", "operation_failed"),
                stage=getattr(exc, "stage", "") or "assessment",
                stats={**recovery_counts(recovery), **(getattr(exc, "stats", None) or {})},
            ) from exc
        raise operation_error(exc, "assessment", recovery_counts(recovery)) from exc


def sync_ratings(progress, origin, recovery, floors=0):
    try:
        panel = collect(progress)
    except Exception as exc:
        raise operation_error(exc, "assessment", recovery_counts(recovery)) from exc
    progress("核对六类管理标签与授权证据")
    ops = addon("label_ops")
    try:
        count = ops["sync_all"](globals(), panel, origin, progress)
    except Exception as exc:
        raise operation_error(exc, "labels", recovery_counts(recovery)) from exc
    if count:
        progress("已回读标签，正在复核最新账号状态")
        try:
            final = collect(progress)
        except Exception as exc:
            raise Problem("写入已核验，但后续复核未完成。请先只读评估，勿重复提交。",
                          "partial_write", stage="readback",
                          stats={**recovery_counts(recovery), "synced": count}) from exc
    else:
        final = panel
    pending = sum(bool(r["change"]) for r in final["rows"])
    result = dict(
        changed=count,
        remaining=pending,
        source=origin,
        previewId=panel["id"],
        floorRaised=floors,
        floorPending=final["floorPending"],
        reauthChecked=recovery["checked"],
        reauthCleared=recovery["cleared"],
        reauthUnverified=recovery["unverified"],
        reauthPending=recovery["pending"],
    )
    if count:
        # One follow-up snapshot per write. Never loop on drifting metrics or reapply a prior plan.
        if final.get("locked"):
            raise Problem("标签已回读，后续评估预检未通过。请重新只读评估。",
                          "partial_write", stage="readback",
                          stats={**recovery_counts(recovery), "synced": count})
    final["syncResult"] = result
    try:
        write(choose(final["id"]) / "panel.json", final)
    except Exception as exc:
        raise Problem("标签已核验，但未能保存本轮同步回执。", "receipt_failed",
                      stage="receipt", stats={**recovery_counts(recovery), "synced": count}) from exc
    return final


def sync_message(panel):
    info = panel["syncResult"]
    body = f"授权核验 {info['reauthChecked']} 个，恢复并清标 {info['reauthCleared']} 个。"
    if info["reauthUnverified"]:
        body += f"证据不足 {info['reauthUnverified']} 个，保留标签。"
    if info["reauthPending"]:
        body += f"上次写入待核实 {info['reauthPending']} 个，已跳过。"
    body += (
        f"已同步并核对 {info['changed']} 个账号的管理标签。" if info["changed"] else "六类评级无需变更。"
    )
    body += "本次未修改额度下限。"
    if info["floorPending"]:
        body += f"仍有 {info['floorPending']} 个未达 20%，请在 Cockpit 中核对。"
    if info["remaining"]:
        body += f"复核时另有 {info['remaining']} 项新建议，未重复写入。"
    return body


def collect(report_progress=lambda s: None):
    policy = criteria_now()
    report_progress("核对 Cockpit 成员和服务设置")
    need(
        CLI.is_file(),
        "未找到 Cockpit CLI。请在 Cockpit 设置中安装命令行工具，或设置 COCKPIT_CLI 为程序绝对路径。",
    )
    need(DB.is_file(), "未找到本机服务日志。请检查 Cockpit 的 Codex API 服务是否已生成日志。")
    before = roster()
    ids = [a["id"] for a in before["accounts"] if a["plan"] != "API_KEY"]
    need(ids and len(ids) == len(set(ids)), "订阅名单为空或重复。")
    guard = loadmod("cockpit-quota-guard")
    end = int(time.time())
    notes = []
    key = stamp()
    HIST.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="review-", dir=HOME) as td:
        tmp = Path(td)
        write(tmp / "ids.json", ids)
        write(tmp / "before.json", before)
        pool = meta("read-pool")
        au = meta("read-meta", tmp / "ids.json")
        auth = {r["id"]: r for r in au["rows"]}
        need(len(auth) == len(ids) and set(auth) == set(ids), "授权元数据范围与订阅清单不一致。")
        write(tmp / "pool.json", pool)
        write(tmp / "meta.json", au)
        report_progress("读取本机额度缓存和订阅日期")
        with ThreadPoolExecutor(max_workers=4) as workers:
            qs = dict(zip(ids, workers.map(guard["read_quota"], [(i, False, 0, 0) for i in ids])))
        exps = {}
        if (ROOT / "cockpit-panel-expiry.py").exists():
            try:
                exps = json.loads(tool("cockpit-panel-expiry", "--ids", tmp / "ids.json"))
                need(set(exps) == set(ids), "日期清单变化。")
            except Exception:
                exps = {}
                notes.append("订阅日期读取未通过校验，本轮标为未知。")
        else:
            notes.append("本机未提供可核验的订阅日期，已标为未知。")
        end = int(time.time())
        periods = [clock(end - x) for x in (86400, 18000, 0)]
        report_progress("汇总 24 小时请求和 5 小时同档首发")
        rel = loadmod("cockpit-service-reliability")
        opts = SimpleNamespace(
            cli=str(CLI),
            db=DB,
            start=periods[0],
            since=periods[1],
            end=periods[2],
            all_imported=True,
            cached_quota=None,
            model=MODEL,
            effort=EFFORT,
            allow_partial_diagnostics=True,
            refresh_labels=False,
            out=tmp / "report.json",
            html=None,
        )
        snap = rel["capture"](opts)
        rep = rel["analyze"](snap, opts)
        rr = {r["accountId"]: r for r in rep["accounts"]}
        need(rep["periods"] == periods and len(rr) == len(before["accounts"]), "日志窗口或账号数量不一致。")
        serv, spaces = extra_stats(snap["end"], snap["start"])
        old = json.loads(
            tool(
                "cockpit-api-service-stats",
                "--cli",
                CLI,
                "--threshold",
                "0",
                "--through-ms",
                str(end * 1000 - 1),
                "--json",
            )
        )
        counts = {v["account_id"]: v["overload_attempts"] for v in old["rows"]}
        config = read(DB.with_name("codex_local_access.json"))
        affinity = config.get("sessionAffinity")
        rules = len(config.get("customRoutingRules") or [])
        affinity_ms = config.get("sessionAffinityTtlMs")
        del config
        report_progress("按原有规则预览标签，验证成员和授权")
        baseline = HOME / "baseline.json"
        previous = read(baseline) if baseline.exists() else before
        write(tmp / "previous.json", previous)
        write(tmp / "criteria.json", policy)
        planpath = tmp / "plan.json"
        decisions = {}
        changes = set()
        verified = False
        locked = ""
        try:
            tool(
                "plan-cockpit-member-labels",
                "--all-members",
                "--allow-verified-gaps",
                "--criteria",
                tmp / "criteria.json",
                "--before",
                tmp / "before.json",
                "--previous",
                tmp / "previous.json",
                "--meta",
                tmp / "meta.json",
                "--report",
                tmp / "report.json",
                "--pool",
                tmp / "pool.json",
                "--out",
                planpath,
                "--audit",
                tmp / "audit.json",
            )
            audit = read(tmp / "audit.json")
            plan = read(planpath)
            decisions = {v["accountId"]: v for v in audit["decisions"]}
            changes = {v["accountId"] for v in plan["rows"]}
            need(len(changes) == audit["summary"]["changed"], "预览条数不一致。")
            if changes:
                tagcheck(planpath, digest(planpath))
                verified = True
        except Problem as e:
            locked = str(e)
            notes.append("标签写入已锁定。" + locked)
        if not decisions:
            locked = locked or "标签计划未通过校验。"
        need(same(before, roster()) and pool == meta("read-pool"), "评估中标签或配置变化，请重新评估。")
        rows = []
        buckets = [
            dict(t=clock(end - 86400 + i * 3600)[11:16], n=0, ok=0, cancel=0, fail=0, hits=0)
            for i in range(24)
        ]
        subs = {a["memberId"] or a["id"] for a in before["accounts"] if a["plan"] != "API_KEY"}
        for l in snap["logs"]:
            if l["a"] in subs:
                b = buckets[(l["t"] - snap["start"]) // 3600000]
                b["n"] += 1
                b["ok" if l["ok"] else "cancel" if l["status"] == 499 else "fail"] += 1
        for l in snap["ov"]:
            if l["a"] in subs:
                buckets[(l["t"] - snap["start"]) // 3600000]["hits"] += 1
        for a in before["accounts"]:
            if a["plan"] == "API_KEY":
                continue
            i = a["id"]
            mid = a["memberId"] or i
            r = rr[mid]
            d = r["day"]
            rc = r["recent"]
            q = qs[i]
            ad = auth[i]
            need(
                r["email"] == a["email"] and r["plan"] == a["plan"] and ad["tags"] == a["tags"],
                "账号身份或标签变化。",
            )
            tag = "、".join(t for t in a["tags"] if t in LABELS) or "未分级"
            decision = decisions.get(i, {})
            reason = decision.get("reason") or (
                "等待专门的授权恢复核验" if "需要重新" in tag else locked or "保留原标签"
            )
            if reason == "Cockpit requires_reauth 明确为 true":
                reason = "本机授权记录明确要求重新授权"
            value = exps.get(i)
            ex = value.get("expires") if isinstance(value, dict) else value
            if not isinstance(ex, (int, float)) or not 0 < ex < 32503680000:
                ex = None
            exp = expiry_bucket(ex, end)
            space = a["space"] if a["plan"] == "Team" else "个人空间"
            sk = (value.get("spaceKey") if isinstance(value, dict) else None) or spaces.get(mid)
            status = q.get("status", "unavailable")
            qsafety, _, _ = guard["inspect_quota"](q, a["hourly"] or 0, a["weekly"] or 0, end)
            if status == "available" and qsafety == "缓存过期":
                status = "stale"
            elif status == "available" and qsafety == "待核实":
                status = "unavailable"
            data = q.get("data") or {}
            h = data.get("hourly") or {}
            w = data.get("weekly") or {}
            pct = lambda t: t.get("remainingPercent") if guard["pct"](t.get("remainingPercent")) else None
            valid = bool(
                before["enabled"]
                and a["memberId"]
                and not a["paused"]
                and not ad["requires_reauth"]
                and exp != "已到期"
                and status == "available"
                and qsafety == guard["READY"]
                and "需要重新" not in tag
            )
            rows.append(
                dict(
                    key=code(i),
                    email=a["email"],
                    plan=a["plan"],
                    space=space,
                    spaceKey=sk or code("name:" + space) if a["plan"] == "Team" else code(i),
                    spaceKnown=bool(sk) or a["plan"] == "Plus",
                    member=bool(a["memberId"]),
                    paused=bool(a["paused"]),
                    auth=ad["requires_reauth"],
                    tag=tag,
                    suggest=decision.get("label", tag),
                    reason=reason,
                    change=i in changes,
                    status=status,
                    quotaCheck=qsafety,
                    updated=clock(q.get("updatedAt")),
                    credits=data.get("resetCreditsAvailable"),
                    h=pct(h) if h.get("windowMinutes") == 300 else None,
                    w=pct(w) if w.get("windowMinutes") == 10080 else None,
                    floor=a["hourly"],
                    wfloor=a["weekly"],
                    hr=clock(h.get("resetAt")),
                    wr=clock(w.get("resetAt")),
                    expires=clock(ex),
                    expiry=exp,
                    eligible=valid,
                    n=d["n"],
                    ok=d["success"],
                    fail=d["failed"],
                    cancel=d["cancel"],
                    hits=r["dayOverloads"],
                    lifetime=counts.get(mid, 0),
                    first=rc["n"],
                    hit=rc["hit"],
                    recover=rc["recover"],
                    median=d["totalMedian"],
                    fixed=r["dayFixed"]["n"],
                    fixedFail=r["dayFixed"]["failed"],
                    recentFail=rc["after"]["failed"],
                    last=r["lastLog"],
                )
            )

        need(
            len(set(r["key"] for r in rows)) == len(ids)
            and all(r["n"] == r["ok"] + r["fail"] + r["cancel"] for r in rows),
            "请求与账号合计未通过核验。",
        )
        for k in ["n", "ok", "fail", "cancel", "hits"]:
            need(sum(r[k] for r in rows) == sum(b[k] for b in buckets), "分时与逐户口径不一致。")
        # Without a unique log identifier only merge by name if that name maps to a single known workspace.
        for name in set(v["space"] for v in rows if v["plan"] == "Team"):
            group = [v for v in rows if v["plan"] == "Team" and v["space"] == name]
            known = sorted({v["spaceKey"] for v in group if v["spaceKnown"]})
            for v in group:
                if len(known) == 1 and not v["spaceKnown"]:
                    v["spaceKey"] = known[0]
                if len(known) > 1:
                    v["space"] += (
                        (" · " + str(known.index(v["spaceKey"]) + 1)) if v["spaceKnown"] else " · 待核实"
                    )
        if any(not v["spaceKnown"] for v in rows):
            notes.append("缺少唯一空间标识的 Team 账号按显示名称归类，详见空间页。")
        diag = rep["firstAttemptCoverage"]
        if diag["fixedObserved"] < diag["fixedTotal"]:
            notes.append("同档首发有未保留的诊断，缺失部分不推断首发账号。")
        if any(r["status"] == "failed" for r in rows):
            notes.append("部分本机额度读取失败，未计入初筛。")
        reg = rep["segments"]["regular"]
        installed = patch_status()
        panel = dict(
            id=key,
            at=periods[2],
            start=periods[0],
            since=periods[1],
            apiKeys=len(before["accounts"]) - len(ids),
            route=before["routingStrategy"],
            affinity=affinity,
            enabled=before["enabled"],
            patch=bool(installed),
            fairPatch=installed in ("fair", "band15", "coverage"),
            idleGap=15 if installed == "band15" else 0,
            rules=rules,
            coveragePatch=installed == "coverage",
            floorPending=len(floor_targets(before)),
            rows=rows,
            service=serv,
            trend=buckets,
            notes=notes,
            canApply=verified and not locked,
            locked=locked,
            diag=diag,
            model=opts.model,
            effort=opts.effort,
            observed=rep["recentDiag"],
            overall=reg["day"],
            errors=reg["dayErrors"],
            unique=reg["dayUnique"],
            lifetimeStart=clock((old.get("first_seen_ms") or 0) / 1000),
            planSha=digest(planpath) if verified else "",
            epoch=end,
        )
        report_progress("按模型和推理档位核对近 5 小时、24 小时与 7 天日志")
        panel.update(version=2, criteria=policy, scopeText="全部订阅账号 · " + str(len(rows)) + " 个")
        addon("metrics")["enrich"](panel, before, snap, DB)
        enrich_status(panel, auth, policy, before, rr)
        add_recovery(panel)
        pool_ids = {a["memberId"] for a in before["accounts"] if a["plan"] != "API_KEY" and a["memberId"]}
        usage = session_usage(snap["end"], pool_ids, affinity_ms, DB) if affinity else None
        if usage and usage["total"] == sum(
            x["t"] >= snap["since"] and x["a"] in pool_ids for x in snap["logs"]
        ):
            panel["sessionUsage"] = usage
        report_progress("核对汇总并保存本机历史")
        dest = HIST / key
        dest.mkdir()
        write(dest / "before.json", before)
        if verified:
            write(dest / "plan.json", read(planpath))
            panel["planSha"] = digest(dest / "plan.json")
        write(dest / "summary.json", summary(panel))
        if not baseline.exists():
            write(baseline, before)
        write(dest / "panel.json", panel)
        return panel


def summary(o):
    rows = o["rows"]
    return dict(
        id=o["id"],
        at=o["at"],
        size=len(rows),
        member=sum(v["member"] for v in rows),
        eligible=sum(v["eligible"] for v in rows),
        auth=sum(v["auth"] for v in rows),
        changes=sum(v["change"] for v in rows),
        **{k: sum(v[k] for v in rows) for k in ["n", "ok", "fail", "cancel", "hits"]},
    )


def history_list():
    result = [read(p / "summary.json") for p in history()]
    if (HOME / "prior-summary.json").exists():
        result.append(read(HOME / "prior-summary.json"))
    keys = "id at size member eligible auth changes n ok fail cancel hits".split()
    return [{k: item.get(k) for k in keys} for item in result]


def import_prior(folder):
    before = read(folder / "after.json")
    rep = read(folder / "report.json")
    audit = read(folder / "post-meta.json")
    need(
        set(r["accountId"] for r in rep["accounts"])
        == {a["memberId"] or a["id"] for a in before["accounts"]},
        "历史名册与报告不符。",
    )
    reg = rep["segments"]["regular"]
    d = reg["day"]
    prev = dict(
        id="prior",
        at=rep["periods"][2],
        size=reg["count"],
        member=reg["members"],
        eligible=None,
        auth=sum(bool(v["requires_reauth"]) for v in audit["rows"]),
        changes=None,
        n=d["n"],
        ok=d["success"],
        fail=d["failed"],
        cancel=d["cancel"],
        hits=reg["dayOverloads"],
    )
    if not (HOME / "baseline.json").exists():
        write(HOME / "baseline.json", before)
    if not (HOME / "prior-summary.json").exists():
        write(HOME / "prior-summary.json", prev)


def xlsx(p, out=None, sanitized=False, local=False):
    if out is None:
        folder = HOME / "exports"
        folder.mkdir(exist_ok=True)
        out = folder / ("Cockpit_账号评估_" + stamp() + ".xlsx")
    need(not out.exists() and out.suffix.lower() == ".xlsx", "请指定不存在的 .xlsx 文件。")
    with tempfile.TemporaryDirectory(prefix="export-private-", dir=HOME) as scratch:
        name = Path(scratch) / "export.json"
        o = read(p / "panel.json")
        if not sanitized:
            o = safe_view(o, local)
        o.pop("planSha", None)
        write(name, o)
        tool(
            "cockpit-panel-excel",
            "--input",
            name,
            "--output",
            out,
            *(["--include-identities"] if local else []),
            seconds=180,
        )
    need(out.is_file() and out.stat().st_size > 1000, "Excel 未生成。")
    return out


def recovery_probe(snapshot):
    """Local read only. Return anonymous keys for changes since this snapshot."""
    # A passive UI probe must not take the scheduler's write lock.
    if BUSY.locked():
        return dict(available=False)
    path = choose()
    if snapshot != path.name:
        return dict(newer=True)
    o = read(path / "panel.json")
    if o.get("version") != 2:
        return dict(available=False)
    rows = {r["key"]: r for r in o["rows"]}
    before = read(path / "before.json")
    tag = "需要重新授权"
    selected = {
        a["id"]: rows[code(a["id"])]
        for a in before["accounts"]
        if a["plan"] != "API_KEY" and tag in a["tags"]
    }
    if not selected:
        return dict(available=True, changed=[], candidates=[], checked=0)
    with tempfile.TemporaryDirectory(prefix="auth-probe-", dir=HOME) as directory:
        ids = Path(directory) / "ids.json"
        write(ids, list(selected))
        records = meta("read-meta", ids)["rows"]
    need(
        len(records) == len(selected) and {r["id"] for r in records} == set(selected),
        "本机授权名单已变化，请重新评估。",
    )
    alias = PRIV["aliaser"](HOME)
    changed = []
    candidates = []
    for record in records:
        prior = selected[record["id"]]
        state = record["requires_reauth"]
        need(type(state) is bool and type(record["reauth_clear_candidate"]) is bool, "本次授权状态不可用。")
        key = alias(prior["key"])
        if tag not in record["tags"] or state != prior["auth"]:
            changed.append(key)
        if tag in record["tags"] and not state and record["reauth_clear_candidate"]:
            candidates.append(key)
    if choose().name != snapshot:
        return dict(newer=True)
    if BUSY.locked():
        return dict(available=False)
    return dict(available=True, changed=changed, candidates=candidates, checked=len(records))


def packet(k=None, offline=False, local=False):
    recs = history_list()
    if not recs:
        return dict(data=None, history=[], writesEnabled=WRITES_ENABLED and not offline)
    p = choose(k)
    o = read(p / "panel.json")
    # Only compare a verified batch with its own preview. No inference from two arbitrary snapshots.
    batch = o.get("syncResult") or {}
    preview = batch.get("previewId", "")
    if "reauthChecked" in batch and re.fullmatch(r"\d{8}-\d{6}-\d{6}", preview):
        if not batch["changed"]:
            batch["reauthAdded"] = 0
        elif (HIST / preview / "applied.json").is_file() and (HIST / preview / "panel.json").is_file():
            prior = read(HIST / preview / "panel.json")
            added = {
                r["key"]
                for r in prior["rows"]
                if r["change"]
                and r["auth"]
                and r["suggest"] == "需要重新授权"
                and "需要重新授权" not in r["tag"].split("、")
            }
            for row in o["rows"]:
                row["lastAdded"] = row["key"] in added and "需要重新授权" in row["tag"].split("、")
            batch["reauthAdded"] = sum(r["lastAdded"] for r in o["rows"])
    o["canApply"] = bool(
        WRITES_ENABLED
        and o.get("version") == 2
        and o.get("criteria") == criteria_now()
        and o["canApply"]
        and not offline
        and p.name == recs[0]["id"]
        and not (p / "write-intent.json").exists()
        and 0 <= time.time() - o["epoch"] <= 900
    )
    o["written"] = (p / "applied.json").exists()
    o["needsCheck"] = (p / "write-intent.json").exists() and not o["written"]
    o = safe_view(o, local and not offline)
    if offline or not WRITES_ENABLED:
        o.pop("planSha", None)
    result = dict(data=o, history=recs)
    if not offline:
        rules = criteria_now()
        result.update(
            criteria=rules,
            criteriaHash=saved_note(rules),
            defaults=defaults(),
            recoveryEnabled=True,
            writesEnabled=WRITES_ENABLED,
        )
    return result


def html_page(data=None):
    page = (ASSETS / "index.html").read_text(encoding="utf-8")
    js = (
        (ASSETS / "app.js").read_text(encoding="utf-8")
        + "\n"
        + (ASSETS / "tag_emails.js").read_text(encoding="utf-8")
        + "\n"
        + (ASSETS / "reauth.js").read_text(encoding="utf-8")
        + "\n"
        + (ASSETS / "v2.js").read_text(encoding="utf-8")
    )
    css = (
        (ASSETS / "style.css").read_text(encoding="utf-8")
        + "\n"
        + (ASSETS / "v2.css").read_text(encoding="utf-8")
    )
    initial = (
        "null"
        if data is None
        else json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    return (page.replace("/*STYLE*/", css).replace("/*APP*/", js)
            .replace("/*INITIAL*/", initial).replace("/*APP_VERSION*/", APP_VERSION))


def offline_file(path):
    need(path.suffix.lower() == ".html" and not path.exists(), "离线报告需要新的 .html 文件名。")
    path.write_text(html_page(packet(offline=True)), encoding="utf-8")


def email_action(exporter, session, args):
    """Only counts, tag names and domains leave previews. TXT bytes never enter history."""
    act = args["act"]
    required = {
        "emailTags": "list-local-tags",
        "emailPreview": "preview-tag-export",
        "emailTxt": "export-real-emails",
        "emailCredentialsTxt": "export-account-credentials",
        "emailCleanup": "clean-recovered-tag",
    }
    if act == "emailCleanup":
        require_write()
    if args.get("confirm") != required[act]:
        raise Problem("请先确认本次操作。", "confirmation_required")
    with exclusive():
        try:
            if act == "emailTags":
                return session.list_items(exporter["read_cockpit"]())
            if act == "emailPreview":
                if "domains" in args:
                    if "domain" in args:
                        return session.preview(args.get("keys"), args["domain"], domains=args["domains"])
                    return session.preview(args.get("keys"), domains=args["domains"])
                return session.preview(args.get("keys"), args.get("domain"))
            tag, picked = session.resolve(args.get("key"))
            if act == "emailCleanup" and (isinstance(tag, tuple) or picked.domain is not None):
                raise exporter["ExportError"]("清理标签请只选一个标签和全部后缀。", "selection_invalid")
            if act == "emailTxt":
                return exporter["email_bytes"](picked)
            if act == "emailCredentialsTxt":
                return exporter["export_credentials"](picked, tag)
        except exporter["ExportError"] as exc:
            raise Problem(str(exc), exc.code) from None
        need(act == "emailCleanup" and tag in exporter["CLEANUP_TAGS"]
             and picked.members and not picked.api_key_count, "此标签不支持单独清理。")
        # A change invalidates all the other previews, including overlapping groups.
        session.previews.clear()
        expected = {a.identifier: a.tags for a in picked.members}
        try:
            stats, _ = loadmod("clear-cockpit-reauth-tags")["execute_panel"](
                CLI, PRIV, tag=tag, expected=expected
            )
        except Exception:
            raise Problem("核验未完成，请先刷新并核对标签，不要重复提交。") from None
        return stats


def serve(auto_open, open_tag_emails=False):
    secret = secrets.token_urlsafe(32)
    exporter = loadmod("export-cockpit-tag-emails")
    email_session = exporter["EmailSession"]()
    reauth = reauth_module()

    def reauth_candidates():
        """Read only explicit reauthorization evidence and return anonymous candidates."""
        with exclusive():
            accounts = exporter["read_cockpit"]()
            members = [a for a in accounts if a.email is not None and not a.exclusion]
            need(len(members) <= 10000, "账号清单过大，无法读取授权状态。")
            if not members:
                return []
            with tempfile.TemporaryDirectory(prefix="reauth-ids-", dir=HOME) as td:
                ids_path = Path(td) / "ids.json"
                ids_path.write_text(
                    json.dumps([a.identifier for a in members], ensure_ascii=False),
                    encoding="utf-8",
                )
                observed = meta("read-meta", ids_path)
            rows = observed.get("rows") if isinstance(observed, dict) else None
            need(isinstance(rows, list), "授权元数据返回格式异常，无法读取授权状态。")
            need(all(isinstance(r, dict) and isinstance(r.get("id"), str) for r in rows),
                 "授权元数据记录格式异常，无法读取授权状态。")
            by_id = {r.get("id"): r for r in rows if isinstance(r, dict)}
            need(len(rows) == len(members) and len(by_id) == len(rows)
                 and all(a.identifier in by_id for a in members),
                 "授权元数据范围与账号清单不一致，无法判断需重新授权账号。")
            fresh = exporter["read_cockpit"]()
            before_names = sorted((a.identifier, a.email) for a in members)
            after_names = sorted((a.identifier, a.email) for a in fresh
                                 if a.email is not None and not a.exclusion)
            need(before_names == after_names,
                 "读取授权状态期间账号邮箱清单发生变化，请刷新后重试。")
            result = []
            for account in members:
                record = by_id[account.identifier]
                need(type(record.get("requires_reauth")) is bool
                     and type(record.get("reauth_recovered")) is bool,
                     "授权元数据缺少可核验的授权状态。")
                if record["requires_reauth"] and not record["reauth_recovered"]:
                    result.append({
                        "email": account.email,
                        "reason": "本机授权记录明确要求重新授权",
                    })
            return result

    HOME.mkdir(parents=True, exist_ok=True)
    reauth_aliaser = PRIV["aliaser"](HOME)
    reauth_manager = reauth.Manager(
        HOME, PRIV["seal"], PRIV["unseal"], reauth_candidates,
        lambda email: reauth_alias(email, reauth_aliaser),
    )
    last = [time.monotonic()]
    session_files = set()
    pending_preview = [None]
    state = {"busy": False, "step": "", "error": "", "result": "", "filename": ""}
    latch = Lock()

    def task(act, args):
        def progress(s):
            with latch:
                state["step"] = s

        result = ""
        error = ""
        filename = ""
        try:
            if act == "schedule":
                progress("正在核对本机定时评估任务")
                saved = configure_schedule_request(args)
                result = (
                    ("已更新定时评估和六类标签同步。" if saved["syncLabels"] else "已更新本机只读评估计划。")
                    if args["hours"]
                    else "已关闭定时评估。"
                )
            else:
                with exclusive():
                    if act == "review":
                        collect(progress)
                        result = "已完成只读评估，账号和配置均未改动。"
                    elif act == "reviewSync":
                        need(WRITES_ENABLED, "默认只读。请通过启动器显式开启写入后再执行同步。")
                        need(args.get("confirm") == "sync-all-reviewed-labels", "未确认同步管理标签。")
                        result = sync_message(review_and_sync(progress))
                    elif act == "pendingResolve":
                        stats = resolve_pending_recovery(args["pendingExpected"], progress)
                        result = (f"已重新核验：清标 {stats['cleared']} 个，"
                                  f"已完成协调 {stats.get('reconciled', 0)} 个，"
                                  f"仍待核实 {stats['pending']} 个。")
                    elif act in ("apply", "rollback", "criteria"):
                        result = dispatch_sensitive(act, args, progress)
                    elif act == "export":
                        progress("正在调用本机 Excel，保存后将重新打开验证")
                        local = args.get("identities") == "local-confirmed"
                        filename = export_subset(
                            choose(args.get("id")), args.get("keys"), args.get("scope"), local
                        ).name
                        session_files.add(filename)
                        result = (
                            "含完整邮箱的 Excel 已保存，请妥善保管。"
                            if local
                            else "匿名 Excel 已保存并通过检查。"
                        )
        except Problem as e:
            error = str(e)
        except Exception as e:
            error = (
                "未完成操作（" + type(e).__name__ + "）。请确认本机 Cockpit 已启动、配置可读取，稍后重试。"
            )
        with latch:
            state.update(busy=False, step="", error=error, result=result, filename=filename)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, code, body, mime="application/json; charset=utf-8", attachment=False, counts=None, total=None):
            if isinstance(body, dict):
                body = json.dumps(body, ensure_ascii=False)
            if isinstance(body, str):
                body = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, private")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
            )
            if attachment:
                filename = (attachment if isinstance(attachment, str) else
                            "Cockpit-Emails.txt" if mime.startswith("text/plain") else "Cockpit-Review.xlsx")
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            if counts is not None:
                self.send_header("X-Cockpit-Missing-Password", str(counts.missing_password))
                self.send_header("X-Cockpit-Missing-2FA", str(counts.missing_2fa))
            if total is not None:
                self.send_header("X-Cockpit-Export-Count", str(total))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (ConnectionResetError, BrokenPipeError):
                pass

        def do_GET(self):
            if self.headers.get("Host") != host:
                return self.send(403, {})
            if self.path in ("/", "/?open=tag-emails"):
                return self.send(200, html_page(), "text/html; charset=utf-8")
            return self.send(404, {})

        def do_POST(self):
            if (
                self.headers.get("Host") != host
                or self.headers.get("Origin") != origin
                or self.path != "/api"
                or self.headers.get_content_type() != "application/json"
                or not secrets.compare_digest(self.headers.get("X-Panel", "").encode(), secret.encode())
            ):
                return self.send(403, {"error": "会话无效，请重新打开桌面快捷方式。", "code": "session_invalid"})
            try:
                n = int(self.headers.get("Content-Length", "0"))
                need(0 < n <= 1200256, "请求格式不正确。")
                args = json.loads(self.rfile.read(n))
                need(isinstance(args, dict), "请求格式不正确。")
                act = args.get("act")
                if act != "reauthImport":
                    need(n <= 262144, "请求格式不正确。")
                if act != "recoveryProbe":
                    last[0] = time.monotonic()
                if act == "load":
                    payload = packet(args.get("id"), local=args.get("identities") == "local-view")
                    payload["openTagEmails"] = open_tag_emails
                    payload["appVersion"] = APP_VERSION
                    return self.send(200, payload)
                if act == "runtimeStatus":
                    with exclusive():
                        result = runtime_status()
                    return self.send(200, result)
                if act == "reauthInfo":
                    return self.send(200, reauth_manager.info())
                if act == "reauthImport":
                    if args.get("confirm") != "import-login-accounts":
                        raise Problem("未确认导入登录账号。", "confirmation_required")
                    with latch:
                        need(not state["busy"], "评估或导出正在运行，请稍候。")
                        text = args.get("text")
                        need(type(text) is str, "导入内容格式不正确。")
                        result = reauth_manager.import_accounts(text, persist=args.get("persist", False))
                    return self.send(200, result if isinstance(result, dict) else reauth_manager.info())
                if act == "reauthClear":
                    if args.get("confirm") != "clear-login-accounts":
                        raise Problem("未确认清除登录账号。", "confirmation_required")
                    with latch:
                        need(not state["busy"], "评估或导出正在运行，请稍候。")
                        reauth_manager.clear_accounts()
                    return self.send(200, reauth_manager.info())
                if act == "reauthPreview":
                    with latch:
                        need(not state["busy"], "评估或导出正在运行，请稍候。")
                        mode = args.get("mode", "dropped")
                        result = reauth_manager.preview(mode=mode)
                    return self.send(200, result)
                if act == "reauthStart":
                    if args.get("confirm") != "start-account-login":
                        raise Problem("未确认启动账号登录。", "confirmation_required")
                    with latch:
                        need(not state["busy"], "评估或导出正在运行，请稍候。")
                        reauth_manager.start(args.get("nonce"))
                    return self.send(200, {"accepted": True})
                if act == "reauthStatus":
                    return self.send(200, reauth_manager.status())
                if act == "reauthCancel":
                    if args.get("confirm") != "cancel-account-login":
                        raise Problem("未确认取消账号登录。", "confirmation_required")
                    with latch:
                        reauth_manager.cancel()
                    return self.send(200, reauth_manager.status())
                if act == "reauthDownload":
                    if args.get("confirm") != "download-login-tokens":
                        raise Problem("未确认下载登录令牌。", "confirmation_required")
                    bundle = reauth_manager.download()
                    need(isinstance(bundle, (bytes, bytearray)), "登录令牌导出格式不正确。")
                    return self.send(200, bytes(bundle), "application/json; charset=utf-8",
                                     "cockpit-reauth-" + stamp() + ".json")
                if act == "enableWrite":
                    need(args.get("confirm") == "open-write-session", "请先确认开启本次标签写入。")
                    with latch:
                        need(not state["busy"], "当前操作尚未完成，请稍候。")
                    if WRITES_ENABLED:
                        return self.send(200, {"opened": False, "alreadyEnabled": True})
                    return self.send(200, addon("instance")["launch_write"](globals()))
                if act == "pendingPreview":
                    require_write()
                    with exclusive():
                        summary, expected = loadmod("clear-cockpit-reauth-tags")["preview_pending"](CLI, PRIV)
                    nonce = secrets.token_urlsafe(24)
                    with latch:
                        pending_preview[0] = dict(nonce=nonce, expected=expected, at=time.monotonic())
                    return self.send(200, dict(summary, nonce=nonce))
                if act in ("emailTags", "emailPreview", "emailTxt", "emailCredentialsTxt", "emailCleanup"):
                    if act == "emailCleanup":
                        with latch:
                            need(not state["busy"], "评估或导出正在运行，请稍候。")
                            need(not reauth_manager.status()["busy"], "登录操作正在运行，请稍候。")
                    result = email_action(exporter, email_session, args)
                    if act == "emailTxt":
                        return self.send(200, result, "text/plain; charset=utf-8",
                                         "cockpit-emails-" + stamp() + ".txt", total=result.count(b"\r\n"))
                    if act == "emailCredentialsTxt":
                        return self.send(200, result.contents, "text/plain; charset=utf-8",
                                         "cockpit-accounts-" + stamp() + ".txt", result, result.count)
                    return self.send(200, result)
                if act == "scheduleStatus":
                    return self.send(200, safe_status())
                if act == "recoveryProbe":
                    try:
                        probe = recovery_probe(args.get("id"))
                    except Exception:
                        probe = dict(available=False)
                    return self.send(200, probe)
                if act == "journal":
                    return self.send(200, {"entries": operations()})
                if act == "status":
                    with latch:
                        s = state.copy()
                    return self.send(200, s)
                if act == "download":
                    name = args.get("name", "")
                    need(
                        bool(re.fullmatch(r"Cockpit_账号评估_\d{8}-\d{6}-\d{6}\.xlsx", name)),
                        "文件名不正确。",
                    )
                    f = HOME / "exports" / name
                    need(
                        name in session_files and f.is_file() and not f.is_symlink(), "未找到已导出的文件。"
                    )
                    return self.send(
                        200,
                        f.read_bytes(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        True,
                    )
                if act in ("export", "apply", "review", "reviewSync", "rollback", "schedule", "criteria", "pendingResolve"):
                    if act in ("reviewSync", "apply", "rollback", "pendingResolve") or (
                        act == "schedule" and args.get("syncLabels") is True
                    ):
                        require_write()
                    if act == "reviewSync":
                        need(args.get("confirm") == "sync-all-reviewed-labels", "未确认同步管理标签。")
                    if act == "rollback":
                        need(
                            args.get("confirm") == "rollback-reviewed-labels"
                            and args.get("id")
                            and args.get("sha"),
                            "未确认回滚。",
                        )
                    if act == "apply":
                        need(
                            args.get("confirm") == "apply-reviewed-labels"
                            and args.get("id")
                            and args.get("sha"),
                            "未确认标签变更。",
                        )
                    if act == "export":
                        need(args.get("id"), "未选定评估记录。")
                    with latch:
                        need(not state["busy"], "评估或导出正在运行，请稍候。")
                        need(not reauth_manager.status()["busy"], "登录操作正在运行，请稍候。")
                        if act == "pendingResolve":
                            preview = pending_preview[0]
                            pending_preview[0] = None
                            need(args.get("confirm") == "recheck-pending-recovery"
                                 and preview is not None and type(args.get("nonce")) is str
                                 and secrets.compare_digest(preview["nonce"], args["nonce"])
                                 and 0 <= time.monotonic() - preview["at"] <= 300,
                                 "待核实清标预览已失效，请重新预览。")
                            args = {"pendingExpected": preview["expected"]}
                        state.update(busy=True, step="正在准备本机数据", result="", error="", filename="")
                    Thread(target=task, args=(act, args), daemon=False).start()
                    return self.send(200, {"accepted": True})
                raise Problem("未知操作。")
            except reauth.ReauthError as e:
                return self.send(400, {"error": str(e), "code": e.code})
            except Problem as e:
                return self.send(400, {"error": str(e), "code": e.code})
            except Exception:
                return self.send(400, {"error": "未能读取本机记录。"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 1
    host = "127.0.0.1:" + str(server.server_port)
    origin = "http://" + host
    link = origin + "/#" + secret
    instance = addon("instance") if auto_open else None
    lease = None
    renewed = time.monotonic()
    try:
        if instance:
            lease = instance["acquire"](globals(), "write" if WRITES_ENABLED else "read-only",
                                        endpoint=origin, secret=secret)
            link = lease.url
            if open_tag_emails:
                link = link.replace("/#", "/?open=tag-emails#", 1)
            webbrowser.open(link)
            if lease["reused"]:
                return
        else:
            print(link, flush=True)
        while (time.monotonic() - last[0] < 3600 or state["busy"]
               or reauth_manager.status()["busy"]):
            server.handle_request()
            if instance and time.monotonic() - renewed >= 60:
                instance["publish"](globals(), lease, ttl=3600)
                renewed = time.monotonic()
    finally:
        try:
            reauth_manager.close()
        except Exception:
            pass
        server.server_close()
        if instance and lease and lease["owner"]:
            instance["cleanup"](globals(), lease)


def install():
    from win32com.client import Dispatch

    shell = Dispatch("WScript.Shell")
    desktop = Path(shell.SpecialFolders("Desktop"))
    name = desktop / "Cockpit Review Panel.lnk"
    link = shell.CreateShortcut(str(name))
    target = Path(sys.executable).with_name("pythonw.exe")
    need(target.is_file(), "缺少本机 pythonw.exe。")
    if name.exists():
        need("cockpit-review-panel.py" in link.Arguments, "同名快捷方式已存在。")
    link.TargetPath = str(target)
    link.Arguments = '"' + str(Path(__file__).resolve()) + '" serve'
    link.WorkingDirectory = str(ROOT)
    link.Description = "Cockpit 账号评估 V2 · 默认只读，匿名展示"
    link.IconLocation = str(CLI.parent / "cockpit-tools.exe") + ",0"
    link.Save()
    need(
        name.exists() and "cockpit-review-panel.py" in shell.CreateShortcut(str(name)).Arguments,
        "桌面快捷方式核验失败。",
    )
    print("桌面快捷方式已核验。")


def main():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument(
        "action",
        choices=[
            "serve",
            "review",
            "review-sync",
            "review-only",
            "status",
            "export",
            "report",
            "install",
            "scheduled",
            "demo",
            "self-test",
        ],
        nargs="?",
        default="serve",
    )
    p.add_argument("--output", type=Path)
    p.add_argument("--no-open", action="store_true", help="仅用于本机测试，打印私有会话链接")
    p.add_argument(
        "--baseline", type=Path, help="首次 review 可导入同一工具的历史 after、report 和 post-meta 快照目录"
    )
    p.add_argument("--allow-write", action="store_true", help="显式允许本次进程的标签和授权写入")
    p.add_argument("--tag-emails", action="store_true", help="打开按标签导出邮箱窗口，不自动读取名册")
    args = p.parse_args()
    if args.tag_emails and args.action != "serve":
        p.error("--tag-emails 仅适用于 serve")
    set_write_permission(args.allow_write and args.action in ("serve", "review-sync"))
    if args.action == "self-test":
        tool("plan-cockpit-member-labels", "--self-test")
        tool("cockpit-quota-guard", "self-test")
        tool("clear-cockpit-reauth-tags", "--self-test")
        tool("export-cockpit-tag-emails", "--self-test")
        if BACKEND.is_file():
            call([BACKEND, "selftest"])
        with tempfile.TemporaryDirectory(prefix="cockpit-selftest-") as folder:
            target = Path(folder) / "demo.html"
            tool("demo-cockpit-review", "--output", target)
            need(target.is_file() and target.stat().st_size > 10000, "演示生成失败。")
        if sys.stdout:
            print("Offline checks passed.")
        return
    if args.action == "demo":
        if args.output is None:
            folder = HOME / "demo"
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / ("demo-" + stamp() + ".html")
        else:
            target = args.output.resolve()
        tool("demo-cockpit-review", "--output", target)
        if args.output is None and not args.no_open:
            webbrowser.open(target.as_uri())
        if sys.stdout:
            print(target)
        return
    if args.action == "review-sync":
        require_write()
    HOME.mkdir(exist_ok=True, parents=True)
    if args.action == "scheduled":
        try:
            status = addon("schedule")["run_scheduled"](globals())
        except Exception:
            status = 1
        raise SystemExit(status)
    if args.action == "serve":
        if WRITES_ENABLED:
            require_write()
        serve(not args.no_open, args.tag_emails)
        return
    if args.action == "install":
        install()
        return
    with exclusive():
        if args.action in ("review", "review-sync", "review-only"):
            if args.baseline:
                import_prior(args.baseline)
            o = review_and_sync() if args.action == "review-sync" else collect()
        elif args.action == "status":
            o = read(choose() / "panel.json")
        elif args.action == "export":
            print(xlsx(choose(), args.output))
            return
        else:
            need(args.output is not None, "缺少 --output。")
            offline_file(args.output)
            print(args.output)
            return
        o = safe_view(o)
        print(
            json.dumps(
                dict(
                    **summary(o),
                    sync=o.get("syncResult"),
                    service=o["service"],
                    quota=dict(Counter(r["status"] for r in o["rows"] if r["member"])),
                    expiry=dict(Counter(r["expiry"] for r in o["rows"])),
                    labels=dict(Counter(r["suggest"] for r in o["rows"])),
                    route=o["route"],
                    patch=o["patch"],
                    fairPatch=o.get("fairPatch", False),
                    idleGap=o.get("idleGap", 0),
                    notes=o["notes"],
                    version=o.get("version", 1),
                    modelGroups=len(o.get("models", [])),
                    alerts=o.get("alerts"),
                    days=len(o.get("days", [])),
                ),
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    try:
        main()
    except Exception as err:
        message = (
            str(err)
            if isinstance(err, Problem)
            else "操作未完成，请检查 Cockpit 或本机依赖。" + type(err).__name__
        )
        if sys.stderr is not None:
            print(message, file=sys.stderr)
        else:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, message, "Cockpit 账号评估", 16)
        sys.exit(1)
