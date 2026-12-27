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
RUNTIME = runpy.run_path(str(ROOT / "cockpit_review_panel" / "runtime.py"))
CLI = RUNTIME["CLI"]
BACKEND = RUNTIME["BACKEND"]
TIMEOUT = 15
UNTAGGED = "（无标签账号）"
CLEANUP_TAGS = ("需要重新授权", "需要重新导入")
EMAIL_LOCAL = set(string.ascii_letters + string.digits + "!#$%&'*+-/=?^_" + chr(96) + "{|}~.")
DOMAIN_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


class ExportError(Exception):
    """An error safe to present without showing CLI output."""

    CODES = frozenset({
        "cli_missing", "cli_timeout", "cli_unavailable", "roster_invalid",
        "adapter_missing", "adapter_timeout", "adapter_unavailable",
        "adapter_incompatible", "credential_invalid", "credential_conflict",
        "format_unsupported", "selection_stale", "preview_expired",
        "selection_invalid", "empty_selection", "write_failed", "export_failed",
        "unsupported_account",
    })

    def __init__(self, message, code="export_failed"):
        if not isinstance(code, str) or code not in self.CODES:
            code = "export_failed"
        super().__init__(str(message))
        self.code = code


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
    domain: str | tuple[str, ...] | None = None

    @property
    def signature(self):
        return tuple((a.identifier, a.email, a.exclusion) for a in self.members)


@dataclass(frozen=True, repr=False)
class CredentialExport:
    contents: bytes
    missing_password: int
    missing_2fa: int
    count: int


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
        raise ExportError(f"Cockpit 在 {TIMEOUT} 秒内未返回账号列表，请稍后刷新。", "cli_timeout") from None
    except FileNotFoundError:
        raise ExportError("未找到 Cockpit CLI。请先在 Cockpit 设置中安装命令行工具。", "cli_missing") from None
    except (subprocess.CalledProcessError, OSError):
        raise ExportError("Cockpit 无法读取账号列表，请检查 Cockpit 是否运行正常，再点刷新。", "cli_unavailable") from None
    except (ValueError, KeyError):
        raise ExportError("Cockpit 返回的账号列表格式异常，请检查 Cockpit 版本。", "roster_invalid") from None
    return normalize_accounts(rows)


def normalize_accounts(rows):
    if not isinstance(rows, dict):
        raise ExportError("Cockpit 返回的账号列表格式异常，请检查 Cockpit 版本。", "roster_invalid")
    accounts = []
    for identifier, row in rows.items():
        if not isinstance(identifier, str) or not isinstance(row, dict):
            raise ExportError("Cockpit 返回的账号列表格式异常，请检查 Cockpit 版本。", "roster_invalid")
        tags = row.get("tags")
        if tags is None:
            tags = []
        if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
            raise ExportError("Cockpit 返回的标签格式异常，请刷新后重试。", "roster_invalid")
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


def normalize_domain(value):
    """Canonical exact email domain; never interpret substrings or wildcard suffixes."""
    if not isinstance(value, str):
        raise ExportError("请选择有效的完整邮箱后缀，例如 outlook.com。", "selection_invalid")
    domain = value.strip().removeprefix("@")
    if not valid_email("x@" + domain):
        raise ExportError("请选择有效的完整邮箱后缀，例如 outlook.com。", "selection_invalid")
    return ".".join(label.encode("idna").decode("ascii") for label in domain.split(".")).lower()


def email_domain(email):
    return normalize_domain(email.rsplit("@", 1)[1])


def normalize_domains(values):
    """None means all; an empty explicit selection never widens to all domains."""
    if values is None:
        return None
    if not isinstance(values, list) or not 1 <= len(values) <= 100:
        raise ExportError("请选择 1 至 100 个邮箱后缀，或明确选择全部邮箱域名。", "selection_invalid")
    return tuple(sorted({normalize_domain(value) for value in values}))


def select(accounts, tag, domain=None):
    return select_many(accounts, tag if isinstance(tag, tuple) else (tag,), domain)


