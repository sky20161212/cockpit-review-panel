# -*- coding: utf-8 -*-
"""全局额度检查与本地等候清单。只读本机额度缓存，绝不调用模型、发任务或改变服务。
使用 status 查看，enqueue T-001 登记编号，peek 检查队首，wait 限时等候，finish T-001 标记已处理。
"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone, timedelta
import argparse
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import unittest

CST = timezone(timedelta(hours=8))
from runpy import run_path

CLI = run_path(str(Path(__file__).resolve().parent / "cockpit_review_panel" / "runtime.py"))["CLI"]
CONFIG = Path.home() / ".cockpit_tools" / "codex_local_access.json"
MAX_AGE = 900
FLOOR = 20
WEEK_WARN = 10
START_LEVELS = (30, 45)
READY = "余额高于下限"
UNKNOWN = "待核实"
DEFAULT_STORE = Path.home() / ".cockpit_review" / "quota-guard"
HOLD = "继续等待"
CLEAR = "额度检查通过，等待人工确认"


def validate(ok):
    if not ok:
        raise ValueError("数据核验失败")


def pct(x):
    return type(x) is int and 0 <= x <= 100


def clock(ts):
    return datetime.fromtimestamp(ts, CST).strftime("%Y-%m-%d %H:%M:%S")


def read_cli(*args):
    # 所有调用仅允许这两个查询，不传刷新、切换、增删或执行参数。
    validate(
        args == ("api-service", "members")
        or (
            len(args) == 4
            and args[:3] == ("account", "quota", "codex")
            and re.fullmatch(r"codex_[a-fA-F0-9]{32}", args[3])
        )
    )
    result = subprocess.run(
        [str(CLI), *args, "--json"],
        shell=False,
        check=True,
        timeout=10,
        capture_output=True,
        encoding="utf-8-sig",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(result.stdout)


def roster():
    data = read_cli("api-service", "members")
    items = data["members"] if isinstance(data, dict) else data
    validate(isinstance(items, list) and items)
    # 仅投影已知的启用状态、成员列表和额度下限，原始配置不落盘、不输出。
    cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
    validate(cfg["enabled"] is True and cfg["routingStrategy"] in {"auto", "expiry_soon_first"})
    floors = cfg.get("accountQuotaFloors") or {}
    members = {}
    for m in items:
        mid = m["accountId"]
        source = m.get("sourceAccountId") or mid
        validate(mid not in members and type(m["paused"]) is bool and m["mode"] == "codex")
        validate(re.fullmatch(r"codex_[a-fA-F0-9]{32}", source))
        f = floors.get(mid) or {}
        h, w = f.get("hourlyPercent"), f.get("weeklyPercent")
        h, w = 0 if h is None else h, 0 if w is None else w
        validate(pct(h) and pct(w))
        members[mid] = (source, m["paused"], h, w)
    validate(
        len(set(v[0] for v in members.values())) == len(members)
        and len(cfg["accountIds"]) == len(members)
        and set(cfg["accountIds"]) == set(members)
    )
    return members


def read_quota(item):
    source, paused, h, w = item
    if paused:
        return None
    try:
        packet = read_cli("account", "quota", "codex", source)
        validate(packet["platform"] == "codex" and packet["accountId"] == source)
        return packet["quota"]
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        return {"status": "failed"}


def inspect_quota(q, h, w, now):
    """过期、时间不合、字段缺失都无法证明已恢复。返回状态、最早复核时间及采集时间。"""
    if q is None:
        return "已暂停", None, None
    try:
        status = q["status"]
        if status != "available":
            return (
                {"failed": "读取失败", "unavailable": "无数据", "stale": "缓存过期"}.get(status, UNKNOWN),
                None,
                None,
            )
        source_time = q["updatedAt"]
        validate(type(source_time) is int and 0 < source_time <= now)
        if now - source_time > MAX_AGE:
            return "缓存过期", None, None
        short, week = q["data"]["hourly"], q["data"]["weekly"]
        validate(short["windowMinutes"] == 300 and week["windowMinutes"] == 10080)
        a, b = short["remainingPercent"], week["remainingPercent"]
        validate(all(pct(x) for x in (a, b, h, w)))
        resets = []
        for window in (short, week):
            t = window["resetAt"]
            validate(type(t) is int and now < t <= now + window["windowMinutes"] * 60 + 60)
            resets.append(t)
        if b <= w:
            return "周额度触线", max(resets) if a <= max(h, FLOOR) else resets[1], source_time
        if a <= max(h, FLOOR):
            return "五小时触线", resets[0], source_time
        return READY, None, source_time
    except (TypeError, ValueError, KeyError):
        return UNKNOWN, None, None


def report(members, quotas, now):
    validate(len(members) == len(quotas) and len(members) > 0)
    stats = Counter()
    deadlines = []
    observed = []
    configured = 0
    enabled = 0
    warn_count = 0
    task_counts = {str(t) + "%": 0 for t in START_LEVELS}
    for (_, paused, h, w), q in zip(members, quotas):
        if h >= FLOOR:
            configured += 1
        if not paused:
            enabled += 1
        state, reset, stamp = (
            inspect_quota(None if paused else q, h, w, now)
            if paused or q is not None
            else (UNKNOWN, None, None)
        )
        stats[state] += 1
        if reset:
            deadlines.append(reset)
        if stamp:
            observed.append(stamp)
            # 预警与人工任务建议不修改任何账号的服务下限。
            short = q["data"]["hourly"]["remainingPercent"]
            week = q["data"]["weekly"]["remainingPercent"]
            if week <= WEEK_WARN:
                warn_count += 1
            elif state == READY:
                for t in START_LEVELS:
                    if short >= t:
                        task_counts[str(t) + "%"] += 1
    decision = CLEAR if enabled and stats[READY] == enabled else HOLD
    return {
        "核查时间": clock(now),
        "时区": "北京时间",
        "成员": len(members),
        "已配置至少百分之二十": configured,
        "周剩余不高于10%的有效记录": warn_count,
        "周剩余高于10%且五小时至少达到对应值的数量": task_counts,
        "未达到预留要求": len(members) - configured,
        "状态": dict(stats),
        "结论": decision,
        "最早预计重置": clock(min(deadlines)) if deadlines else None,
        "最旧有效采集时间": clock(min(observed)) if observed else None,
        "执行范围": "仅本地等候清单，无账号路由、发送或服务修改",
    }


def snapshot():
    before = roster()
    items = list(before.values())
    with ThreadPoolExecutor(max_workers=3) as pool:
        samples = list(pool.map(read_quota, items))
    validate(before == roster())
    return report(items, samples, int(time.time()))


def check_id(task):
    # 不存正文、邮箱、账号标识或访问密钥。仅以固定格式的用户任务编号登记。
    validate(isinstance(task, str) and re.fullmatch(r"T-[0-9]{1,12}", task))


def queue_op(db, verb, task=None):
    db.execute(
        "CREATE TABLE IF NOT EXISTS queue (seq INTEGER PRIMARY KEY, task TEXT UNIQUE, done INTEGER DEFAULT 0)"
    )
    if verb in ("enqueue", "finish"):
        check_id(task)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if verb == "enqueue":
            db.execute("INSERT OR IGNORE INTO queue(task) VALUES (?)", (task,))
        if verb == "finish":
            head = db.execute("SELECT task FROM queue WHERE done=0 ORDER BY seq LIMIT 1").fetchone()
            validate(head and head[0] == task)
            db.execute("UPDATE queue SET done=1 WHERE task=?", (task,))
        values = db.execute("SELECT task FROM queue WHERE done=0 ORDER BY seq").fetchall()
        return {"等待数量": len(values), "队首": values[0][0] if values else None}


def guard(verb, task, folder):
    folder.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / "queue.sqlite", timeout=5)) as db:
        return queue_op(db, verb, task)


def run_check(folder):
    try:
        value = snapshot()
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        value = {
            "核查时间": clock(time.time()),
            "结论": HOLD,
            "错误": "服务记录不一致、不可用或已变化，请重新核实。",
        }
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "核查记录.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(value, ensure_ascii=False) + "\n")
    return value


def wait_for_quota(check, timeout, monotonic=time.monotonic, sleep=time.sleep):
    """仅在前台运行，限时等待。即使到达预计重置时间，也必须重新读到有效余额。"""
    validate(type(timeout) is int and 1 <= timeout <= 18000)
    deadline = monotonic() + timeout
    while True:
        result = check()
        if result.get("结论") == CLEAR or "错误" in result:
            return result
        remaining = deadline - monotonic()
        if remaining <= 0:
            return dict(result, 等候状态="已超时，任务仍在清单内")
        sleep(min(60, remaining))


class Tests(unittest.TestCase):
    now = 1800000000

    def example(self, hour=50, week=75, age=20):
        return {
            "status": "available",
            "updatedAt": self.now - age,
            "data": {
                "hourly": {"windowMinutes": 300, "remainingPercent": hour, "resetAt": self.now + 3000},
                "weekly": {"windowMinutes": 10080, "remainingPercent": week, "resetAt": self.now + 90000},
            },
        }

    def test_floor(self):
        for h, limit, want in [
            (9, 0, "五小时触线"),
            (20, 20, "五小时触线"),
            (21, 20, READY),
            (25, 30, "五小时触线"),
        ]:
            self.assertEqual(inspect_quota(self.example(h), limit, 0, self.now)[0], want)

    def test_advisories(self):
        samples = [
            self.example(30, 11),
            self.example(45, 11),
            self.example(45, 10),
            self.example(45, 10, 901),
        ]
        out = report([(str(i), False, 20, 0) for i in range(4)], samples, self.now)
        self.assertEqual(out["周剩余不高于10%的有效记录"], 1)
        self.assertEqual(out["周剩余高于10%且五小时至少达到对应值的数量"], {"30%": 2, "45%": 1})
        self.assertEqual(out["状态"][READY], 3)

    def test_week(self):
        self.assertEqual(inspect_quota(self.example(30, 6), 10, 6, self.now)[0], "周额度触线")
        self.assertEqual(inspect_quota(self.example(10, 0), 10, 0, self.now)[1], self.now + 90000)

    def test_time(self):
        for age, want in [(-1, UNKNOWN), (901, "缓存过期"), (900, READY)]:
            self.assertEqual(inspect_quota(self.example(age=age), 10, 0, self.now)[0], want)
        q = self.example()
        q["data"]["hourly"]["resetAt"] = self.now - 1
        self.assertEqual(inspect_quota(q, 10, 0, self.now)[0], UNKNOWN)

    def test_bad_data(self):
        for value in [-1, 101, True, None, 2.5]:
            self.assertEqual(inspect_quota(self.example(value), 10, 0, self.now)[0], UNKNOWN)
        q = self.example()
        q["data"]["weekly"]["windowMinutes"] = 300
        self.assertEqual(inspect_quota(q, 10, 0, self.now)[0], UNKNOWN)

    def test_wait(self):
        members = [("a", False, 10, 0), ("b", False, 10, 0)]
        for q in [
            None,
            self.example(0),
            self.example(age=9999),
            {"status": "failed"},
            {"status": "unavailable"},
        ]:
            self.assertEqual(report(members, [self.example(), q], self.now)["结论"], HOLD)
        self.assertEqual(report(members, [self.example(), self.example()], self.now)["结论"], CLEAR)
        self.assertEqual(report([("a", True, 10, 0)], [None], self.now)["结论"], HOLD)

    def test_queue(self):
        with closing(sqlite3.connect(":memory:")) as db:
            for task in ("T-1", "T-1", "T-2"):
                state = queue_op(db, "enqueue", task)
            self.assertEqual(state, {"等待数量": 2, "队首": "T-1"})
            with self.assertRaises(ValueError):
                queue_op(db, "finish", "T-2")
            self.assertEqual(queue_op(db, "finish", "T-1")["队首"], "T-2")
            self.assertRaises(ValueError, queue_op, db, "enqueue", "正文或其他标识")

    def test_reject_mutations(self):
        for command in [("api-service", "add"), ("api-service", "remove"), ("account", "switch")]:
            self.assertRaises(ValueError, read_cli, *command)

    def test_wait_timeout_or_fresh_reading(self):
        now = [0]

        def delay(x):
            now[0] += x

        out = wait_for_quota(lambda: {"结论": HOLD}, 65, lambda: now[0], delay)
        self.assertEqual((now[0], out["结论"]), (65, HOLD))
        self.assertIn("等候状态", out)
        events = iter([{"结论": HOLD}, {"结论": CLEAR}])
        self.assertEqual(wait_for_quota(lambda: next(events), 70, lambda: now[0], delay)["结论"], CLEAR)
        self.assertEqual(now[0], 125)
        self.assertRaises(ValueError, wait_for_quota, lambda: {"结论": CLEAR}, 0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    ap.add_argument("command", choices=("status", "enqueue", "peek", "wait", "finish", "self-test"))
    ap.add_argument("--timeout", type=int, default=300, help="前台等候上限秒数，默认 300，最高 18000")
    ap.add_argument("task", nargs="?", help="任务编号，如 T-001")
    ap.add_argument("--dir", type=Path, default=DEFAULT_STORE, help="本地记录目录")
    args = ap.parse_args()
    if args.command == "self-test":
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Tests)
        return 0 if unittest.TextTestRunner().run(suite).wasSuccessful() else 1
    validate((args.task is not None) == (args.command in ("enqueue", "finish")))
    value = {}
    if args.command in ("status", "peek"):
        value = run_check(args.dir)
    if args.command == "wait":
        head = guard("peek", None, args.dir)
        if not head["队首"]:
            print("当前没有待处理任务。")
            return 0
        value = wait_for_quota(lambda: run_check(args.dir), args.timeout)
    if args.command != "status":
        value["本地清单"] = guard(args.command, args.task, args.dir)
    if args.command == "wait" and head["队首"] != value["本地清单"]["队首"]:
        value.update(结论=HOLD, 错误="队首已变，请重新核实。")
    print(json.dumps(value, ensure_ascii=False, indent=2))
    return 1 if "错误" in value else 2 if args.command == "wait" and value.get("结论") != CLEAR else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        sys.exit(main())
    except (OSError, ValueError, sqlite3.Error):
        sys.exit("核验失败，请确认任务编号、队首和本地目录。未发出请求。")
