# -*- coding: utf-8 -*-
"""Windows Task Scheduler support for the optional local assessment. Label synchronization is opt-in."""

from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import re
import secrets
import sys
import time
from types import SimpleNamespace
import traceback


HOURS = (1, 3, 6, 12, 24)
SETTINGS = "schedule.json"
RECEIPT = "scheduled-last.json"
QUICK_RECEIPT = "scheduled-recovery-last.json"
QUICK_MINUTES = 5
UNAVAILABLE = "Windows 任务计划程序不可用，或当前用户没有访问权限。"
CONFLICT = "已有同名 Windows 任务，无法核对为此面板的任务。"
MISMATCH = "面板设置与 Windows 计划任务不一致，请重新保存定时设置。"
SETTINGS_ERROR = "无法读取面板的定时设置。"
WRITE_ERROR = "无法保存面板的定时设置。"
CHANGE_ERROR = "Windows 未能更新面板的计划任务。请检查定时状态。"

TASK_TRIGGER_TIME = 1
TASK_ACTION_EXEC = 0
TASK_CREATE = 2
TASK_IGNORE_REGISTRATION_TRIGGERS = 0x20
TASK_LOGON_INTERACTIVE_TOKEN = 3
TASK_RUNLEVEL_LUA = 0
TASK_INSTANCES_IGNORE_NEW = 2

COUNT_FIELDS = (
    "accounts",
    "auth",
    "unavailableQuota",
    "expired",
    "expiring",
    "fail",
    "hits",
    "changes",
    "modelAlerts",
    "alerts",
)
RESULT_ERRORS = {
    "completed": "",
    "failed": "后台评估未完成，请在面板内手动评估。",
    "busy": "面板正在执行其他操作，本轮后台评估已跳过。",
}
NOTIFICATION_STATES = ("disabled", "not_needed", "submitted", "failed")
SYNC_FIELDS = (
    "synced", "reauthChecked", "reauthCleared", "reauthStillRequired",
    "reauthUnverified", "reauthPending", "floorRaised", "floorPending", "labelsPending",
    "fixedObserved", "fixedTotal",
)
STAT_ALIASES = dict(changed="synced", checked="reauthChecked", cleared="reauthCleared",
                    stillRequired="reauthStillRequired", unverified="reauthUnverified", pending="reauthPending")
STAGES = ("authorization", "assessment", "labels", "readback", "receipt", "quota", "recovery")
ERROR_CODES = ("operation_failed", "verification_failed", "partial_write", "write_pending", "busy",
               "permission_denied", "backend_unavailable", "receipt_failed")


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def _stamp(moment):
    return moment.astimezone().isoformat(timespec="seconds")


def _instant(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}", value):
        raise ValueError("Invalid timestamp")
    return datetime.fromisoformat(value)


def _sync_counts(data):
    result = {}
    if isinstance(data, dict):
        for name, value in data.items():
            field = STAT_ALIASES.get(name, name)
            if field in SYNC_FIELDS and type(value) is int and value >= 0:
                result[field] = value
    return result


def _settings(ctx):
    path = ctx["HOME"] / SETTINGS
    try:
        data = ctx["read"](path)
    except FileNotFoundError:
        return dict(token="", hours=0, notify=False)
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("token"), str)
        or not re.fullmatch(r"[0-9a-f]{32}", data["token"])
        or type(data.get("hours")) is not int
        or data["hours"] not in (0, *HOURS)
        or type(data.get("notify")) is not bool
        or type(data.get("syncLabels", False)) is not bool
        or not data["hours"]
        and (data["notify"] or data.get("syncLabels", False))
    ):
        raise ValueError(SETTINGS_ERROR)
    if "firstFullAt" in data:
        _instant(data["firstFullAt"])
    return data


