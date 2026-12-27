"""Offline regression suite. Use --root to test a separate checkout on Windows."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout
import http.client
import io
import json
import os
from pathlib import Path
from runpy import run_path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
TAGGED = "研究批次"
UNTAGGED = "（无标签账号）"
RECOVERED = "需要重新授权"
CREDENTIAL_ACTION = "emailCredentialsTxt"
CREDENTIAL_CONFIRMATION = "export-account-credentials"
RUNTIME_PRIVATE = "runtime-private-fixture@example.invalid"

HTTP_FIXTURE = """
import json
import os
from pathlib import Path
from runpy import run_path
import socket
import subprocess
import sys
from unittest.mock import patch

panel, roster, credentials, calls, changed_roster, runtime_calls = map(Path, sys.argv[1:])

def unexpected(*args, **kwargs):
    print("Unexpected external operation in offline HTTP test", file=sys.stderr, flush=True)
    raise AssertionError("Unexpected external operation")

def run_cli(argv, **kwargs):
    command = [str(arg) for arg in argv]
    doctor = [os.environ["COCKPIT_CLI"], "doctor", "--json"]
    capabilities = [os.environ["COCKPIT_REVIEW_BACKEND"], "capabilities"]
    if command in (doctor, capabilities):
        if not runtime_calls.exists():
            unexpected()
        with runtime_calls.open("a", encoding="utf-8") as marker:
            marker.write(command[1] + "\\n")
        private = "runtime-private-fixture@example.invalid"
        payload = ({"connected": True, "targets": [{"email": private}]} if command == doctor
                   else {"version": "0.4.0", "protocol": 1, "features": ["metadata", "credential_export"],
                         "ignored": private})
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), private)
    if command == [os.environ["COCKPIT_CLI"], "account", "list", "codex", "--json"]:
        return subprocess.CompletedProcess(argv, 0, roster.read_text(encoding="utf-8"), "")
    backend = [os.environ["COCKPIT_REVIEW_BACKEND"], "export-credentials", "--confirm-sensitive-export"]
    if command != backend or not credentials.is_file():
        unexpected()
    with calls.open("ab") as marker:
        marker.write(b".")
    rows = json.loads(credentials.read_text(encoding="utf-8"))
    requested = {row["id"] for row in json.loads(kwargs["input"])}
    if changed_roster.is_file():
        changed_roster.replace(roster)
    selected = [row for row in rows if row["id"] in requested]
    return subprocess.CompletedProcess(argv, 0, json.dumps({"rows": selected}), "")

sys.argv = [str(panel), "serve", "--no-open"]
if os.environ.get("PANEL_PENDING_FIXTURE") == "1":
    sys.argv.append("--allow-write")
with (
    patch("subprocess.run", side_effect=run_cli),
    patch("subprocess.Popen", side_effect=unexpected),
    patch.object(socket.socket, "connect", unexpected),
):
    ctx = run_path(panel)["main"].__globals__
    if os.environ.get("PANEL_PENDING_FIXTURE") == "1":
        real_loader = ctx["loadmod"]
        def fixture_loader(name):
            if name == "clear-cockpit-reauth-tags":
                return {"preview_pending": lambda *a: (
                    dict(pending=2, tagged=1, absent=1, missing=0), "fixture-guard")}
            return real_loader(name)
        def resolve(expected, progress):
            assert expected == "fixture-guard"
            with calls.open("a", encoding="utf-8") as stream:
                stream.write("resolved\\n")
            return dict(cleared=1, reconciled=1, pending=0)
        ctx.update(loadmod=fixture_loader, resolve_pending_recovery=resolve)
    ctx["main"]()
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


