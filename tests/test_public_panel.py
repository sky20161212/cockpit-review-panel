"""Offline regression suite. Use --root to test a separate checkout on Windows."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
import http.client
import json
import os
from pathlib import Path
from runpy import run_path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
TAGGED = "研究批次"
UNTAGGED = "（无标签账号）"
RECOVERED = "需要重新授权"

HTTP_FIXTURE = """
import json
import os
from pathlib import Path
from runpy import run_path
import socket
import subprocess
import sys
from unittest.mock import patch

panel, roster = sys.argv[1:]

def unexpected(*args, **kwargs):
    print("Unexpected external operation in offline HTTP test", file=sys.stderr, flush=True)
    raise AssertionError("Unexpected external operation")

def run_cli(argv, **kwargs):
    expected = [os.environ["COCKPIT_CLI"], "account", "list", "codex", "--json"]
    if [str(arg) for arg in argv] != expected:
        unexpected()
    return subprocess.CompletedProcess(argv, 0, Path(roster).read_text(encoding="utf-8"), "")

sys.argv = [panel, "serve", "--no-open"]
with (
    patch("subprocess.run", side_effect=run_cli),
    patch("subprocess.Popen", side_effect=unexpected),
    patch.object(socket.socket, "connect", unexpected),
):
    run_path(panel, run_name="__main__")