def _last(ctx, filename=RECEIPT):
    try:
        data = ctx["read"](ctx["HOME"] / filename)
        at, status, notification = data["at"], data["status"], data["notification"]
        if status not in RESULT_ERRORS or notification not in NOTIFICATION_STATES:
            return None
        _instant(at)
        counts = {field: data[field] for field in COUNT_FIELDS if field in data}
        if filename == RECEIPT and status == "completed" and len(counts) != len(COUNT_FIELDS):
            return None
        if any(type(value) is not int or value < 0 for value in counts.values()):
            return None
        counts.update(_sync_counts(data))
        success = at if status == "completed" else data.get("lastSuccessAt")
        if success is not None:
            _instant(success)
        token = data.get("scheduleToken", "")
        return dict(
            at=at,
            status=status,
            notification=notification,
            error=RESULT_ERRORS[status],
            lastSuccessAt=success,
            stage=data.get("stage") if data.get("stage") in STAGES else None,
            code=data.get("code") if data.get("code") in ERROR_CODES else None,
            _token=token if isinstance(token, str) else "",
            **counts,
        )
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _current_sid():
    import win32api
    import win32con
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        return win32security.ConvertSidToStringSid(sid)
    finally:
        token.Close()


def _account_sid(account):
    import win32security

    if re.fullmatch(r"S-\d+(?:-\d+)+", account, re.IGNORECASE):
        return account.upper()
    sid, _, _ = win32security.LookupAccountName(None, account)
    return win32security.ConvertSidToStringSid(sid)


def _task_spec(ctx):
    root = ctx["ROOT"].resolve()
    executable = Path(sys.executable).absolute().with_name("pythonw.exe")
    sid = _current_sid()
    key = hashlib.sha256((sid + "\0" + os.path.normcase(str(root))).encode("utf-8")).hexdigest()[:16]
    return SimpleNamespace(
        name="Cockpit Review Panel " + key,
        root=str(root),
        sid=sid,
        path=str(executable),
        arguments=f'"{root / "cockpit-review-panel.py"}" scheduled',
    )


def _scheduler(operation, *args):
    import pythoncom
    from win32com.client import Dispatch

    pythoncom.CoInitialize()
    try:
        service = Dispatch("Schedule.Service")
        try:
            service.Connect()
            return operation(service, service.GetFolder("\\"), *args)
        except Exception as err:
            # Release COM proxies retained by unwound callback frames before ending this apartment.
            traceback.clear_frames(err.__traceback__)
            raise
        finally:
            del service
    finally:
        pythoncom.CoUninitialize()


def _get_task(folder, spec):
    import pywintypes

    try:
        return folder.GetTask(spec.name)
    except pywintypes.com_error as err:
        codes = [err.hresult & 0xFFFFFFFF]
        if err.excepinfo and isinstance(err.excepinfo[-1], int):
            codes.append(err.excepinfo[-1] & 0xFFFFFFFF)
        if 0x80070002 in codes:
            return None
        raise


def _marker(token):
    return "Cockpit Review Panel / local assessment / " + token


def _same_path(left, right):
    return os.path.normcase(left) == os.path.normcase(right)


def _owned(task, spec, token):
    if not token:
        return False
    definition = task.Definition
    if definition.RegistrationInfo.Description != _marker(token) or definition.Actions.Count != 1:
        return False
    action = definition.Actions.Item(1)
    principal = definition.Principal
    return (
        action.Type == TASK_ACTION_EXEC
        and _same_path(action.Path, spec.path)
        and action.Arguments == spec.arguments
        and _same_path(action.WorkingDirectory, spec.root)
        and principal.LogonType == TASK_LOGON_INTERACTIVE_TOKEN
        and principal.RunLevel == TASK_RUNLEVEL_LUA
        and _account_sid(principal.UserId or "") == spec.sid
    )


def _first_trigger(first_full, hours, sync):
    if sync:
        return first_full - timedelta(hours=hours) + timedelta(minutes=QUICK_MINUTES)
    return first_full


