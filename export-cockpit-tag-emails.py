# -*- coding: utf-8 -*-
"""Read-only Codex email lists. Run without arguments to open the local panel.
For scripts use --list-tags or --tag NAME / --untagged and --output-dir DIR.
The browser path serves the TXT in memory. Only the CLI creates a file here."""

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import runpy
import string
import subprocess
import sys
import tempfile
import threading
import hashlib
import secrets
import time


ROOT = Path(__file__).resolve().parent
CLI = runpy.run_path(str(ROOT / "cockpit_review_panel" / "runtime.py"))["CLI"]
TIMEOUT = 15
UNTAGGED = "（无标签账号）"
CLEANUP_TAGS = ("需要重新授权", "需要重新导入")
EMAIL_LOCAL = set(string.ascii_letters + string.digits + "!#$%&'*+-/=?^_" + chr(96) + "{|}~.")
DOMAIN_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class ExportError(Exception):
    """An error safe to present without showing CLI output."""


@dataclass(frozen=True)
class Account:
    identifier: str
    tags: frozenset[str]
    email: str | None
    exclusion: str


@dataclass(frozen=True)
class Selection:
    members: tuple[Account, ...]
    emails: tuple[str, ...]
    api_key_count: int
    invalid_count: int
    duplicate_count: int

    @property
    def signature(self):
        return tuple((a.identifier, a.email, a.exclusion) for a in self.members)


def valid_email(value):
    if not isinstance(value, str):
        return None
    email = value.strip()
    if len(email) > 254 or email.count("@") != 1:
        return None
    local, domain = email.split("@")
    if not (0 < len(local) <= 64) or not set(local) <= EMAIL_LOCAL:
        return None
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return None
    labels = domain.split(".")
    try:
        dns_labels = [label.encode("idna").decode("ascii") for label in labels]
    except UnicodeError:
        return None
    if len(labels) < 2 or not all(DOMAIN_LABEL.fullmatch(label) for label in dns_labels):
        return None
    if len(".".join(dns_labels)) + len(local) + 1 > 254:
        return None
    return email


def read_cockpit():
    try:
        stats = runpy.run_path(str(Path(__file__).with_name("cockpit-api-service-stats.py")))
        rows = stats["load_accounts"](str(CLI), "codex", timeout=TIMEOUT, background=True, strict=True)
    except subprocess.TimeoutExpired:
        raise ExportError(f"Cockpit 在 {TIMEOUT} 秒内未返回账号列表，请稍后刷新。") from None
    except FileNotFoundError:
        raise ExportError("未找到 Cockpit CLI。请先在 Cockpit 设置中安装命令行工具。") from None
    except (subprocess.CalledProcessError, OSError):
        raise ExportError("Cockpit 无法读取账号列表，请检查 Cockpit 是否运行正常，再点刷新。") from None
    except (ValueError, KeyError):
        raise ExportError("Cockpit 返回的账号列表格式异常，请检查 Cockpit 版本。") from None
    return normalize_accounts(rows)


def normalize_accounts(rows):
    accounts = []
    for identifier, row in rows.items():
        tags = row.get("tags")
        if tags is None:
            tags = []
        if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
            raise ExportError("Cockpit 返回的标签格式异常，请刷新后重试。")
        tags = frozenset(tag for tag in tags if tag.strip())
        plan = row.get("plan")
        if isinstance(plan, str) and plan.strip().upper() == "API_KEY":
            accounts.append(Account(identifier, tags, None, "api_key"))
            continue
        email = valid_email(row.get("email"))
        accounts.append(Account(identifier, tags, email, "" if email else "invalid"))
    return tuple(accounts)


def label_text(tag):
    if tag is None:
        return UNTAGGED
    if tag == UNTAGGED or tag != tag.strip() or not tag.isprintable():
        return "标签 " + json.dumps(tag, ensure_ascii=False)
    return tag


