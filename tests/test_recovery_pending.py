"""Exercise interrupted tag writes with a synthetic roster and isolated evidence."""
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
import json
import runpy
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
MOD = runpy.run_path(str(ROOT / "clear-cockpit-reauth-tags.py"))
TAG, OTHER = MOD["TAGS"]
A, B, C = ("codex_" + c * 32 for c in "abc")
PRIV = {"PREFIX": b"fixture:", "seal": lambda data: b"fixture:" + data, "unseal": lambda raw: raw[8:]}


class PendingRecovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.roster = {i: {"tags": ["custom", TAG, OTHER], "plan": "Plus"} for i in (A, B)}
        self.pool = dict(configSha256="f" * 64, enabled=True, routingStrategy="auto",
                         gatewayMode="native", accountIds=[], pausedAccountIds=[])
        self.meta = {i: dict(requires_reauth=False, reauth_recovered=True,
                             reauth_clear_candidate=True, token_generation=3) for i in (A, B)}
        self.plans = []
        self.limit = None
        self.calls = []
        self.bad_after = False
        self.change_pool = False
        self.block_verify = False
        namespace = MOD["execute_panel"].__globals__
        adapters = patch.dict(namespace, accounts=lambda _: deepcopy(self.roster),
                              native=self.native, operation_lock=lambda _: nullcontext(),
                              refresh_unproven=lambda *unused: ({}, []))
        adapters.start()
        self.addCleanup(adapters.stop)

    def native(self, action, *args):
        self.calls.append(action)
        if action == "read-pool":
            return deepcopy(self.pool)
        if action == "read-meta":
            return {"rows": [dict(self.meta[i], id=i, tags=list(self.roster[i]["tags"]))
                             for i in json.loads(args[0].read_bytes())]}
        plan = json.loads(args[0].read_bytes())
        self.assertEqual(args[1], MOD["hashlib"].sha256(args[0].read_bytes()).hexdigest())
        if action == "verify-reauth":
            if self.block_verify:
                raise MOD["CheckError"]("预检未通过。")
            return True
        self.assertEqual(action, "clear-reauth")
        self.assertEqual(self.calls[-2], "verify-reauth")
        self.plans.append(plan)
        intended = self.store().data["pending"]
        for index, row in enumerate(plan["rows"]):
            i = row["accountId"]
            self.assertIn(i, intended)
            if index == self.limit:
                raise MOD["CheckError"]("模拟中断。")
            self.roster[i]["tags"] = list(row["after"])
            if self.bad_after:
                self.meta[i]["reauth_clear_candidate"] = False
        if self.change_pool:
            self.pool["configSha256"] = "0" * 64
        return True

    def store(self):
        return MOD["PanelEvidence"](self.root, PRIV)

    def seed(self, *ids):
        # Legacy journals contained only opaque member IDs and failure generations.
        self.store().intent({"rows": [{"accountId": i} for i in ids]})

    def run_panel(self, **kwargs):
        return MOD["execute_panel"]("mock-cli", PRIV, self.root, **kwargs)

    def preview(self):
        return MOD["preview_pending"]("mock-cli", PRIV, self.root)

    def retry(self):
        return self.run_panel(retry_pending=True, expected=self.preview()[1])

    def test_interrupt_automatic_skip_then_confirm_fresh_scope(self):
        self.limit = 0
        with self.assertRaises(MOD["CheckError"]) as failure:
            self.run_panel()
        self.assertEqual(failure.exception.stats["pending"], 2)
        auto, ids = self.run_panel()
        self.assertEqual((auto["pending"], ids, len(self.plans)), (2, [], 1))
        self.limit = None
        self.roster[A]["tags"].append("new")
        self.meta[B].update(requires_reauth=True, reauth_recovered=False, reauth_clear_candidate=False)
        summary, guard = self.preview()
        self.assertEqual(summary, dict(pending=2, tagged=2, absent=0, missing=0))
        stats, ids = self.run_panel(retry_pending=True, expected=guard)
        self.assertEqual((stats["checked"], stats["cleared"], stats["pendingRequired"], ids), (2, 1, 1, [A]))
        self.assertEqual(self.store().data["pending"], [B])
        self.assertEqual(self.roster[A]["tags"], ["custom", OTHER, "new"])
        self.assertEqual(len(self.plans[-1]["rows"]), 1)
        self.assertEqual(self.plans[-1]["rows"][0]["before"], ["custom", TAG, OTHER, "new"])
        self.assertEqual(self.retry()[0]["pending"], 1)
        self.assertEqual(len(self.plans), 2)

    def test_preview_changes_reject_before_native_and_absent_guard_required(self):
        self.seed(A)
        with self.assertRaises(MOD["CheckError"]):
            self.run_panel(retry_pending=True)
        for change in ("members", "tags", "intent"):
            _, guard = self.preview()
            if change == "members":
                self.roster[C] = {"tags": [], "plan": "Plus"}
            elif change == "tags":
                self.roster[B]["tags"].append("other")
            else:
                self.seed(A)
            with self.assertRaises(MOD["CheckError"]):
                self.run_panel(retry_pending=True, expected=guard)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.store().data["pending"], [A])

    def test_legacy_reconciliation_is_read_only_preserves_missing_and_other_work(self):
        self.seed(A, C)
        self.roster[A]["tags"].remove(TAG)
        self.assertEqual(self.preview()[0], dict(pending=2, tagged=0, absent=1, missing=1))
        stats, ids = self.retry()
        self.assertEqual((stats["reconciled"], stats["pending"], stats["missing"], ids), (1, 1, 1, []))
        self.assertEqual(self.store().data["pending"], [C])
        self.assertEqual(self.calls, ["read-pool", "read-meta", "read-pool"])
        self.assertIn(TAG, self.roster[B]["tags"])

    def test_native_evidence_and_preflight_required(self):
        self.seed(A)
        self.meta[A]["reauth_recovered"] = False
        stats, ids = self.retry()
        self.assertEqual((stats["pending"], stats["pendingUnverified"], ids), (1, 1, []))
        self.meta[A]["reauth_recovered"] = True
        self.block_verify = True
        with self.assertRaises(MOD["CheckError"]):
            self.retry()
        self.assertEqual(self.store().data["pending"], [A])
        self.assertEqual(self.plans, [])

    def test_preflight_refusal_reports_examined_metadata(self):
        self.block_verify = True
        with self.assertRaises(MOD["CheckError"]) as error:
            self.run_panel()
        self.assertEqual(error.exception.stats["checked"], 2)
        self.assertEqual(error.exception.stats["cleared"], 0)
        self.assertNotIn("unverified", error.exception.stats)
        self.assertEqual(self.plans, [])

    def test_unreadable_metadata_does_not_report_zero_examined(self):
        def unreadable(action, *args):
            if action == "read-meta":
                raise MOD["CheckError"]("模拟元数据不可用。")
            return self.native(action, *args)

        with patch.dict(MOD["execute_panel"].__globals__, native=unreadable):
            with self.assertRaises(MOD["CheckError"]) as error:
                self.run_panel()
        self.assertIsNone(error.exception.stats)
        self.assertEqual(self.plans, [])

    def test_absent_tag_rechecks_authorization_when_other_member_is_written(self):
        self.limit = 0
        with self.assertRaises(MOD["CheckError"]):
            self.run_panel()
        self.roster[A]["tags"].remove(TAG)
        self.limit = None

        def relapsed(action, *args):
            result = self.native(action, *args)
            if action == "clear-reauth":
                self.meta[A].update(requires_reauth=True, reauth_clear_candidate=False)
            return result

        with patch.dict(MOD["execute_panel"].__globals__, native=relapsed):
            stats, ids = self.retry()
        self.assertEqual(ids, [B])
        self.assertEqual((stats["pending"], stats["reconciled"]), (1, 0))
        self.assertEqual(self.store().data["pending"], [A])

    def test_latest_failure_generation_must_advance_before_retry(self):
        self.seed(A)
        self.meta[A].update(requires_reauth=True, reauth_recovered=False, reauth_clear_candidate=False)
        self.assertEqual(self.retry()[0]["pendingRequired"], 1)
        self.meta[A].update(requires_reauth=False, reauth_recovered=True, reauth_clear_candidate=True)
        self.assertEqual(self.retry()[0]["pendingUnverified"], 1)
        self.meta[A]["token_generation"] += 1
        self.assertEqual(self.retry()[1], [A])
        self.assertEqual(self.plans[0]["rows"][0]["failedGeneration"], 3)
        self.assertIn(TAG, self.roster[B]["tags"])

    def test_change_between_confirmation_and_preflight_stops_write(self):
        self.seed(A)
        _, guard = self.preview()
        reads = 0

        def changing_roster(_):
            nonlocal reads
            reads += 1
            if reads == 2:
                self.roster[B]["plan"] = "Team"
            return deepcopy(self.roster)

        with patch.dict(MOD["execute_panel"].__globals__, accounts=changing_roster):
            with self.assertRaises(MOD["CheckError"]):
                self.run_panel(retry_pending=True, expected=guard)
        self.assertEqual(self.store().data["pending"], [A])
        self.assertEqual(self.plans, [])

    def test_partial_native_error_certifies_only_verified_rows(self):
        self.limit = 1
        with self.assertRaises(MOD["CheckError"]) as error:
            self.run_panel()
        self.assertEqual(error.exception.cleared, [A])
        stats = error.exception.stats
        self.assertEqual((stats["checked"], stats["cleared"], stats["pending"]), (2, 1, 1))
        self.assertEqual(self.store().data["pending"], [B])
        self.limit = None
        self.assertEqual(self.retry()[1], [B])
        self.assertEqual(self.retry()[0]["checked"], 0)
        self.assertEqual(len(self.plans), 2)

    def test_partial_with_unverified_readback_keeps_full_intent(self):
        self.bad_after = True
        self.limit = 1
        with self.assertRaises(MOD["CheckError"]) as error:
            self.run_panel()
        self.assertEqual((error.exception.stats["pending"], error.exception.cleared), (2, []))
        self.assertEqual(self.run_panel()[0]["reconciled"], 0)
        self.meta[A]["reauth_clear_candidate"] = True
        stats, ids = self.run_panel()
        self.assertEqual((stats["reconciled"], stats["pending"], ids), (1, 1, []))
        self.assertEqual(len(self.plans), 1)

    def test_service_or_other_tags_changed_blocks_readback(self):
        self.change_pool = True
        with self.assertRaises(MOD["CheckError"]) as error:
            self.run_panel()
        self.assertEqual((error.exception.stats["pending"], error.exception.cleared), (2, []))
        self.assertEqual(self.retry()[0]["reconciled"], 0)
        self.pool["configSha256"] = "f" * 64
        self.roster[B]["tags"].append("changed")
        stats, ids = self.retry()
        self.assertEqual((stats["reconciled"], stats["pending"], ids), (1, 1, []))
        self.assertEqual(len(self.plans), 1)


if __name__ == "__main__":
    unittest.main()