def select_many(accounts, tags, domain=None):
    """Union matching account identities before deduplicating email addresses."""
    tags = set(tags)
    domain = (normalize_domains(list(domain)) if isinstance(domain, tuple)
              else normalize_domain(domain) if domain is not None else None)
    members = list({a.identifier: a for a in accounts
                    if (None in tags and not a.tags) or a.tags.intersection(tags)}.values())
    if domain is not None:
        allowed = set(domain) if isinstance(domain, tuple) else {domain}
        members = [a for a in members if a.email is not None and not a.exclusion
                   and email_domain(a.email) in allowed]
    members.sort(key=lambda a: a.identifier)
    unique = {}
    for account in members:
        if account.email is not None:
            unique.setdefault(account.email.casefold(), account.email)
    counts = Counter(a.exclusion for a in members)
    return Selection(
        tuple(members), tuple(unique[key] for key in sorted(unique)),
        counts["api_key"], counts["invalid"], counts[""] - len(unique), domain,
    )


def selection_counts(pick):
    return dict(members=len(pick.members), emails=len(pick.emails), apiKeys=pick.api_key_count,
                invalid=pick.invalid_count, duplicates=pick.duplicate_count)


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
        raise ExportError("缺少 Windows 桌面目录组件，请检查 pywin32 依赖。", "cli_unavailable") from None
    try:
        desktop = Dispatch("WScript.Shell").SpecialFolders.Item("Desktop")
    except com_error:
        raise ExportError("无法读取 Windows 的桌面目录，请检查桌面是否可访问。", "cli_unavailable") from None
    if not desktop:
        raise ExportError("Windows 未返回桌面目录。请检查桌面是否可访问。", "cli_unavailable")
    return Path(desktop) / "Cockpit标签导出"


def safe_stem(tag):
    if tag is None:
        return "无标签账号"
    cleaned = INVALID_FILENAME.sub("_", tag).strip(" .")
    return cleaned[:48].rstrip(" .") or "未命名标签"


def email_bytes(selection):
    if not selection.members:
        raise ExportError("这个标签下没有账号，或标签已被移除。请重新列出标签。", "empty_selection")
    if not selection.emails:
        raise ExportError("所选账号没有可导出的邮箱。", "empty_selection")
    return ("\r\n".join(selection.emails) + "\r\n").encode("utf-8")


_ADAPTER_ERROR_MESSAGES = {
    "selection_stale": "标签成员或邮箱已变化，请刷新后重新核对。",
    "credential_invalid": "所选账号资料无效，请检查 Cockpit 账号记录。",
    "adapter_unavailable": "账号资料适配器暂不可用，请稍后重试。",
    "unsupported_account": "所选账号不支持凭据导出，请改选兼容账号。",
}


def _adapter_error_code(stderr):
    """Read only the adapter's fixed, allowlisted error envelope."""
    payload = None
    if isinstance(stderr, str):
        try:
            payload = json.loads(stderr)
        except (TypeError, ValueError):
            decoder = json.JSONDecoder()
            for start in (match.start() for match in re.finditer(r"\{", stderr)):
                try:
                    candidate, _ = decoder.raw_decode(stderr[start:])
                except ValueError:
                    continue
                if isinstance(candidate, dict) and isinstance(candidate.get("code"), str):
                    payload = candidate
    code = payload.get("code") if isinstance(payload, dict) else None
    if isinstance(code, str) and code in _ADAPTER_ERROR_MESSAGES:
        return code
    return "adapter_unavailable"


def _adapter_error_message(code):
    return _ADAPTER_ERROR_MESSAGES.get(
        code,
        "账号资料读取未完成，请检查 Cockpit 和适配器版本后重试。",
    )