def _matches(task, hours, sync=False, first_full=None):
    if not hours or not task.Enabled:
        return False
    definition = task.Definition
    if definition.Triggers.Count != 1:
        return False
    trigger = definition.Triggers.Item(1)
    modern = first_full is not None
    if modern:
        boundary = trigger.StartBoundary
        if not isinstance(boundary, str):
            return False
        try:
            start = datetime.fromisoformat(boundary.replace("Z", "+00:00"))
        except ValueError:
            return False
        if start != _first_trigger(first_full, hours, sync):
            return False
    valid_intervals = [f"PT{hours}H", f"PT{hours * 60}M"]
    if modern and sync:
        valid_intervals = [f"PT{QUICK_MINUTES}M"]
    elif hours == 24:
        valid_intervals.append("P1D")
    return (
        trigger.Type == TASK_TRIGGER_TIME
        and bool(trigger.Enabled)
        and bool(trigger.StartBoundary)
        and not trigger.EndBoundary
        and trigger.Repetition.Interval in valid_intervals
        and not trigger.Repetition.Duration
        and bool(definition.Settings.StartWhenAvailable) == modern
        and not definition.Settings.WakeToRun
        and definition.Settings.MultipleInstances == TASK_INSTANCES_IGNORE_NEW
    )


def _definition(service, spec, token, hours, sync, first_full):
    definition = service.NewTask(0)
    definition.RegistrationInfo.Description = _marker(token)
    definition.Principal.UserId = spec.sid
    definition.Principal.LogonType = TASK_LOGON_INTERACTIVE_TOKEN
    definition.Principal.RunLevel = TASK_RUNLEVEL_LUA
    settings = definition.Settings
    settings.Enabled = True
    settings.AllowDemandStart = False
    settings.StartWhenAvailable = True
    settings.WakeToRun = False
    settings.DisallowStartIfOnBatteries = False
    settings.StopIfGoingOnBatteries = False
    settings.MultipleInstances = TASK_INSTANCES_IGNORE_NEW
    settings.ExecutionTimeLimit = "PT30M"
    trigger = definition.Triggers.Create(TASK_TRIGGER_TIME)
    first_tick = _first_trigger(first_full, hours, sync)
    trigger.StartBoundary = first_tick.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    trigger.Enabled = True
    trigger.Repetition.Interval = f"PT{QUICK_MINUTES}M" if sync else f"PT{hours}H"
    action = definition.Actions.Create(TASK_ACTION_EXEC)
    action.Path = spec.path
    action.Arguments = spec.arguments
    action.WorkingDirectory = spec.root
    return definition


def _create(folder, spec, definition):
    return folder.RegisterTaskDefinition(
        spec.name,
        definition,
        TASK_CREATE | TASK_IGNORE_REGISTRATION_TRIGGERS,
        spec.sid,
        None,
        TASK_LOGON_INTERACTIVE_TOKEN,
        None,
    )


def _remove_owned(folder, spec, token):
    current = _get_task(folder, spec)
    if current is not None:
        if not _owned(current, spec, token):
            raise ValueError(CONFLICT)
        folder.DeleteTask(spec.name, 0)


def get_status(ctx):
    """Read local consent and the corresponding registered Windows task."""
    last, quick = _last(ctx), _last(ctx, QUICK_RECEIPT)
    last_token = last.pop("_token") if last else ""
    quick_token = quick.pop("_token") if quick else ""
    state = dict(
        enabled=False, hours=0, notify=False, syncLabels=False, last=last, quick=quick,
        lastSuccessAt=last.get("lastSuccessAt") if last else None,
        nextRunAt=None, nextRecoveryAt=None, recoveryMinutes=0, available=True, error=""
    )
    try:
        settings = _settings(ctx)
    except (OSError, ValueError):
        return dict(state, error=SETTINGS_ERROR)
    try:
        spec = _task_spec(ctx)
        return _scheduler(_inspect_task, spec, settings, state, last_token, quick_token)
    except Exception:
        return dict(state, available=False, error=UNAVAILABLE)