def credential_rows():
    alice, bob, duplicate, _, _, untagged = email_roster()
    return [dict(id=account["id"], email=account["email"],
                 account_password=password, two_factor_secret=secret)
            for account, password, secret in (
                (alice, " 密码-fixture ", "TOTP-FIXTURE"),
                (bob, None, ""),
                (duplicate, " 密码-fixture ", "TOTP-FIXTURE"),
                (untagged, "", " 种子-fixture "),
            )]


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
        Path(os.environ["COCKPIT_REVIEW_BACKEND"]).touch()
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

    def test_runtime_status_reports_only_allowlisted_fields(self):
        self.cli.touch()
        private = RUNTIME_PRIVATE
        doctor = dict(connected=True, targets=[dict(email=private)], protocolVersion=1)
        adapter = dict(version="0.4.0", protocol=1, features=["credential_export", "metadata", private],
                       unknown=private)
        replies = [subprocess.CompletedProcess([], 0, json.dumps(value), private)
                   for value in (doctor, adapter)]
        with patch.object(subprocess, "run", side_effect=replies) as run:
            status = self.ctx["runtime_status"]()
        self.assertEqual(status, {"appVersion": self.ctx["APP_VERSION"], "cli": {"state": "connected"},
                                  "adapter": {"state": "ready", "version": "0.4.0"}})
        self.assertNotIn(private, json.dumps(status))
        self.assertEqual([call.args for call in run.call_args_list],
                         [([str(self.cli), "doctor", "--json"],),
                          ([os.environ["COCKPIT_REVIEW_BACKEND"], "capabilities"],)])
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["timeout"], 5)
            self.assertTrue(call.kwargs["capture_output"])
            self.assertNotIn("input", call.kwargs)
        self.assertFalse(self.ctx["WRITES_ENABLED"])
        self.assertNotIn("COCKPIT_REVIEW_ALLOW_WRITE", os.environ)

    def test_runtime_status_skips_missing_executables(self):
        Path(os.environ["COCKPIT_REVIEW_BACKEND"]).unlink()
        with patch.object(subprocess, "run", side_effect=AssertionError("unexpected process")) as run:
            status = self.ctx["runtime_status"]()
        run.assert_not_called()
        self.assertEqual(status["cli"], {"state": "missing"})
        self.assertEqual(status["adapter"], {"state": "missing", "version": None})

    def test_runtime_status_classifies_process_failures_without_leaking(self):
        self.cli.touch()
        private = RUNTIME_PRIVATE
        cases = (
            ("timeout", subprocess.TimeoutExpired([private], 5, output=private, stderr=private),
             "timeout", "timeout"),
            ("os error", OSError(private), "unavailable", "unavailable"),
            ("nonzero", subprocess.CompletedProcess([], 5, '{"connected":true}', private),
             "unavailable", "unavailable"),
            ("malformed JSON", subprocess.CompletedProcess([], 0, private, private),
             "invalid", "incompatible"),
            ("non-object JSON", subprocess.CompletedProcess([], 0, json.dumps([private]), private),
             "invalid", "incompatible"),
            ("invalid UTF-8", UnicodeDecodeError("utf-8", b"\xff", 0, 1, private),
             "invalid", "incompatible"),
        )
        for name, response, cli_state, adapter_state in cases:
            with self.subTest(case=name), patch.object(subprocess, "run", side_effect=[response, response]) as run:
                status = self.ctx["runtime_status"]()
                self.assertEqual(run.call_count, 2)
                self.assertEqual(status["cli"], {"state": cli_state})
                self.assertEqual(status["adapter"], {"state": adapter_state, "version": None})
                self.assertNotIn(private, json.dumps(status))

    def test_runtime_status_validates_connection_and_adapter_contract(self):
        self.cli.touch()
        capabilities = dict(version="0.4.0", protocol=1, features=["credential_export", "metadata"])
        private = RUNTIME_PRIVATE
        cases = (
            (dict(connected=False), capabilities, "disconnected", "ready", "0.4.0"),
            (dict(connected=0), dict(capabilities, protocol=True), "invalid", "incompatible", "0.4.0"),
            (dict(connected=1), dict(capabilities, protocol=2), "invalid", "incompatible", "0.4.0"),
            (dict(connected="true"), dict(capabilities, features=["metadata"]), "invalid", "incompatible", "0.4.0"),
            ({}, dict(capabilities, features="credential_export metadata"), "invalid", "incompatible", "0.4.0"),
            (dict(connected=True), dict(capabilities, version="0.4.0-" + private), "connected", "incompatible", None),
            (dict(connected=True), dict(capabilities, version=4), "connected", "incompatible", None),
        )
        for doctor, adapter, cli_state, adapter_state, version in cases:
            replies = [subprocess.CompletedProcess([], 0, json.dumps(value), private) for value in (doctor, adapter)]
            with self.subTest(cli=doctor, adapter=adapter), patch.object(subprocess, "run", side_effect=replies):
                status = self.ctx["runtime_status"]()
                self.assertEqual(status["cli"], {"state": cli_state})
                self.assertEqual(status["adapter"], {"state": adapter_state, "version": version})
                self.assertNotIn(private, json.dumps(status))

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

    def credential_selection(self, label=TAGGED, accounts=None):
        exporter = self.ctx["loadmod"]("export-cockpit-tag-emails")
        roster = {row["id"]: row for row in (email_roster() if accounts is None else accounts)}
        return exporter, exporter["select"](exporter["normalize_accounts"](roster), label)

    def test_credential_export_formats_utf8_and_counts_unique_missing_fields(self):
        rows = credential_rows()
        rows[0]["email"] = "ALICE@example.invalid"
        exporter, selection = self.credential_selection()
        output = exporter["credential_bytes"](selection, list(reversed(rows[:3])))
        self.assertEqual(output.contents, (
            "alice@example.invalid---- 密码-fixture ----TOTP-FIXTURE\r\n"
            "bob@example.invalid--------\r\n"
        ).encode("utf-8"))
        self.assertEqual((output.count, output.missing_password, output.missing_2fa), (2, 1, 1))

        _, selection = self.credential_selection(None)
        output = exporter["credential_bytes"](selection, rows[3:])
        self.assertEqual(output.contents, "untagged@示例.invalid-------- 种子-fixture \r\n".encode("utf-8"))
        self.assertEqual((output.count, output.missing_password, output.missing_2fa), (1, 1, 0))

    def test_credential_export_requires_exact_selected_identities_and_fields(self):
        exporter, selection = self.credential_selection()
        alice, bob, duplicate, unrelated = credential_rows()
        wrong_email = dict(bob, email="wrong@example.invalid")
        extra_field = dict(bob, oauth_access_token="unexpected-fixture-field")
        missing_field = {key: value for key, value in bob.items() if key != "two_factor_secret"}
        for reason, rows in (
            ("missing row", [alice, bob]),
            ("extra row", [alice, bob, duplicate, unrelated]),
            ("duplicate ID", [alice, bob, alice]),
            ("unselected ID", [alice, bob, unrelated]),
            ("mismatched email", [alice, wrong_email, duplicate]),
            ("extra field", [alice, extra_field, duplicate]),
            ("missing field", [alice, missing_field, duplicate]),
        ):
            with self.subTest(reason=reason), self.assertRaises(exporter["ExportError"]) as caught:
                exporter["credential_bytes"](selection, rows)
            self.assertNotIn("unexpected-fixture-field", str(caught.exception))
            self.assertNotIn("TOTP-FIXTURE", str(caught.exception))
            self.assertNotIn("@example.invalid", str(caught.exception).casefold())

    def test_credential_export_rejects_conflicts_and_unsafe_fields_without_leaking(self):
        exporter, selection = self.credential_selection()
        for field in ("account_password", "two_factor_secret"):
            rows = credential_rows()[:3]
            rows[2][field] = "conflicting-fixture"
            with self.subTest(conflict=field), self.assertRaises(exporter["ExportError"]) as caught:
                exporter["credential_bytes"](selection, rows)
            self.assertNotIn("conflicting-fixture", str(caught.exception))
            self.assertNotIn("@example.invalid", str(caught.exception).casefold())

        for field in ("account_password", "two_factor_secret"):
            for value in ("unsafe-fixture\nextra", "unsafe-fixture\r", "unsafe-fixture----extra",
                          "unsafe-fixture\x00", "unsafe-fixture\x7f", "unsafe-fixture\x85",
                          "unsafe-fixture\u2028", 123):
                rows = credential_rows()[:3]
                rows[1][field] = value
                with self.subTest(field=field, value=value), self.assertRaises(exporter["ExportError"]) as caught:
                    exporter["credential_bytes"](selection, rows)
                self.assertNotIn("unsafe-fixture", str(caught.exception))
                self.assertNotIn("@example.invalid", str(caught.exception).casefold())

        accounts = email_roster()[:1]
        accounts[0]["email"] = "unsafe----email@example.invalid"
        exporter, selection = self.credential_selection(accounts=accounts)
        self.assertEqual(selection.emails, (accounts[0]["email"],))
        rows = [dict(credential_rows()[0], email=accounts[0]["email"])]
        with self.assertRaises(exporter["ExportError"]) as caught:
            exporter["credential_bytes"](selection, rows)
        self.assertNotIn(accounts[0]["email"], str(caught.exception))

    def test_credential_export_rejects_password_suffix_that_merges_with_delimiter(self):
        exporter, selection = self.credential_selection(RECOVERED)
        row = credential_rows()[0]
        for suffix in ("-", "--", "---"):
            with self.subTest(suffix=suffix), self.assertRaises(exporter["ExportError"]) as caught:
                exporter["credential_bytes"](selection, [dict(row, account_password="unsafe-fixture" + suffix)])
            self.assertNotIn("unsafe-fixture", str(caught.exception))

        row.update(account_password="---fixture-password", two_factor_secret="---fixture-secret---")
        output = exporter["credential_bytes"](selection, [row])
        self.assertEqual(output.contents.decode("utf-8").rstrip("\r\n").split("----"),
                         [row[name] for name in ("email", "account_password", "two_factor_secret")])

    def test_credential_export_rejects_idn_email_suffix_that_merges_with_delimiter(self):
        accounts = email_roster()[:1]
        accounts[0]["email"] = "fixture@domain.例-"
        exporter, selection = self.credential_selection(accounts=accounts)
        self.assertEqual(selection.emails, (accounts[0]["email"],))
        row = dict(credential_rows()[0], email=accounts[0]["email"])
        with self.assertRaises(exporter["ExportError"]):
            exporter["credential_bytes"](selection, [row])

    def test_credential_cli_requires_explicit_confirmation_before_reading(self):
        exporter, _ = self.credential_selection()
        main = exporter["main"]
        read = Mock(side_effect=AssertionError("unexpected roster read"))
        export = Mock(side_effect=AssertionError("unexpected credential read"))
        output = self.home / "export"
        for args in (
            ["--tag", TAGGED, "--format", "credentials"],
            ["--untagged", "--format", "credentials"],
            ["--tag", TAGGED, "--format", "credentials", "--confirm-sensitive"],
            ["--tag", TAGGED, "--confirm-sensitive-export"],
            ["--format", "credentials", "--confirm-sensitive-export"],
        ):
            with self.subTest(args=args), redirect_stderr(io.StringIO()), \
                 patch.object(sys, "argv", ["export", *args, "--output-dir", str(output)]), \
                 patch.dict(main.__globals__, read_cockpit=read, export_credentials=export):
                with self.assertRaises(SystemExit) as caught:
                    main()
                self.assertEqual(caught.exception.code, 2)
        read.assert_not_called()
        export.assert_not_called()
        self.assertFalse(output.exists())

    def test_credential_cli_saves_only_to_requested_file_and_reports_missing_counts(self):
        exporter, selection = self.credential_selection()
        main = exporter["main"]
        contents = (b"one@example.invalid----fixture-cli-password----fixture-cli-secret\r\n"
                    b"two@example.invalid--------\r\n"
                    b"three@example.invalid----other-fixture-password----\r\n")
        result = exporter["CredentialExport"](contents=contents, missing_password=1, missing_2fa=2, count=3)
        read = Mock(return_value=selection.members)
        export = Mock(return_value=result)
        output = self.home / "explicit-output"
        args = ["export", "--tag", TAGGED, "--format", "credentials", "--confirm-sensitive-export",
                "--output-dir", str(output)]
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr, \
             patch.object(sys, "argv", args), \
             patch.dict(main.__globals__, read_cockpit=read, export_credentials=export):
            self.assertEqual(main(), 0)
        read.assert_called_once_with()
        export.assert_called_once_with(selection, TAGGED)
        saved, = output.iterdir()
        self.assertEqual(saved.suffix, ".txt")
        self.assertEqual(saved.read_bytes(), contents)
        self.assertEqual(list(self.home.rglob("*.txt")), [saved])
        self.assertEqual(stderr.getvalue(), "")
        printed = stdout.getvalue()
        for expected in ("已导出 3 行", "密码空列 1 行", "2FA 空列 2 行", str(saved.resolve())):
            self.assertIn(expected, printed)
        for private in ("@example.invalid", "fixture-cli-password", "fixture-cli-secret", "other-fixture-password"):
            self.assertNotIn(private, printed)

    def test_read_credentials_sends_only_selected_identity_projection(self):
        exporter, selection = self.credential_selection()
        rows = credential_rows()[:3]
        reply = subprocess.CompletedProcess([], 0, json.dumps({"rows": rows}), "")
        with patch.object(subprocess, "run", return_value=reply) as run:
            self.assertEqual(exporter["read_credentials"](selection), rows)
        argv, = run.call_args.args
        self.assertEqual([str(arg) for arg in argv], [os.environ["COCKPIT_REVIEW_BACKEND"],
                         "export-credentials", "--confirm-sensitive-export"])
        kwargs = run.call_args.kwargs
        self.assertIs(kwargs["capture_output"], True)
        self.assertEqual(kwargs["encoding"], "utf-8")
        self.assertEqual(kwargs["errors"], "strict")
        self.assertGreater(kwargs["timeout"], 0)
        requests = json.loads(kwargs["input"])
        self.assertEqual(len(requests), 3)
        accounts = {account["id"]: account for account in email_roster()[:3]}
        for request in requests:
            self.assertEqual(set(request), {"id", "email", "tags"})
            account = accounts.pop(request["id"])
            self.assertEqual(request["email"], account["email"])
            self.assertCountEqual(request["tags"], account["tags"])

    def test_read_credentials_redacts_native_failures(self):
        exporter, selection = self.credential_selection()
        secret = "native-secret-fixture"
        failure_results = (subprocess.CompletedProcess([], 9, secret, secret),
                           subprocess.CompletedProcess([], 0, secret, secret),
                           subprocess.CompletedProcess([], 0, json.dumps({"error": secret}), ""),
                           subprocess.CompletedProcess([], 0, json.dumps({"rows": secret}), ""))
        failures = (OSError(secret), subprocess.TimeoutExpired([secret], 1, output=secret, stderr=secret),
                    UnicodeDecodeError("utf-8", secret.encode() + b"\xff", len(secret), len(secret) + 1, secret))
        for response in (*failure_results, *failures):
            with self.subTest(response=type(response).__name__), patch.object(subprocess, "run", side_effect=[response]) as run:
                with self.assertRaises(exporter["ExportError"]) as caught:
                    exporter["read_credentials"](selection)
                run.assert_called_once()
                self.assertNotIn(secret, str(caught.exception))
                self.assertNotIn("@example.invalid", str(caught.exception).casefold())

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
    def loopback(self, accounts=(), credentials=None, *, pending=False):
        roster = self.home / "fixture-roster.json"
        self.save_roster(roster, accounts)
        fixture = self.home / "fixture-credentials.json"
        if credentials is not None:
            fixture.write_text(json.dumps(credentials, ensure_ascii=False), encoding="utf-8")
        self.cli.touch()
        env = dict(os.environ, COCKPIT_REVIEW_ALLOW_WRITE="1", PANEL_PENDING_FIXTURE="1" if pending else "0")
        command = [sys.executable, "-X", "utf8", "-B", "-c", HTTP_FIXTURE,
                   ROOT / "cockpit-review-panel.py", roster, fixture,
                   self.home / "credential-calls", self.home / "changed-roster.json", self.home / "runtime-calls"]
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

                def post(payload, override=None, *, headers_out=None):
                    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
                    try:
                        conn.request("POST", "/api", json.dumps(payload), {**headers, **(override or {})})
                        res = conn.getresponse()
                        if headers_out is not None:
                            headers_out.update((name.casefold(), value) for name, value in res.getheaders())
                        return res.status, res.getheader("Content-Type"), res.read()
                    finally:
                        conn.close()

                post.url = url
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
            for act in ("apply", "rollback", "reviewSync", "schedule", "pendingPreview", "pendingResolve"):
                status, _, reply = post({"act": act, "syncLabels": True, "confirm": "sync-all-reviewed-labels"})
                self.assertEqual(status, 400)
                self.assertIn("只读", json.loads(reply)["error"])
            self.assertEqual(post({"act": "enableWrite"})[0], 400)

    def test_loopback_export_deep_link_serves_the_panel(self):
        with self.loopback() as (post, _):
            connection = http.client.HTTPConnection(post.url.hostname, post.url.port, timeout=5)
            try:
                connection.request("GET", "/?open=tag-emails")
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertIn(b"requestedTagEmails", response.read())
            finally:
                connection.close()

    def test_pending_recovery_http_nonce_is_confirmed_rotated_and_single_use(self):
        with self.loopback(pending=True) as (post, _):
            self.assertEqual(post({"act": "pendingPreview"}, {"X-Panel": "wrong"})[0], 403)
            first = json.loads(post({"act": "pendingPreview"})[2])
            second = json.loads(post({"act": "pendingPreview"})[2])
            self.assertNotEqual(first["nonce"], second["nonce"])
            self.assertEqual(set(second), {"pending", "tagged", "absent", "missing", "nonce"})
            self.assertNotIn("fixture-guard", json.dumps(second))
            self.assertEqual(post({"act": "pendingResolve", "nonce": first["nonce"],
                                   "confirm": "recheck-pending-recovery"})[0], 400)
            current = json.loads(post({"act": "pendingPreview"})[2])
            self.assertEqual(post({"act": "pendingResolve", "nonce": current["nonce"]})[0], 400)
            self.assertFalse((self.home / "credential-calls").exists())
            current = json.loads(post({"act": "pendingPreview"})[2])
            request = dict(act="pendingResolve", nonce=current["nonce"], confirm="recheck-pending-recovery")
            self.assertEqual(post(request)[0], 200)
            for _ in range(50):
                status = json.loads(post({"act": "status"})[2])
                if not status["busy"]:
                    break
                time.sleep(0.02)
            self.assertFalse(status["busy"])
            self.assertEqual(status["error"], "")
            self.assertEqual(post(request)[0], 400)
            self.assertEqual((self.home / "credential-calls").read_text().splitlines(), ["resolved"])

    def test_loopback_runtime_status_requires_session_and_is_on_demand(self):
        marker = self.home / "runtime-calls"
        marker.touch()
        app_version = self.ctx["APP_VERSION"]
        with self.loopback() as (post, _):
            status, _, body = post({"act": "load"})
            self.assertEqual(status, 200)
            load = json.loads(body)
            self.assertEqual(load["appVersion"], app_version)
            self.assertFalse(load["writesEnabled"])
            for override in ({"X-Panel": "wrong"}, {"Origin": "https://example.invalid"},
                             {"Host": "example.invalid"}):
                status, _, body = post({"act": "runtimeStatus"}, override)
                self.assertEqual(status, 403)
                self.assertEqual(json.loads(body)["code"], "session_invalid")
            self.assertEqual(marker.read_text(encoding="utf-8"), "")
            headers = {}
            status, mime, body = post({"act": "runtimeStatus"}, headers_out=headers)
            self.assertEqual(status, 200)
            self.assertEqual(mime, "application/json; charset=utf-8")
            self.assertIn("no-store", headers["cache-control"])
            self.assertEqual(json.loads(body), {
                "appVersion": app_version, "cli": {"state": "connected"},
                "adapter": {"state": "ready", "version": "0.4.0"},
            })
            self.assertNotIn(RUNTIME_PRIVATE.encode("utf-8"), body)
            self.assertEqual(marker.read_text(encoding="utf-8").splitlines(), ["doctor", "capabilities"])
            self.assertEqual(json.loads(post({"act": "load"})[2]), load)
            self.assertEqual(post({"act": "reviewSync", "confirm": "sync-all-reviewed-labels"})[0], 400)

    def email_tags(self, post):
        status, _, body = post({"act": "emailTags", "confirm": "list-local-tags"})
        self.assertEqual(status, 200, body)
        reply = json.loads(body)
        return reply["total"], {item["label"]: item for item in reply["items"]}, body

    def assert_email_download(self, post, key, emails):
        headers = {}
        status, mime, body = post({"act": "emailTxt", "key": key, "confirm": "export-real-emails"},
                                  headers_out=headers)
        self.assertEqual(status, 200, body)
        self.assertEqual(mime, "text/plain; charset=utf-8")
        self.assertRegex(headers["content-disposition"], r'\Aattachment; filename="cockpit-emails-\d{8}-\d{6}-\d{6}\.txt"\Z')
        self.assertIn("no-store", headers["cache-control"])
        self.assertEqual(headers["x-cockpit-export-count"], str(len(emails)))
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
        self.assertEqual(len({item["choiceId"] for item in items.values()}), len(items))
        fields = ("members", "emails", "apiKeys", "invalid", "duplicates")
        expected = {TAGGED: (5, 2, 1, 1, 1), UNTAGGED: (1, 1, 0, 0, 0), RECOVERED: (1, 1, 0, 0, 0)}
        for label, item in items.items():
            with self.subTest(label=label):
                self.assertEqual(set(item), {"label", "key", "choiceId", "cleanup", "domains", *fields})
                self.assertRegex(item["key"], r"\A[0-9a-f]{64}\Z")
                self.assertRegex(item["choiceId"], r"\A[A-Za-z0-9_-]{24}\Z")
                self.assertIs(item["cleanup"], label == RECOVERED)
                self.assertEqual(tuple(item[name] for name in fields), expected[label])
        public = json.dumps(json.loads(body), ensure_ascii=False).casefold()
        for account in accounts:
            self.assertNotIn(account["email"].casefold(), public)
            self.assertNotIn(account["id"], public)

    def test_email_actions_require_confirmation_valid_key_and_write_permission(self):
        with self.loopback(email_roster()) as (post, _):
            status, _, body = post({"act": "emailTags"})
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(body)["code"], "confirmation_required")
            _, items, _ = self.email_tags(post)
            key = items[TAGGED]["key"]
            self.assertEqual(post({"act": "emailTxt", "key": key})[0], 400)
            for invalid in ("../wrong.txt", "g" * 64, "0" * 63, "0" * 64):
                with self.subTest(key=invalid):
                    status, _, body = post({"act": "emailTxt", "key": invalid, "confirm": "export-real-emails"})
                    self.assertIn(status, (400, 409))
                    expected = "preview_expired" if invalid == "0" * 64 else "selection_invalid"
                    self.assertEqual(json.loads(body)["code"], expected)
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
            self.assertEqual(json.loads(body)["code"], "preview_expired")
            self.assertNotIn(b"@example.invalid", body)
            _, items, _ = self.email_tags(post)
            self.assert_email_download(post, items[UNTAGGED]["key"], ("untagged@示例.invalid",))
            self.assertEqual(list(self.home.rglob("*.txt")), [])

    def test_email_choice_id_survives_refresh_without_authorizing_export(self):
        with self.loopback(email_roster()) as (post, _):
            _, before, _ = self.email_tags(post)
            _, after, _ = self.email_tags(post)
            self.assertEqual({label: item["choiceId"] for label, item in before.items()},
                             {label: item["choiceId"] for label, item in after.items()})
            self.assertTrue({item["key"] for item in before.values()}.isdisjoint(
                item["key"] for item in after.values()))
            for key, expected in ((before[TAGGED]["key"], "preview_expired"),
                                  (after[TAGGED]["choiceId"], "selection_invalid")):
                status, _, body = post({"act": "emailTxt", "key": key, "confirm": "export-real-emails"})
                self.assertIn(status, (400, 409))
                self.assertEqual(json.loads(body)["code"], expected)
                self.assertNotIn(b"@example.invalid", body)
            self.assert_email_download(post, after[TAGGED]["key"], ("alice@example.invalid", "bob@example.invalid"))

    def test_email_download_rejects_stale_roster(self):
        accounts = email_roster()
        with self.loopback(accounts) as (post, roster):
            _, items, _ = self.email_tags(post)
            stale_key = items[TAGGED]["key"]
            accounts[1]["email"] = "changed@example.invalid"
            self.save_roster(roster, accounts)
            status, _, body = post({"act": "emailTxt", "key": stale_key, "confirm": "export-real-emails"})
            self.assertIn(status, (400, 409))
            self.assertEqual(json.loads(body)["code"], "selection_stale")
            self.assertNotIn(b"@example.invalid", body)
            _, items, _ = self.email_tags(post)
            self.assertNotEqual(items[TAGGED]["key"], stale_key)
            self.assert_email_download(post, items[TAGGED]["key"], ("alice@example.invalid", "changed@example.invalid"))

    def test_credential_download_requires_confirmation_and_consumes_key(self):
        marker = self.home / "credential-calls"
        with self.loopback(email_roster(), credential_rows()) as (post, _):
            load_before = post({"act": "load"})[2]
            status_before = post({"act": "status"})[2]
            self.assertFalse(json.loads(load_before)["writesEnabled"])
            _, items, preview = self.email_tags(post)
            request = {"act": CREDENTIAL_ACTION, "key": items[TAGGED]["key"]}
            confirmed = dict(request, confirm=CREDENTIAL_CONFIRMATION)
            for payload, override in ((request, None), (dict(request, confirm="export-real-emails"), None),
                                      (confirmed, {"X-Panel": "invalid-session"}),
                                      (dict(confirmed, key="0" * 64), None)):
                status, _, response = post(payload, override)
                self.assertIn(status, (400, 403, 409))
                self.assertNotIn(b"TOTP-FIXTURE", response)
            self.assertFalse(marker.exists())

            headers = {}
            status, mime, body = post(confirmed, headers_out=headers)
            self.assertEqual(status, 200, body)
            self.assertEqual(mime, "text/plain; charset=utf-8")
            self.assertEqual(body, ("alice@example.invalid---- 密码-fixture ----TOTP-FIXTURE\r\n"
                                    "bob@example.invalid--------\r\n").encode("utf-8"))
            self.assertRegex(headers["content-disposition"], r'\Aattachment; filename="cockpit-accounts-\d{8}-\d{6}-\d{6}\.txt"\Z')
            self.assertIn("no-store", headers["cache-control"])
            self.assertEqual(headers["x-cockpit-export-count"], "2")
            self.assertEqual(headers["x-cockpit-missing-password"], "1")
            self.assertEqual(headers["x-cockpit-missing-2fa"], "1")

            for replay in (confirmed, dict(request, act="emailTxt", confirm="export-real-emails")):
                status, _, response = post(replay)
                self.assertIn(status, (400, 409))
                self.assertEqual(json.loads(response)["code"], "preview_expired")
                self.assertNotIn(b"TOTP-FIXTURE", response)
                self.assertNotIn(b"@example.invalid", response)
            self.assertEqual(marker.read_bytes(), b".")
            self.assertEqual(post({"act": "load"})[2], load_before)
            self.assertEqual(post({"act": "status"})[2], status_before)
            self.assertNotIn(b"TOTP-FIXTURE", preview)
            self.assertEqual(list(self.home.rglob("*.txt")), [])

    def test_credential_download_rechecks_roster_before_and_after_read(self):
        marker = self.home / "credential-calls"
        accounts = email_roster()
        with self.loopback(accounts, credential_rows()) as (post, roster):
            _, items, _ = self.email_tags(post)
            request = {"act": CREDENTIAL_ACTION, "confirm": CREDENTIAL_CONFIRMATION,
                       "key": items[TAGGED]["key"]}
            accounts[1]["tags"] = []
            self.save_roster(roster, accounts)
            status, _, reply = post(request)
            self.assertIn(status, (400, 409))
            self.assertEqual(json.loads(reply)["code"], "selection_stale")
            self.assertNotIn(b"TOTP-FIXTURE", reply)
            self.assertFalse(marker.exists())

            self.save_roster(roster, email_roster())
            _, items, _ = self.email_tags(post)
            request["key"] = items[TAGGED]["key"]
            self.save_roster(self.home / "changed-roster.json", accounts)
            status, _, reply = post(request)
            self.assertIn(status, (400, 409))
            self.assertEqual(json.loads(reply)["code"], "selection_stale")
            self.assertNotIn(b"TOTP-FIXTURE", reply)
            self.assertNotIn(b"@example.invalid", reply)
            self.assertEqual(marker.read_bytes(), b".")
            self.save_roster(roster, email_roster())
            self.assertIn(post(request)[0], (400, 409))
            self.assertEqual(marker.read_bytes(), b".")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    options, extra = parser.parse_known_args()
    ROOT = options.root.resolve()
    unittest.main(argv=[sys.argv[0], *extra])