def read_credentials(selection):
    """Explicit export only: selected account fields travel over anonymous pipes."""
    members = [a for a in selection.members if a.email is not None and not a.exclusion]
    if not members or len(members) > 10000:
        raise ExportError("请选择 1 至 10000 个有效邮箱账号。", "selection_invalid")
    if not BACKEND.is_file():
        raise ExportError("未找到账号资料适配器，请使用新版单 EXE 或重新构建 native。", "adapter_missing")
    request = [dict(id=a.identifier, email=a.email, tags=sorted(a.tags)) for a in members]
    try:
        response = subprocess.run(
            [str(BACKEND), "export-credentials", "--confirm-sensitive-export"],
            input=json.dumps(request, ensure_ascii=True), capture_output=True,
            encoding="utf-8", errors="strict", timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if response.returncode:
            code = _adapter_error_code(response.stderr)
            raise ExportError(_adapter_error_message(code), code)
        result = json.loads(response.stdout)
        if not isinstance(result, dict) or set(result) != {"rows"} or not isinstance(result["rows"], list):
            raise ExportError("账号资料返回格式异常，已停止导出。", "adapter_incompatible")
        return result["rows"]
    except subprocess.TimeoutExpired:
        raise ExportError("账号资料读取超时，请稍后重试。", "adapter_timeout") from None
    except (OSError, subprocess.SubprocessError):
        raise ExportError("账号资料读取未完成，请检查 Cockpit 和适配器版本后重试。", "adapter_unavailable") from None
    except ValueError:
        raise ExportError("账号资料返回格式异常，已停止导出。", "adapter_incompatible") from None


def credential_bytes(selection, rows):
    """Validate the complete batch before rendering. Never repair or guess a secret."""
    wanted = {a.identifier: a for a in selection.members if a.email is not None and not a.exclusion}
    if not wanted or not isinstance(rows, list) or len(rows) != len(wanted):
        raise ExportError("账号资料数量不匹配，请刷新标签后重试。", "credential_invalid")
    seen, unique = set(), {}
    spellings = {email.casefold(): email for email in selection.emails}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"id", "email", "account_password", "two_factor_secret"}:
            raise ExportError("账号资料返回字段异常，已停止导出。", "credential_invalid")
        identifier, email = row["id"], row["email"]
        if (not isinstance(identifier, str) or identifier not in wanted or identifier in seen
                or not isinstance(email, str) or email.casefold() != wanted[identifier].email.casefold()):
            raise ExportError("账号资料与所选邮箱不匹配，请刷新标签后重试。", "credential_invalid")
        seen.add(identifier)
        fields = [spellings[email.casefold()], row["account_password"], row["two_factor_secret"]]
        fields = ["" if field is None else field for field in fields]
        if any(not isinstance(field, str) for field in fields):
            raise ExportError("账号资料字段类型异常，已停止导出。", "credential_invalid")
        if any("----" in field or any(ord(c) < 32 or 127 <= ord(c) <= 159 or c in "\u2028\u2029" for c in field)
               for field in fields):
            raise ExportError("资料含换行、控制字符或四个连续连字符，无法无歧义导出；请先在 Cockpit 核对。", "format_unsupported")
        if any(field.endswith("-") for field in fields[:2]):
            raise ExportError("邮箱或密码末尾的连字符会与分隔符合并，无法无歧义导出；请使用 Cockpit 原生导出格式。", "format_unsupported")
        key = email.casefold()
        if key in unique and unique[key][1:] != fields[1:]:
            raise ExportError("同一邮箱的密码或 2FA 资料不一致，已停止导出；请先在 Cockpit 核对重复账号。", "credential_conflict")
        unique.setdefault(key, fields)
    ordered = [unique[key] for key in sorted(unique)]
    try:
        contents = ("\r\n".join("----".join(row) for row in ordered) + "\r\n").encode("utf-8")
    except UnicodeError:
        raise ExportError("账号资料含无效文本，已停止导出。", "credential_invalid") from None
    return CredentialExport(contents, sum(not row[1] for row in ordered),
                            sum(not row[2] for row in ordered), len(ordered))


def export_credentials(selection, tag):
    result = credential_bytes(selection, read_credentials(selection))
    current = select(read_cockpit(), tag, selection.domain)
    if EmailSession.fingerprint(current) != EmailSession.fingerprint(selection):
        raise ExportError("读取期间标签成员或邮箱已变化，请刷新后重新核对。", "selection_stale")
    return result


