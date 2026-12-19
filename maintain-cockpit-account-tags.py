# -*- coding: utf-8 -*-
"""对原生 Cockpit 标签适配器的本机 JSON 命令行包装。

read-meta 的输入文件是 JSON 字符串数组。read-pool 返回 v2 的 snapshotPool。
快照中的 configSha256 绑定有序成员、暂停列表、启用状态、路由、网关和账号额度下限。
verify/apply 的 v2 计划示例（SNAPSHOT 替换为 read-pool 返回的对象）：
{"version":2,"snapshotPool":SNAPSHOT,"rows":[{"row":1,"accountId":"codex_…",
"before":["自定义"],"label":"待评估","after":["自定义","待评估"]}]}
传入的 SHA-256 是该 UTF-8 无 BOM 文件原始字节的摘要。
verify-reauth / clear-reauth 只移除该行指定的授权标签。failedGeneration 可来自本机
上次确实观察到 requires_reauth=true 时记录的代数，配 evidenceSource=observed_generation。
没有历史观测时省略 failedGeneration，可用 evidenceSource=encrypted_backup。
本人账号经官方CLI实时成功查询配额时，可用 evidenceSource=refreshed_quota，
同时提供 verifiedQuotaAt 和查询前 verifiedGeneration，锁内核对其仍匹配。
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path


from runpy import run_path
import os

BACKEND = run_path(str(Path(__file__).resolve().parent / "cockpit_review_panel/runtime.py"))["BACKEND"]


def command_line():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--self-test", action="store_true", help="运行临时加密数据自测")
    actions = parser.add_subparsers(dest="action")
    read = actions.add_parser("read-meta", help="读取指定 ID 列表的安全元数据")
    read.add_argument("ids", type=Path, help="UTF-8 无 BOM 的 JSON ID 数组文件")
    actions.add_parser("read-pool", help="获取只读服务快照")
    for action, description in (
        ("verify", "预检管理标签"),
        ("apply", "执行管理标签计划"),
        ("verify-reauth", "预检授权恢复标签清理"),
        ("clear-reauth", "仅移除已恢复账号的指定授权标签"),
    ):
        sub = actions.add_parser(action, help=description)
        sub.add_argument("plan", type=Path, help="UTF-8 无 BOM 的 JSON 计划")
        sub.add_argument("--sha256", required=True, help="预期计划 SHA-256")
        sub.add_argument(
            "--max-changes",
            type=int,
            required=action in ("apply", "clear-reauth"),
            default=0,
            help="本次最多修改数（预检默认 0）",
        )
    args = parser.parse_args()
    if args.self_test:
        if args.action:
            parser.error("--self-test 必须单独运行")
        return ["selftest"]
    if args.action == "read-meta":
        return [args.action, str(args.ids)]
    if args.action == "read-pool":
        return [args.action]
    if args.action in ("verify", "apply", "verify-reauth", "clear-reauth"):
        if not re.fullmatch(r"[a-fA-F0-9]{64}", args.sha256) or args.max_changes < 0:
            parser.error("需要有效的 SHA-256 与非负的最多修改数")
        return [args.action, str(args.plan), args.sha256, str(args.max_changes)]
    parser.error("请选择需要执行的命令，或单独运行 --self-test")


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    command = command_line()
    if command[0] in ("apply", "clear-reauth") and os.environ.get("COCKPIT_REVIEW_ALLOW_WRITE") != "1":
        print('{"error": "默认只读。请通过面板明确授权写入。"}')
        return 1
    try:
        result = subprocess.run(
            [str(BACKEND), *command],
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            encoding="utf-8",
            errors="strict",
            check=False,
        )
    except (OSError, UnicodeError):
        print(json.dumps({"error": "后台不可用或返回编码异常"}, ensure_ascii=False))
        return 1
    if result.returncode:
        # Rust 的失败回执仅包含固定错误说明与计划行号。
        print(json.dumps({"error": result.stderr.strip() or "原生后台失败"}, ensure_ascii=False))
        return 1
    if command[0] in ("read-meta", "read-pool"):
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError:
            print(json.dumps({"error": "后台未返回有效 JSON"}, ensure_ascii=False))
            return 1
    else:
        data = {"action": command[0], "ok": True, "messages": result.stdout.splitlines()}
    print(json.dumps(data, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