def _next_slot(first, interval, previous):
    if previous is None or previous < first:
        return first
    return first + (1 + (previous - first) // interval) * interval


def _inspect_task(_service, folder, spec, settings, state, last_token, quick_token):
    task = _get_task(folder, spec)
    if task is not None and not _owned(task, spec, settings["token"]):
        return dict(state, error=CONFLICT)
    hours, sync = settings["hours"], settings.get("syncLabels", False)
    first = _instant(settings["firstFullAt"]) if "firstFullAt" in settings else None
    modern = first is not None
    if task is not None and _matches(task, hours, sync, first):
        next_full = next_quick = None
        if modern:
            last = _instant(state["last"]["at"]) if last_token == settings["token"] else None
            interval = timedelta(hours=hours)
            next_full = _stamp(_next_slot(first, interval, last))
            if sync:
                quick = _instant(state["quick"]["at"]) if quick_token == settings["token"] else None
                last_check = max((value for value in (last, quick) if value is not None), default=None)
                tick = timedelta(minutes=QUICK_MINUTES)
                next_quick = _stamp(_next_slot(_first_trigger(first, hours, sync), tick, last_check))
        else:
            native_next = getattr(task, "NextRunTime", None)
            if isinstance(native_next, datetime) and native_next.year >= 2000:
                next_full = _stamp(native_next)
        return dict(
            state,
            enabled=True,
            hours=hours,
            notify=settings["notify"],
            syncLabels=sync,
            nextRunAt=next_full,
            nextRecoveryAt=next_quick,
            recoveryMinutes=QUICK_MINUTES if modern and sync else 0,
            managedCadence=modern,
        )
    if task is not None or settings["hours"]:
        return dict(state, error=MISMATCH)
    return state


def configure(ctx, hours, notify, sync=False):
    """False is the historical default. Explicit None preserves the verified task's consent."""
    problem = ctx["Problem"]
    if (
        type(hours) is not int
        or hours not in (0, *HOURS)
        or type(notify) is not bool
        or sync is not None and type(sync) is not bool
        or not hours
        and (notify or sync)
    ):
        raise problem("请选择支持的定时间隔和提醒选项。")
    if sync:
        ctx["require_write"]()
    with ctx["exclusive"]():
        try:
            saved = _settings(ctx)
        except (OSError, ValueError):
            raise problem(SETTINGS_ERROR) from None
        try:
            spec = _task_spec(ctx)
            _scheduler(_configure_task, ctx, spec, saved, hours, notify, sync)
        except problem:
            raise
        except Exception:
            raise problem(UNAVAILABLE) from None
        return get_status(ctx)


def _save_settings(ctx, token, hours, notify, sync=False, first_full=None):
    settings = dict(token=token, hours=hours, notify=notify, syncLabels=sync)
    if first_full is not None:
        settings["firstFullAt"] = _stamp(first_full)
    try:
        ctx["write"](ctx["HOME"] / SETTINGS, settings)
    except OSError:
        raise ctx["Problem"](WRITE_ERROR) from None


def _configure_task(service, folder, ctx, spec, saved, hours, notify, sync=False):
    problem = ctx["Problem"]
    token = saved["token"]
    task = _get_task(folder, spec)
    if task is not None and not _owned(task, spec, token):
        raise problem(CONFLICT)
    saved_first = _instant(saved["firstFullAt"]) if "firstFullAt" in saved else None
    if sync is None:
        sync = bool(hours and saved.get("syncLabels"))
        if sync and (task is None or not _matches(task, saved["hours"], True, saved_first)):
            raise problem("无法确认原任务的同步授权，请明确选择是否启用定时同步。")
        if hours and not sync and task is not None and saved_first and not _matches(task, saved["hours"], False, saved_first):
            raise problem(MISMATCH)
    if not hours:
        if token:
            # Revoke consent before touching a potentially failing Windows task operation.
            _save_settings(ctx, token, 0, False)
        if task is not None:
            try:
                _remove_owned(folder, spec, token)
                if _get_task(folder, spec) is not None:
                    raise ValueError(CHANGE_ERROR)
            except Exception:
                raise problem("已关闭面板的后台评估授权，但 Windows 任务清理未通过核对。") from None
        return
    if not Path(spec.path).is_file() or not (Path(spec.root) / "cockpit-review-panel.py").is_file():
        raise problem("缺少本机 pythonw.exe 或面板脚本。")
    if task is not None and hours == saved["hours"] and saved_first and _matches(task, hours, sync, saved_first):
        _save_settings(ctx, token, hours, notify, sync, saved_first)
        return
    # The settings file is shared across versions. Commit a fresh token only
    # after registration so the old task remains authorized until the handover.
    new_token = secrets.token_hex(16)
    previous = None
    try:
        previous = task.Definition if task is not None else None
        first_full = _now() + timedelta(hours=hours)
        definition = _definition(service, spec, new_token, hours, sync, first_full)
        if previous is not None:
            _remove_owned(folder, spec, token)
        _create(folder, spec, definition)
        current = _get_task(folder, spec)
        if current is None or not _owned(current, spec, new_token) or not _matches(current, hours, sync, first_full):
            raise ValueError(CHANGE_ERROR)
        _save_settings(ctx, new_token, hours, notify, sync, first_full)
    except Exception as error:
        try:
            current = _get_task(folder, spec)
            if current is not None and _owned(current, spec, new_token):
                _remove_owned(folder, spec, new_token)
                current = _get_task(folder, spec)
            if previous is not None and current is None:
                _create(folder, spec, previous)
        except Exception:
            raise problem(CHANGE_ERROR) from None
        if isinstance(error, problem):
            raise
        raise problem(CHANGE_ERROR) from None


def _counts(panel):
    counts = dict.fromkeys(COUNT_FIELDS, 0)
    for row in panel["rows"]:
        auth = row["auth"] is True
        unavailable = row["status"] in ("stale", "failed", "unavailable")
        expired = row["expiry"] == "已到期"
        expiring = row["expiry"] == "24 小时内"
        model_alert = bool(row.get("modelAlerts"))
        fail, hits = row["fail"], row["hits"]
        if any(type(value) is not int or value < 0 for value in (fail, hits)):
            raise ValueError("Invalid assessment counts")
        counts["accounts"] += 1
        counts["auth"] += auth
        counts["unavailableQuota"] += unavailable
        counts["expired"] += expired
        counts["expiring"] += expiring
        counts["fail"] += fail
        counts["hits"] += hits
        counts["changes"] += row["change"] is True
        counts["modelAlerts"] += model_alert
        counts["alerts"] += bool(auth or unavailable or expired or expiring or model_alert or fail or hits)
    return counts


def _notification_text(receipt):
    if receipt["status"] == "failed":
        return "本轮后台评估失败 1 次。请打开面板检查。"
    updated = f"已核对更新 {receipt['synced']} 个账号标签。" if "synced" in receipt else ""
    if receipt.get("reauthCleared"):
        updated += f"授权恢复并清标 {receipt['reauthCleared']} 个。"
    if receipt.get("floorRaised"):
        updated += f"已补齐五小时下限 {receipt['floorRaised']} 个。"
    if receipt.get("floorPending"):
        updated += f"五小时下限待补 {receipt['floorPending']} 个。"
    if receipt.get("reauthPending"):
        updated += f"上次清标待核实 {receipt['reauthPending']} 个。"
    return (
        updated + f"涉及 {receipt['alerts']} 个账号，模型失败率预警 {receipt['modelAlerts']} 个，"
        f"请求失败 {receipt['fail']} 次，过载 {receipt['hits']} 次。请打开面板查看。"
    )


def _notify(receipt):
    import win32api
    import win32con
    import win32gui

    hwnd = win32gui.CreateWindow("STATIC", "", 0, 0, 0, 0, 0, 0, 0, win32api.GetModuleHandle(None), None)
    icon = win32gui.LoadIcon(0, win32con.IDI_APPLICATION)
    title = "Cockpit 账号评估"
    added = False
    try:
        nid = (hwnd, 1, win32gui.NIF_ICON | win32gui.NIF_TIP, 0, icon, title)
        win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, nid)
        added = True
        balloon = (
            hwnd,
            1,
            win32gui.NIF_INFO,
            0,
            icon,
            title,
            _notification_text(receipt),
            10000,
            title,
            win32gui.NIIF_WARNING,
        )
        win32gui.Shell_NotifyIcon(win32gui.NIM_MODIFY, balloon)
        # Keep the transient icon alive long enough for Explorer to present the balloon.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            win32gui.PumpWaitingMessages()
            time.sleep(0.1)
    finally:
        try:
            if added:
                win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (hwnd, 1))
        finally:
            win32gui.DestroyWindow(hwnd)