def write_emails(output_dir, tag, selection):
    return write_txt(output_dir, tag, email_bytes(selection))


def write_txt(output_dir, tag, contents, credentials=False):
    kind = "Accounts_" if credentials else ""
    stem = f"Cockpit_Codex_{kind}{safe_stem(tag)}_{datetime.now():%Y%m%d_%H%M%S}"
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
        raise ExportError("无法写入所选目录。请选择可写目录并重试。", "write_failed") from None


def refresh_and_export(read, tag, before, output_dir, cancelled):
    accounts = read()
    current = select(accounts, tag, before.domain)
    if current.signature != before.signature:
        return accounts, None
    if cancelled.is_set():
        return accounts, None
    return accounts, write_emails(output_dir, tag, current)


_UNSET = object()


class EmailSession:
    """Short-lived, single-use previews. Called only under the panel operation lock."""

    def __init__(self):
        self.previews = {}
        self.choice_ids = {}
        self._retired_choice_ids = set()
        self.combined_key = None

    @staticmethod
    def fingerprint(pick):
        # Bind the consent to exact members, addresses, exclusions and their label sets.
        rows = [(a.identifier, a.email, a.exclusion, sorted(a.tags)) for a in pick.members]
        return hashlib.sha256(json.dumps([pick.domain, rows], ensure_ascii=True).encode("ascii")).digest()

    def list_items(self, accounts):
        self.previews.clear()
        self.combined_key = None
        expires = time.monotonic() + 900
        groups = {None: []}
        for account in accounts:
            for tag in account.tags or (None,):
                groups.setdefault(tag, []).append(account)
        current_tags = {tag for tag, _ in list_tags(accounts)}
        for tag in tuple(self.choice_ids):
            if tag not in current_tags:
                self._retired_choice_ids.add(self.choice_ids.pop(tag))
        items = []
        for tag, count in list_tags(accounts):
            picked = select(groups[tag], tag)
            key = secrets.token_hex(32)
            choice_id = self.choice_ids.get(tag)
            if choice_id is None:
                while True:
                    choice_id = secrets.token_urlsafe(18)
                    if choice_id not in self._retired_choice_ids and choice_id not in self.choice_ids.values():
                        break
                self.choice_ids[tag] = choice_id
            self.previews[key] = (tag, expires, self.fingerprint(picked), None)
            domains = []
            domain_groups = {}
            for account in picked.members:
                if account.email is not None and not account.exclusion:
                    domain_groups.setdefault(email_domain(account.email), []).append(account)
            for domain, members in sorted(domain_groups.items()):
                filtered = select(members, tag, domain)
                domain_key = secrets.token_hex(32)
                self.previews[domain_key] = (tag, expires, self.fingerprint(filtered), domain)
                domains.append(dict(
                    key=domain_key, domain=domain, members=len(filtered.members), emails=len(filtered.emails),
                    apiKeys=filtered.api_key_count, invalid=filtered.invalid_count, duplicates=filtered.duplicate_count,
                ))
            items.append(dict(
                key=key, choiceId=choice_id, label=label_text(tag), members=count, emails=len(picked.emails),
                apiKeys=picked.api_key_count, invalid=picked.invalid_count,
                duplicates=picked.duplicate_count,
                cleanup=tag in CLEANUP_TAGS and count > 0 and not picked.api_key_count,
                domains=domains,
            ))
        return dict(total=len(accounts), items=items)

    def preview(self, keys, domain=_UNSET, *, domains=_UNSET):
        """Verify the selected tag union and issue one short-lived download consent."""
        if self.combined_key is not None:
            self.previews.pop(self.combined_key, None)
            self.combined_key = None
        if (not isinstance(keys, list) or not 1 <= len(keys) <= 100
                or any(not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key) for key in keys)
                or len(set(keys)) != len(keys)):
            raise ExportError("请选择 1 至 100 个不同的标签。", "selection_invalid")
        multiple_domains = domains is not _UNSET
        if multiple_domains:
            if domain is not _UNSET:
                raise ExportError("请只使用一种邮箱后缀选择方式。", "selection_invalid")
            domain = normalize_domains(domains)
        else:
            domain = normalize_domain(domain) if domain is not _UNSET and domain is not None else None
        previews = []
        for key in keys:
            value = self.previews.get(key)
            if value is None or time.monotonic() >= value[1]:
                raise ExportError("标签预览已失效，请刷新后重新选择。", "preview_expired")
            if isinstance(value[0], tuple) or value[3] is not None:
                raise ExportError("请从当前标签列表选择标签。", "selection_invalid")
            previews.append(value)
        accounts = read_cockpit()
        for tag, expires, signature, _ in previews:
            if time.monotonic() >= expires or self.fingerprint(select(accounts, tag)) != signature:
                raise ExportError("标签成员或邮箱已变化，请刷新后重新核对。", "selection_stale")
        tags = tuple(sorted((p[0] for p in previews), key=lambda tag: (tag is not None, tag or "")))
        all_members = select_many(accounts, tags)
        buckets = {}
        for account in all_members.members:
            if account.email is not None and not account.exclusion:
                buckets.setdefault(email_domain(account.email), []).append(account)
        domain_choices = [dict(domain=name, **selection_counts(select_many(members, tags, name)))
                          for name, members in sorted(buckets.items())]
        if multiple_domains and domain is not None and not set(domain) <= buckets.keys():
            raise ExportError("所选邮箱后缀不在当前标签中，请刷新后重新选择。", "selection_invalid")
        picked = select_many(all_members.members, tags, domain)
        # Expiry cannot be extended by repeatedly previewing the same tag list.
        expires = min(p[1] for p in previews)
        if time.monotonic() >= expires:
            raise ExportError("标签预览已失效，请刷新后重新选择。", "preview_expired")
        key = self.combined_key = secrets.token_hex(32)
        self.previews[key] = (tags, expires, self.fingerprint(picked), domain)
        result = dict(key=key, tagCount=len(tags), domain=domain,
                      domains=domain_choices, **selection_counts(picked))
        if multiple_domains:
            result["selectedDomains"] = list(domain) if domain is not None else None
        return result

    def resolve(self, key):
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
            raise ExportError("请选择一个有效标签。", "selection_invalid")
        preview = self.previews.pop(key, None)
        if not preview or time.monotonic() >= preview[1]:
            raise ExportError("标签预览已失效，请刷新后重新选择。", "preview_expired")
        tag, expires, signature, domain = preview
        pick = select(read_cockpit(), tag, domain)
        if time.monotonic() >= expires or self.fingerprint(pick) != signature:
            raise ExportError("标签成员或邮箱已变化，请刷新后重新核对。", "selection_stale")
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
    union = select_many(accounts, ("暂缓使用", "Ab", "Ab "))
    check.assertEqual(union, pick)
    check.assertEqual(select_many(accounts, ("Ab", None)).emails,
                      ("One.Two+three-four@Example.invalid", "untagged@example.invalid"))
    check.assertEqual(dict(list_tags(accounts))["暂缓使用"], 4)
    check.assertEqual(safe_stem("CON/.."), "CON_")
    check.assertIsNone(valid_email("oops@example.invalid\nmail@example.invalid"))
    check.assertEqual(valid_email("plus-tag+next.test@example.invalid"), "plus-tag+next.test@example.invalid")
    with check.assertRaises(ExportError) as caught:
        normalize_accounts({"bad": {"tags": "not a list"}})
    check.assertEqual(caught.exception.code, "roster_invalid")
    with check.assertRaises(ExportError) as caught:
        normalize_accounts([])
    check.assertEqual(caught.exception.code, "roster_invalid")
    check.assertEqual(ExportError("hidden", ["bad"]).code, "export_failed")
    check.assertEqual(_adapter_error_code('noise {"code":"unsupported_account","message":"secret"}'), "unsupported_account")
    check.assertEqual(_adapter_error_code('{"code": ["bad"]}'), "adapter_unavailable")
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
        with check.assertRaisesRegex(ExportError, "15 秒") as caught:
            read_cockpit()
        check.assertEqual(caught.exception.code, "cli_timeout")
    with patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, "command", "private")):
        with check.assertRaisesRegex(ExportError, "^((?!private).)*$"):
            read_cockpit()
    with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, "invalid-json", "")):
        with check.assertRaisesRegex(ExportError, "格式异常"):
            read_cockpit()
    preview = EmailSession()
    first = preview.list_items(accounts)
    check.assertNotIn("@example.invalid", json.dumps(first).lower())
    ids = {item["label"]: item["choiceId"] for item in first["items"]}
    removed_label = next(item["label"] for item in first["items"] if "CON" in item["label"])
    refreshed = preview.list_items(accounts)
    check.assertEqual(ids, {item["label"]: item["choiceId"] for item in refreshed["items"]})
    disappearing = preview.list_items(accounts[:-1])
    check.assertNotIn(ids[removed_label], {item["choiceId"] for item in disappearing["items"]})
    reappeared = preview.list_items(accounts)
    check.assertNotEqual(
        ids[removed_label],
        next(item["choiceId"] for item in reappeared["items"] if item["label"] == removed_label),
    )
    other_session = EmailSession().list_items(accounts)
    check.assertNotEqual(first["items"][0]["choiceId"], other_session["items"][0]["choiceId"])
    merged_session = EmailSession()
    merged_items = {item["label"]: item for item in merged_session.list_items(accounts)["items"]}
    with patch(f"{__name__}.read_cockpit", return_value=accounts):
        merged = merged_session.preview([merged_items["暂缓使用"]["key"], merged_items["Ab"]["key"]])
        check.assertEqual((merged["members"], merged["emails"], merged["tagCount"]), (4, 1, 2))
        check.assertEqual(merged_session.resolve(merged["key"])[1], pick)
    key = next(item["key"] for item in reappeared["items"] if item["label"] == "暂缓使用")
    with patch(f"{__name__}.read_cockpit", return_value=accounts):
        check.assertEqual(preview.resolve(key), ("暂缓使用", pick))
        with check.assertRaises(ExportError) as caught:
            preview.resolve(key)
        check.assertEqual(caught.exception.code, "preview_expired")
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
    parser.add_argument("--domain", help="仅导出标签内该完整邮箱域名，例如 outlook.com；省略则导出全部后缀")
    parser.add_argument("--format", choices=("emails", "credentials"), default="emails",
                        help="默认仅邮箱；credentials 为邮箱----密码----2FA密钥")
    parser.add_argument("--confirm-sensitive-export", action="store_true", help="确认将登录凭据保存到明文 TXT")
    args = parser.parse_args()
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    if args.domain is not None and args.tag is None and not args.untagged:
        parser.error("--domain 需与 --tag 或 --untagged 一起使用。")
    if args.self_test:
        self_test()
        return 0
    if args.tag is not None and not args.tag.strip():
        parser.error("--tag 需要非空标签名。导出无标签账号请用 --untagged。")
    if args.format == "credentials" or args.confirm_sensitive_export:
        if not (args.format == "credentials" and args.confirm_sensitive_export
                and (args.tag is not None or args.untagged)):
            parser.error("三列资料导出需同时指定 --tag 或 --untagged、--format credentials 和 --confirm-sensitive-export。")
    try:
        if args.list_tags:
            accounts = read_cockpit()
            print(f"Codex 导入账号共 {len(accounts)} 个")
            for tag, count in list_tags(accounts):
                print(f"{count:4}  {label_text(tag)}")
        elif args.tag is not None or args.untagged:
            domain = normalize_domain(args.domain) if args.domain is not None else None
            picked = select(read_cockpit(), args.tag, domain)
            folder = args.output_dir if args.output_dir is not None else default_output_dir()
            if args.format == "credentials":
                result = export_credentials(picked, args.tag)
                saved = write_txt(folder, args.tag, result.contents, credentials=True)
                print(f"已导出 {result.count} 行；密码空列 {result.missing_password} 行；2FA 空列 {result.missing_2fa} 行。")
            else:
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