def list_tags(accounts):
    counts = Counter(tag for account in accounts for tag in account.tags)
    entries = [(tag, counts[tag]) for tag in sorted(counts, key=lambda tag: (tag.casefold(), tag))]
    entries.append((None, sum(not account.tags for account in accounts)))
    return entries


def select(accounts, tag):
    members = [a for a in accounts if (not a.tags if tag is None else tag in a.tags)]
    members.sort(key=lambda a: a.identifier)
    unique = {}
    for account in members:
        if account.email is not None:
            unique.setdefault(account.email.casefold(), account.email)
    counts = Counter(a.exclusion for a in members)
    return Selection(
        tuple(members), tuple(unique[key] for key in sorted(unique)),
        counts["api_key"], counts["invalid"], counts[""] - len(unique),
    )


def description(selection):
    return (
        f"{len(selection.members)} 个账号 · {len(selection.emails)} 个邮箱"
        f" · API_KEY {selection.api_key_count} · 无效或空邮箱 {selection.invalid_count}"
        f" · 重复 {selection.duplicate_count}"
    )


def default_output_dir():
    try:
        from pywintypes import com_error
        from win32com.client import Dispatch
    except ImportError:
        raise ExportError("缺少 Windows 桌面目录组件，请检查 pywin32 依赖。") from None
    try:
        desktop = Dispatch("WScript.Shell").SpecialFolders.Item("Desktop")
    except com_error:
        raise ExportError("无法读取 Windows 的桌面目录，请检查桌面是否可访问。") from None
    if not desktop:
        raise ExportError("Windows 未返回桌面目录。请检查桌面是否可访问。")
    return Path(desktop) / "Cockpit标签导出"


def safe_stem(tag):
    if tag is None:
        return "无标签账号"
    cleaned = INVALID_FILENAME.sub("_", tag).strip(" .")
    return cleaned[:48].rstrip(" .") or "未命名标签"


def email_bytes(selection):
    if not selection.members:
        raise ExportError("这个标签下没有账号，或标签已被移除。请重新列出标签。")
    if not selection.emails:
        raise ExportError("所选账号没有可导出的邮箱。")
    return ("\r\n".join(selection.emails) + "\r\n").encode("utf-8")


def write_emails(output_dir, tag, selection):
    contents = email_bytes(selection)
    stem = f"Cockpit_Codex_{safe_stem(tag)}_{datetime.now():%Y%m%d_%H%M%S}"
    try:
        output_dir = output_dir.expanduser().resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        # Complete the file before making its .txt name visible.
        out = tempfile.NamedTemporaryFile(dir=output_dir, prefix=".cockpit-", suffix=".tmp",
                                          delete=False)
        staged = Path(out.name)
        try:
            with out:
                out.write(contents)
            suffix = 1
            while True:
                name = f"{stem}.txt" if suffix == 1 else f"{stem}_{suffix}.txt"
                target = output_dir / name
                try:
                    # On Windows rename is atomic and refuses an existing destination.
                    if os.name == "nt":
                        staged.rename(target)
                    else:
                        target.hardlink_to(staged)
                except FileExistsError:
                    suffix += 1
                    continue
                return target
        finally:
            staged.unlink(missing_ok=True)
    except OSError:
        raise ExportError("无法写入所选目录。请选择可写目录并重试。") from None


def refresh_and_export(read, tag, before, output_dir, cancelled):
    accounts = read()
    current = select(accounts, tag)
    if current.signature != before.signature:
        return accounts, None
    if cancelled.is_set():
        return accounts, None
    return accounts, write_emails(output_dir, tag, current)