"""


def email_roster():
    entries = [
        ("alice@example.invalid", "Plus", [TAGGED, RECOVERED]),
        ("bob@example.invalid", "Team", [TAGGED]),
        ("ALICE@Example.invalid", "Plus", [TAGGED]),
        ("key-fixture@example.invalid", "API_KEY", [TAGGED]),
        ("malformed-fixture", "Plus", [TAGGED]),
        ("untagged@示例.invalid", "Plus", []),
    ]
    return [dict(id=f"fixture-account-{index}", email=email, plan=plan, tags=tags)
            for index, (email, plan, tags) in enumerate(entries)]


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.cli = self.home / "cockpit-cli.exe"
        guard = patch.dict(os.environ, {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "LOCALAPPDATA": str(self.home / "Local"),
            "APPDATA": str(self.home / "Roaming"),
            "COCKPIT_REVIEW_HOME": str(self.home),
            "COCKPIT_CLI": str(self.cli),
            "COCKPIT_REVIEW_BACKEND": str(self.home / "adapter.exe"),
        })
        guard.start()
        self.addCleanup(guard.stop)
        self.ctx = run_path(str(ROOT / "cockpit-review-panel.py"))["collect"].__globals__
        self.ctx["set_write_permission"](False)

    def test_cli_defaults_and_environment(self):
        for args in (["review"], ["review-only"], ["review", "--allow-write"]):
            with self.subTest(args=args), patch.object(sys, "argv", ["panel", *args]):
                os.environ["COCKPIT_REVIEW_ALLOW_WRITE"] = "1"
                collect = Mock(side_effect=RuntimeError("read-only"))
                sync = Mock(side_effect=AssertionError("unexpected write"))
                with patch.dict(self.ctx, collect=collect, review_and_sync=sync, exclusive=nullcontext):
                    with self.assertRaisesRegex(RuntimeError, "read-only"):
                        self.ctx["main"]()
                    sync.assert_not_called()
                    self.assertNotIn("COCKPIT_REVIEW_ALLOW_WRITE", os.environ)

    def test_no_write_without_opt_in(self):
        ctx = self.ctx
        with patch.object(subprocess, "run", side_effect=AssertionError("external process")):
            for fn, args in [(ctx["review_and_sync"], ()), (ctx["check_recovery"], (print, "manual")),
                             (ctx["dispatch_sensitive"], ("apply", {}, print)),
                             (ctx["dispatch_sensitive"], ("rollback", {}, print)),
                             (ctx["addon"]("schedule")["configure"], (ctx, 3, False, True))]:
                with self.assertRaisesRegex(ctx["Problem"], "只读"):
                    fn(*args)

    def test_permission_requires_explicit_boolean(self):
        for value in (False, None, 1, "1", True):
            self.ctx["set_write_permission"](value)
            self.assertEqual(self.ctx["WRITES_ENABLED"], value is True)
            self.assertEqual(os.getenv("COCKPIT_REVIEW_ALLOW_WRITE") == "1", value is True)

    def test_scheduled_consent_and_reset(self):
        run = self.ctx["addon"]("schedule")["run_scheduled"]
        for enabled, sync, fail in ((False, True, False), (True, False, False), (True, True, False), (True, True, True)):
            with self.subTest(enabled=enabled, sync=sync, fail=fail):
                calls = []
                def operation(**kwargs):
                    calls.append(self.ctx["WRITES_ENABLED"])
                    if fail:
                        raise RuntimeError("fixture")
                    return {"rows": [], "syncResult": {"changed": 0}}
                state = dict(enabled=enabled, syncLabels=sync, notify=False)
                with patch.dict(run.__globals__, get_status=lambda ctx: state, _record=Mock()), \
                     patch.dict(self.ctx, exclusive=nullcontext, collect=operation, review_and_sync=operation):
                    self.assertEqual(run(self.ctx), int(fail))
                    self.assertEqual(calls, [sync] if enabled else [])
                    self.assertFalse(self.ctx["WRITES_ENABLED"])

    def test_privacy_projection_rejects_unexpected_fields(self):
        secret = "private@example.invalid"
        record = dict(key="raw-key", plan="Team", space=secret, email=secret, reason=secret,
                      tag="待评估", suggest="正常使用", extra=secret, status="available")
        snapshot = dict(rows=[record], extra=secret, model=secret, notes=[secret],
                        service=dict(extra=secret), observed={secret: 13}, criteria=dict(extra=secret))
        public = self.ctx["safe_view"](snapshot)
        self.assertNotIn(secret, json.dumps(public, ensure_ascii=False))
        self.assertNotIn("raw-key", json.dumps(public))
        self.assertEqual(self.ctx["safe_view"](snapshot, local=True)["rows"][0]["email"], secret)
        self.assertEqual(snapshot["rows"][0]["key"], "raw-key")
        self.assertEqual(public, self.ctx["safe_view"](snapshot))

    def test_protected_storage_round_trip(self):
        ctx = self.ctx
        target = self.home / "baseline.json"
        ctx["write"](target, {"example": "private@example.invalid"})
        self.assertNotIn(b"example.invalid", target.read_bytes())
        self.assertTrue(target.read_bytes().startswith(ctx["PRIV"]["PREFIX"]))
        self.assertEqual(ctx["read"](target)["example"], "private@example.invalid")

    def test_label_boundaries(self):
        decide = self.ctx["loadmod"]("plan-cockpit-member-labels")["decide"]
        for count, failed, expected in [(50, 1, "正常使用"), (50, 2, "观察使用"), (40, 2, "优先复测"),
                                        (20, 3, "暂缓使用"), (49, 0, "待评估")]:
            row = dict(day=dict(n=count, failed=failed), dayFixed=dict(n=count, failed=failed),
                       recent=dict(n=0, hit=0, after=dict(failed=0)))
            self.assertEqual(decide(row)[0], expected)

    def test_export_formula_is_literal(self):
        module = self.ctx["loadmod"]("cockpit-panel-excel")
        for cell in ("=1+1", "+123", "@test", "-1"):
            self.assertEqual(module["ExcelStyle"].changes_literal(cell), "'" + cell)

    def test_demo_end_to_end(self):
        target = self.home / "demo.html"
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", ROOT / "cockpit-review-panel.py",
                                 "demo", "--output", target], capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        html = target.read_text(encoding="utf-8")
        packet, _ = json.JSONDecoder().raw_decode(html.split("const INITIAL=", 1)[1])
        self.assertEqual(packet["data"]["service"]["n"], 284)
        self.assertTrue(packet["data"]["demo"])
        self.assertFalse(packet["data"]["canApply"])
        self.assertNotIn("@example.invalid", html)

    @contextmanager
    def loopback(self, accounts=()):
        roster = self.home / "fixture-roster.json"
        self.save_roster(roster, accounts)
        self.cli.touch()
        env = dict(os.environ, COCKPIT_REVIEW_ALLOW_WRITE="1")
        command = [sys.executable, "-X", "utf8", "-B", "-c", HTTP_FIXTURE,
                   ROOT / "cockpit-review-panel.py", roster]
        with ThreadPoolExecutor(max_workers=1) as reader, subprocess.Popen(
            command, env=env, cwd=self.home, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8"
        ) as proc:
            ready = reader.submit(proc.stdout.readline)
            try:
                url = urlsplit(ready.result(timeout=10).strip())
                self.assertEqual(url.hostname, "127.0.0.1")
                headers = {"Content-Type": "application/json", "Origin": "http://" + url.netloc,
                           "X-Panel": url.fragment}

                def post(payload, override=None):
                    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
                    try:
                        conn.request("POST", "/api", json.dumps(payload), {**headers, **(override or {})})
                        res = conn.getresponse()
                        return res.status, res.getheader("Content-Type"), res.read()
                    finally:
                        conn.close()

                yield post, roster
            finally:
                proc.terminate()
                ready.result(timeout=10)
                _, errors = proc.communicate(timeout=10)
                self.assertEqual(errors, "")

    @staticmethod
    def save_roster(path, accounts):
        path.write_text(json.dumps({"accounts": accounts}, ensure_ascii=False), encoding="utf-8")

    def test_loopback_permissions(self):
        with self.loopback() as (post, _):
            for override in ({"X-Panel": "wrong"}, {"Origin": "https://example.invalid"}, {"Host": "example.invalid"}):
                self.assertEqual(post({"act": "load"}, override)[0], 403)
            self.assertFalse(json.loads(post({"act": "load"})[2])["writesEnabled"])
            for act in ("apply", "rollback", "reviewSync", "schedule"):
                status, _, reply = post({"act": act, "syncLabels": True, "confirm": "sync-all-reviewed-labels"})
                self.assertEqual(status, 400)
                self.assertIn("只读", json.loads(reply)["error"])

    def email_tags(self, post):
        status, _, body = post({"act": "emailTags", "confirm": "list-local-tags"})
        self.assertEqual(status, 200, body)
        reply = json.loads(body)
        return reply["total"], {item["label"]: item for item in reply["items"]}, body

    def assert_email_download(self, post, key, emails):
        status, mime, body = post({"act": "emailTxt", "key": key, "confirm": "export-real-emails"})
        self.assertEqual(status, 200, body)
        self.assertEqual(mime, "text/plain; charset=utf-8")
        text = body.decode("utf-8")
        self.assertTrue(text.endswith("\r\n"))
        self.assertCountEqual(text[:-2].split("\r\n"), emails)

    def test_email_tags_are_anonymous_without_review(self):
        accounts = email_roster()
        with self.loopback(accounts) as (post, _):
            packet = json.loads(post({"act": "load"})[2])
            self.assertIsNone(packet["data"])
            self.assertEqual(packet["history"], [])
            total, items, body = self.email_tags(post)
        self.assertEqual(total, len(accounts))
        self.assertEqual(set(items), {TAGGED, UNTAGGED, RECOVERED})
        self.assertEqual(len({item["key"] for item in items.values()}), len(items))
        fields = ("members", "emails", "apiKeys", "invalid", "duplicates")
        expected = {TAGGED: (5, 2, 1, 1, 1), UNTAGGED: (1, 1, 0, 0, 0), RECOVERED: (1, 1, 0, 0, 0)}
        for label, item in items.items():
            with self.subTest(label=label):
                self.assertEqual(set(item), {"label", "key", "cleanup", *fields})
                self.assertRegex(item["key"], r"\A[0-9a-f]{64}\Z")
                self.assertIs(item["cleanup"], label == RECOVERED)
                self.assertEqual(tuple(item[name] for name in fields), expected[label])
        public = json.dumps(json.loads(body), ensure_ascii=False).casefold()
        for account in accounts:
            self.assertNotIn(account["email"].casefold(), public)
            self.assertNotIn(account["id"], public)

    def test_email_actions_require_confirmation_valid_key_and_write_permission(self):
        with self.loopback(email_roster()) as (post, _):
            self.assertEqual(post({"act": "emailTags"})[0], 400)
            _, items, _ = self.email_tags(post)
            key = items[TAGGED]["key"]
            self.assertEqual(post({"act": "emailTxt", "key": key})[0], 400)
            for invalid in ("../wrong.txt", "g" * 64, "0" * 63, "0" * 64):
                with self.subTest(key=invalid):
                    status, _, _ = post({"act": "emailTxt", "key": invalid, "confirm": "export-real-emails"})
                    self.assertIn(status, (400, 409))
            cleanup_key = items[RECOVERED]["key"]
            status, _, body = post({"act": "emailCleanup", "key": cleanup_key, "confirm": "clean-recovered-tag"})
            self.assertEqual(status, 400)
            self.assertIn("只读", json.loads(body)["error"])

    def test_email_download_filters_and_supports_untagged_accounts(self):
        with self.loopback(email_roster()) as (post, _):
            _, items, _ = self.email_tags(post)
            key = items[TAGGED]["key"]
            self.assert_email_download(post, key, ("alice@example.invalid", "bob@example.invalid"))
            status, _, body = post({"act": "emailTxt", "key": key, "confirm": "export-real-emails"})
            self.assertIn(status, (400, 409))
            self.assertNotIn(b"@example.invalid", body)
            _, items, _ = self.email_tags(post)
            self.assert_email_download(post, items[UNTAGGED]["key"], ("untagged@示例.invalid",))
            self.assertEqual(list(self.home.rglob("*.txt")), [])

    def test_email_download_rejects_stale_roster(self):
        accounts = email_roster()
        with self.loopback(accounts) as (post, roster):
            _, items, _ = self.email_tags(post)
            stale_key = items[TAGGED]["key"]
            accounts[1]["email"] = "changed@example.invalid"
            self.save_roster(roster, accounts)
            status, _, body = post({"act": "emailTxt", "key": stale_key, "confirm": "export-real-emails"})
            self.assertIn(status, (400, 409))
            self.assertNotIn(b"@example.invalid", body)
            _, items, _ = self.email_tags(post)
            self.assertNotEqual(items[TAGGED]["key"], stale_key)
            self.assert_email_download(post, items[TAGGED]["key"], ("alice@example.invalid", "changed@example.invalid"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    options, extra = parser.parse_known_args()
    ROOT = options.root.resolve()
    unittest.main(argv=[sys.argv[0], *extra])