def _record(ctx, status, counts, notify=False, *, filename=RECEIPT, stage=None, code=None):
    previous = _last(ctx, filename)
    at = _stamp(_now())
    success = at if status == "completed" else (previous or {}).get("lastSuccessAt")
    receipt = dict(
        at=at,
        status=status,
        error=RESULT_ERRORS[status],
        notification="not_needed" if notify else "disabled",
        lastSuccessAt=success,
        scheduleToken=_settings(ctx)["token"],
        **counts,
    )
    if status == "failed":
        receipt.update(stage=stage, code=code)
    path = ctx["HOME"] / filename
    ctx["write"](path, receipt)
    if notify and (
        status == "failed" or counts.get("alerts") or counts.get("reauthPending") or counts.get("floorPending")
    ):
        try:
            _notify(receipt)
            receipt["notification"] = "submitted"
        except Exception:
            receipt["notification"] = "failed"
        ctx["write"](path, receipt)


def _run_due(ctx, state):
    quick = False
    if state.get("managedCadence"):
        now = _now()
        if now < _instant(state["nextRunAt"]):
            if not state["nextRecoveryAt"] or now < _instant(state["nextRecoveryAt"]):
                return 0
            quick = True
    filename = QUICK_RECEIPT if quick else RECEIPT
    notify = state["notify"] and not quick
    counts = {}
    stage = "recovery" if quick else "assessment"

    def progress(update):
        nonlocal stage
        if isinstance(update, dict):
            if update.get("stage") in STAGES:
                stage = update["stage"]
            counts.update(_sync_counts(update.get("stats")))

    try:
        if state.get("syncLabels") is True:
            ctx["set_write_permission"](True)
            try:
                if quick:
                    counts.update(_sync_counts(ctx["quick_recovery"](progress=progress, origin="scheduled")))
                else:
                    panel = ctx["review_and_sync"](progress=progress, origin="scheduled")
                    counts.update(_sync_counts(panel["syncResult"]))
                    counts.update(_counts(panel))
            finally:
                ctx["set_write_permission"](False)
        else:
            counts = _counts(ctx["collect"]())
    except Exception as exc:
        if getattr(exc, "stage", None) in STAGES:
            stage = exc.stage
        code = getattr(exc, "code", None)
        counts.update(_sync_counts(getattr(exc, "stats", None)))
        _record(ctx, "failed", counts, notify, filename=filename, stage=stage,
                code=code if code in ERROR_CODES else "operation_failed")
        return 1
    _record(ctx, "completed", counts, notify, filename=filename)
    return 0


def run_scheduled(ctx):
    """Verify consent under the operation lock and coalesce all missed slots into one run."""
    try:
        if not get_status(ctx)["enabled"]:
            return 0
        with ctx["exclusive"]():
            state = get_status(ctx)
            return _run_due(ctx, state) if state["enabled"] else 0
    except ctx["Problem"] as exc:
        # The lock holder owns the receipt. Another invocation cannot overwrite its progress.
        return 0 if getattr(exc, "code", None) == "busy" else 1
    except Exception:
        return 1