class EmailSession:
    """Short-lived, single-use previews. Called only under the panel operation lock."""

    def __init__(self):
        self.previews = {}

    @staticmethod
    def fingerprint(pick):
        # Bind the consent to exact members, addresses, exclusions and their label sets.
        rows = [(a.identifier, a.email, a.exclusion, sorted(a.tags)) for a in pick.members]
        return hashlib.sha256(json.dumps(rows, ensure_ascii=True).encode("ascii")).digest()

    def list_items(self, accounts):
        self.previews.clear()
        expires = time.monotonic() + 900
        groups = {None: []}
        for account in accounts:
            for tag in account.tags or (None,):
                groups.setdefault(tag, []).append(account)
        items = []
        for tag, count in list_tags(accounts):
            picked = select(groups[tag], tag)
            key = secrets.token_hex(32)
            self.previews[key] = (tag, expires, self.fingerprint(picked))
            items.append(dict(
                key=key, label=label_text(tag), members=count, emails=len(picked.emails),
                apiKeys=picked.api_key_count, invalid=picked.invalid_count,
                duplicates=picked.duplicate_count,
                cleanup=tag in CLEANUP_TAGS and count > 0 and not picked.api_key_count,
            ))
        return dict(total=len(accounts), items=items)

    def resolve(self, key):
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ExportError("请选择一个有效标签。")
        preview = self.previews.pop(key, None)
        if not preview or time.monotonic() >= preview[1]:
            raise ExportError("标签预览已失效，请刷新后重新选择。")
        tag, expires, signature = preview
        pick = select(read_cockpit(), tag)
        if time.monotonic() >= expires or self.fingerprint(pick) != signature:
            raise ExportError("标签成员或邮箱已变化，请刷新后重新核对。")
        return tag, pick


