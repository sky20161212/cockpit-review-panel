"""Offline regression suite. Use --root to test a separate checkout on Windows."""
import argparse
from contextlib import nullcontext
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


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        guard = patch.dict(os.environ, {"COCKPIT_REVIEW_HOME": str(self.home)})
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

    def test_loopback_permissions(self):
        # Start a blank profile with an intentionally set inherited variable.
        env = dict(os.environ, COCKPIT_REVIEW_ALLOW_WRITE="1")
        proc = subprocess.Popen([sys.executable, "-X", "utf8", "-B", ROOT / "cockpit-review-panel.py",
                                 "serve", "--no-open"], env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8")
        try:
            url = urlsplit(proc.stdout.readline().strip())
            self.assertEqual(url.hostname, "127.0.0.1")
            headers = {"Content-Type": "application/json", "Origin": "http://" + url.netloc,
                       "X-Panel": url.fragment}
            def post(payload, override=None):
                conn = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
                try:
                    conn.request("POST", "/api", json.dumps(payload), {**headers, **(override or {})})
                    res = conn.getresponse()
                    return res.status, json.loads(res.read())
                finally:
                    conn.close()
            for override in ({"X-Panel": "wrong"}, {"Origin": "https://example.invalid"}, {"Host": "example.invalid"}):
                self.assertEqual(post({"act": "load"}, override)[0], 403)
            self.assertFalse(post({"act": "load"})[1]["writesEnabled"])
            for act in ("apply", "rollback", "reviewSync", "schedule"):
                status, reply = post({"act": act, "syncLabels": True, "confirm": "sync-all-reviewed-labels"})
                self.assertEqual(status, 400)
                self.assertIn("只读", reply["error"])
        finally:
            proc.terminate()
            proc.communicate(timeout=10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    options, extra = parser.parse_known_args()
    ROOT = options.root.resolve()
    unittest.main(argv=[sys.argv[0], *extra])
