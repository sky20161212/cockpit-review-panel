"""Verify the public entry points without contacting Cockpit or Task Scheduler."""
from pathlib import Path
from runpy import run_path
from contextlib import nullcontext
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


class SyncIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        home = Path(self.temp.name)
        environment = patch.dict(os.environ, {
            "COCKPIT_REVIEW_HOME": str(home), "COCKPIT_CLI": str(home / "cli.exe"),
            "COCKPIT_REVIEW_BACKEND": str(home / "adapter.exe"),
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.ctx = run_path(str(ROOT / "cockpit-review-panel.py"))["collect"].__globals__
        self.problem = self.ctx["Problem"]
        self.ctx["set_write_permission"](False)
        self.addCleanup(self.ctx["set_write_permission"], False)

    def test_readonly_schedule_changes_preserve_consent(self):
        configure = Mock(return_value=dict(available=True, error="", hours=6, syncLabels=True))
        args = dict(confirm="set-reviewed-schedule", hours=6, notify=False, syncLabels=None)
        with patch.dict(self.ctx, addon=lambda _: {"configure": configure}):
            self.assertTrue(self.ctx["configure_schedule_request"](args)["syncLabels"])
        self.assertEqual(configure.call_args.args[1:], (6, False, None))
        self.assertFalse(self.ctx["WRITES_ENABLED"])

    def test_schedule_cannot_enable_without_write_permission_or_consent(self):
        configure = Mock()
        with patch.dict(self.ctx, addon=lambda _: {"configure": configure}):
            for args in (
                dict(confirm="set-reviewed-schedule", hours=3, notify=True, syncLabels=True),
                dict(confirm="set-reviewed-schedule", hours=3, notify=True),
                dict(confirm="set-reviewed-schedule", hours=0, notify=False, syncLabels=None),
            ):
                with self.subTest(args=args), self.assertRaises(self.problem):
                    self.ctx["configure_schedule_request"](args)
        configure.assert_not_called()

    def test_quick_check_only_reassesses_after_verified_clear(self):
        for cleared in (0, 2):
            stats = dict(checked=4, cleared=cleared, stillRequired=4-cleared, unverified=0, pending=0)
            synchronize = Mock(return_value={"syncResult": {"changed": 2}})
            with patch.dict(self.ctx, require_write=Mock(), check_recovery=Mock(return_value=stats),
                            sync_ratings=synchronize):
                result = self.ctx["quick_recovery"]()
            self.assertEqual(result["cleared"], cleared)
            self.assertEqual(synchronize.call_count, bool(cleared))

    def test_failed_followup_retains_verified_clearing_counts(self):
        stats = dict(checked=4, cleared=2, stillRequired=2, unverified=0, pending=0)
        failure = self.problem("fixture", "write_pending", stage="labels", stats={"labelsPending": 3})
        with patch.dict(self.ctx, require_write=Mock(), check_recovery=Mock(return_value=stats),
                        sync_ratings=Mock(side_effect=failure)):
            with self.assertRaises(self.problem) as caught:
                self.ctx["quick_recovery"]()
        self.assertEqual(caught.exception.stage, "labels")
        self.assertEqual(caught.exception.stats["reauthCleared"], 2)
        self.assertEqual(caught.exception.stats["labelsPending"], 3)

    def test_failed_readback_does_not_erase_confirmed_rating_count(self):
        stats = dict(checked=4, cleared=2, stillRequired=2, unverified=0, pending=0)
        with patch.dict(self.ctx, collect=Mock(side_effect=[{"id": "fixture"}, RuntimeError("private-fixture")]),
                        addon=lambda _: {"sync_all": Mock(return_value=3)}):
            with self.assertRaises(self.problem) as caught:
                self.ctx["sync_ratings"](lambda _: None, "scheduled", stats)
        self.assertEqual(caught.exception.stage, "readback")
        self.assertEqual(caught.exception.stats, {
            "synced": 3, "reauthChecked": 4, "reauthCleared": 2,
            "reauthUnverified": 0, "reauthPending": 0,
        })
        self.assertNotIn("private-fixture", str(caught.exception))

    def test_locked_plan_is_reported_as_assessment_verification_failure(self):
        locked = {
            "version": 2,
            "id": "fixture",
            "criteria": {},
            "locked": "同档首发有未保留的诊断",
            "diag": {"fixedObserved": 7, "fixedTotal": 11},
            "rows": [],
        }
        problem = self.problem
        with patch.dict(self.ctx, criteria_now=Mock(return_value={}), choose=Mock(return_value=Path("fixture"))):
            with self.assertRaises(problem) as caught:
                run_path(str(ROOT / "cockpit_review_panel" / "label_ops.py"))["sync_all"](
                    {**self.ctx, "Problem": problem, "need": Mock()}, locked, "scheduled", lambda _: None
                )
        self.assertEqual(caught.exception.code, "verification_failed")
        self.assertEqual(caught.exception.stage, "assessment")
        self.assertEqual(caught.exception.stats, {"fixedObserved": 7, "fixedTotal": 11})

    def test_explicit_pending_confirmation_uses_fresh_guard(self):
        stats = dict(checked=1, cleared=0, stillRequired=0, unverified=0, pending=1)
        execute = Mock(return_value=(stats, []))
        collect = Mock()
        with patch.dict(self.ctx, require_write=Mock(), loadmod=lambda _: {"execute_panel": execute},
                        write=Mock(), collect=collect):
            result = self.ctx["resolve_pending_recovery"]("new-preview-guard")
        self.assertEqual(execute.call_args.kwargs, {"expected": "new-preview-guard", "retry_pending": True})
        self.assertEqual(result["pending"], 1)
        collect.assert_called_once()


if __name__ == "__main__":
    unittest.main()