def self_test():
    from unittest import TestCase
    from unittest.mock import patch

    check = TestCase()
    rows = {
        "first": {"tags": ["暂缓使用", "暂缓使用", "Ab", "Ab "], "plan": "plus",
                  "email": " One.Two+three-four@Example.invalid "},
        "duplicate": {"tags": ["暂缓使用"], "plan": "team",
                      "email": "one.two+three-four@example.INVALID"},
        "api": {"tags": ["暂缓使用"], "plan": "API_KEY", "email": "synthetic@example.invalid"},
        "invalid": {"tags": ["暂缓使用"], "email": "missing-at.com"},
        "unlabeled": {"tags": None, "email": "untagged@example.invalid"},
        "suffix": {"tags": ["暂缓使用中", "ab"], "email": "suffix@example.invalid"},
        "other": {"tags": ["CON/.."], "email": "two@example.invalid"},
    }
    accounts = normalize_accounts(rows)
    pick = select(accounts, "暂缓使用")
    check.assertEqual((len(pick.members), len(pick.emails)), (4, 1))
    check.assertEqual((pick.api_key_count, pick.invalid_count, pick.duplicate_count), (1, 1, 1))
    check.assertEqual(pick.emails[0].casefold(), "one.two+three-four@example.invalid")
    check.assertEqual(select(accounts, "Ab").emails, ("One.Two+three-four@Example.invalid",))
    check.assertEqual(select(accounts, "Ab ").emails, select(accounts, "Ab").emails)
    check.assertEqual(select(accounts, "ab").emails, ("suffix@example.invalid",))
    check.assertEqual(select(accounts, "暂缓").members, ())
    check.assertEqual(select(accounts, None).emails, ("untagged@example.invalid",))
    check.assertEqual(dict(list_tags(accounts))["暂缓使用"], 4)
    check.assertEqual(safe_stem("CON/.."), "CON_")
    check.assertIsNone(valid_email("oops@example.invalid\nmail@example.invalid"))
    check.assertEqual(valid_email("plus-tag+next.test@example.invalid"), "plus-tag+next.test@example.invalid")
    check.assertRaises(ExportError, normalize_accounts, {"bad": {"tags": "not a list"}})
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        timestamp = datetime.now()
        with patch(f"{__name__}.datetime") as date:
            date.now.return_value = timestamp
            first = write_emails(root, "CON/..", pick)
            second = write_emails(root, "CON/..", pick)
        check.assertNotEqual(first, second)
        check.assertTrue(second.stem.endswith("_2"))
        check.assertEqual(first.read_bytes(), (pick.emails[0] + "\r\n").encode("utf-8"))
        check.assertEqual(first.read_bytes(), second.read_bytes())
        check.assertFalse(list(root.glob("*.tmp")))
        check.assertRaises(ExportError, write_emails, root, "暂缓", select(accounts, "暂缓"))
        check.assertRaises(ExportError, write_emails, root, "无效", select(accounts[2:4], "暂缓使用"))
        latest, stale = refresh_and_export(lambda: (), "暂缓使用", pick, root, threading.Event())
        check.assertEqual((latest, stale, len(list(root.glob("*.txt")))), ((), None, 2))
        close = threading.Event()
        close.set()
        check.assertIsNone(refresh_and_export(lambda: accounts, "暂缓使用", pick, root, close)[1])
        check.assertEqual(len(list(root.glob("*.txt"))), 2)
        check.assertRaises(ExportError, write_emails, first, "暂缓使用", pick)
    with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("raw-output", 15)):
        with check.assertRaisesRegex(ExportError, "15 秒"):
            read_cockpit()
    with patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, "command", "private")):
        with check.assertRaisesRegex(ExportError, "^((?!private).)*$"):
            read_cockpit()
    with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "invalid-json", "")):
        with check.assertRaisesRegex(ExportError, "格式异常"):
            read_cockpit()
    preview = EmailSession()
    first = preview.list_items(accounts)
    check.assertNotIn("@example.invalid", json.dumps(first).lower())
    key = next(item["key"] for item in first["items"] if item["label"] == "暂缓使用")
    with patch(f"{__name__}.read_cockpit", return_value=accounts):
        check.assertEqual(preview.resolve(key), ("暂缓使用", pick))
        check.assertRaises(ExportError, preview.resolve, key)
    key = preview.list_items(accounts)["items"][-1]["key"]
    with patch(f"{__name__}.read_cockpit", return_value=()):
        check.assertRaises(ExportError, preview.resolve, key)
    print("离线自测通过。")


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False, description="导出 Cockpit 某个 Codex 标签的逐行邮箱 TXT。")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--list-tags", action="store_true", help="只列出当前标签和账号数")
    action.add_argument("--tag", help="使用精确标签名导出")
    action.add_argument("--untagged", action="store_true", help="导出无标签账号")
    action.add_argument("--self-test", action="store_true", help="运行离线自测")
    parser.add_argument("--output-dir", type=Path, help="设置保存目录，默认桌面上的 Cockpit标签导出")
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    if args.self_test:
        self_test()
        return 0
    if args.tag is not None and not args.tag.strip():
        parser.error("--tag 需要非空标签名。导出无标签账号请用 --untagged。")
    try:
        if args.list_tags:
            accounts = read_cockpit()
            print(f"Codex 导入账号共 {len(accounts)} 个")
            for tag, count in list_tags(accounts):
                print(f"{count:4}  {label_text(tag)}")
        elif args.tag is not None or args.untagged:
            picked = select(read_cockpit(), args.tag)
            folder = args.output_dir if args.output_dir is not None else default_output_dir()
            saved = write_emails(folder, args.tag, picked)
            print(description(picked))
            print(saved)
        else:
            if args.output_dir:
                parser.error("--output-dir 需与 --tag 或 --untagged 一起使用。")
            panel = ROOT / "cockpit-review-panel.py"
            sys.argv = [str(panel), "serve", "--tag-emails"]
            runpy.run_path(str(panel), run_name="__main__")
    except ExportError as exc:
        show_error(str(exc))
        return 1
    return 0


def show_error(message):
    if sys.stderr is not None:
        print(message, file=sys.stderr)
        return
    from ctypes import windll

    windll.user32.MessageBoxW(0, message, "Cockpit 按标签导出邮箱", 0x10)


if __name__ == "__main__":
    sys.exit(main())
