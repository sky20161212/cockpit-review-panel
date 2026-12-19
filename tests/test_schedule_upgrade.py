"""Exercise schedule handover against synthetic tasks and shared settings."""
from contextlib import contextmanager, ExitStack, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, Mock, patch

from cockpit_review_panel import schedule


class ScheduleProblem(Exception):
    pass


def item(value):
    return SimpleNamespace(Count=1, Item=lambda _index: value)


def definition(_service, spec, token, hours, sync=False, first_full=None):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    if first_full is not None:
        start = first_full - timedelta(hours=hours) + timedelta(minutes=5) if sync else first_full
    return SimpleNamespace(
        RegistrationInfo=SimpleNamespace(Description=schedule._marker(token)),
        Principal=SimpleNamespace(
            UserId=spec.sid,
            LogonType=schedule.TASK_LOGON_INTERACTIVE_TOKEN,
            RunLevel=schedule.TASK_RUNLEVEL_LUA,
        ),
        Actions=item(SimpleNamespace(
            Type=schedule.TASK_ACTION_EXEC,
            Path=spec.path,
            Arguments=spec.arguments,
            WorkingDirectory=spec.root,
        )),
        Triggers=item(SimpleNamespace(
            Type=schedule.TASK_TRIGGER_TIME,
            Enabled=True,
            StartBoundary=start.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            EndBoundary="",
            Repetition=SimpleNamespace(Interval="PT5M" if sync else f"PT{hours}H", Duration=""),
        )),
        Settings=SimpleNamespace(
            StartWhenAvailable=first_full is not None,
            WakeToRun=False,
            MultipleInstances=schedule.TASK_INSTANCES_IGNORE_NEW,
        ),
    )


class ScheduleUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.files = {}
        self.tasks = {}
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.folder = SimpleNamespace(
            DeleteTask=Mock(side_effect=self.delete_task),
            RegisterTaskDefinition=Mock(side_effect=self.register_task),
        )
        self.old = self.context("release-a")
        self.new = self.context("release-b")
        self.old_settings = self.old["HOME"] / schedule.SETTINGS
        patches = ExitStack()
        self.addCleanup(patches.close)
        for target, replacement in (
            ("_now", lambda: self.now),
            ("_get_task", lambda _folder, spec: self.tasks.get(spec.name)),
            ("_scheduler", lambda operation, *args: operation(None, self.folder, *args)),
            ("_definition", definition),
            ("_current_sid", lambda: "S-1-5-21-1"),
            ("_account_sid", lambda sid: sid),
        ):
            patches.enter_context(patch.object(schedule, target, replacement))
        patches.enter_context(patch.object(Path, "is_file", return_value=True))
        self.old_spec = schedule._task_spec(self.old)
        self.new_spec = schedule._task_spec(self.new)

    def context(self, version):
        return dict(
            ROOT=Path("synthetic-runtime") / version,
            HOME=Path("synthetic-data"),
            Problem=ScheduleProblem,
            read=self.read_file,
            write=Mock(side_effect=self.write_file),
            exclusive=nullcontext,
            require_write=Mock(),
            set_write_permission=Mock(),
            collect=Mock(return_value={"rows": []}),
            review_and_sync=Mock(return_value={"rows": [], "syncResult": {"changed": 0}}),
            quick_recovery=Mock(return_value=dict(checked=0, cleared=0, stillRequired=0, pending=0, unverified=0)),
        )

    def read_file(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path].copy()

    def write_file(self, path, data):
        self.files[path] = data.copy()

    def delete_task(self, name, _flags):
        del self.tasks[name]

    def register_task(self, name, task_definition, flags, *_args):
        self.assertEqual(flags, schedule.TASK_CREATE | schedule.TASK_IGNORE_REGISTRATION_TRIGGERS)
        if name in self.tasks:
            raise ValueError("Task already exists")
        self.tasks[name] = SimpleNamespace(Definition=task_definition, Enabled=True)

    def test_new_same_interval_task_revokes_old_write_authorization(self):
        schedule.configure(self.old, 3, False, sync=True)
        old_token = self.files[self.old_settings]["token"]
        old_task = self.tasks[self.old_spec.name]
        self.now += timedelta(hours=3)
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        self.old["review_and_sync"].assert_called_once_with(origin="scheduled", progress=ANY)
        self.old["review_and_sync"].reset_mock()

        status = schedule.configure(self.new, 3, False, sync=True)

        self.assertTrue(status["enabled"] and status["syncLabels"])
        self.assertNotEqual(self.files[self.old_settings]["token"], old_token)
        self.assertIs(self.tasks[self.old_spec.name], old_task)
        self.folder.DeleteTask.assert_not_called()
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        self.old["collect"].assert_not_called()
        self.old["review_and_sync"].assert_not_called()
        self.now += timedelta(hours=3)
        self.assertEqual(schedule.run_scheduled(self.new), 0)
        self.new["review_and_sync"].assert_called_once_with(origin="scheduled", progress=ANY)

    def test_new_read_only_task_does_not_inherit_sync(self):
        schedule.configure(self.old, 3, False, sync=True)

        status = schedule.configure(self.new, 3, False)

        self.assertTrue(status["enabled"])
        self.assertFalse(status["syncLabels"])
        self.new["require_write"].assert_not_called()
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        self.old["review_and_sync"].assert_not_called()
        self.now += timedelta(hours=3)
        self.assertEqual(schedule.run_scheduled(self.new), 0)
        self.new["collect"].assert_called_once_with()
        self.new["review_and_sync"].assert_not_called()
        self.new["set_write_permission"].assert_not_called()

    def test_failed_upgrade_keeps_older_task_and_consent(self):
        schedule.configure(self.old, 3, False, sync=True)
        old_settings = self.files[self.old_settings].copy()
        old_task = self.tasks[self.old_spec.name]
        self.new["write"].side_effect = OSError("synthetic save failure")

        with self.assertRaisesRegex(ScheduleProblem, schedule.WRITE_ERROR):
            schedule.configure(self.new, 3, False)

        self.assertEqual(self.files[self.old_settings], old_settings)
        self.assertEqual(self.tasks, {self.old_spec.name: old_task})
        self.folder.DeleteTask.assert_called_once_with(self.new_spec.name, 0)
        self.assertTrue(schedule.get_status(self.old)["syncLabels"])
        self.assertFalse(schedule.get_status(self.new)["enabled"])

    def test_failed_interval_change_restores_prior_task(self):
        schedule.configure(self.old, 3, False)
        old_settings = self.files[self.old_settings].copy()
        old_definition = self.tasks[self.old_spec.name].Definition
        self.old["write"].side_effect = OSError("synthetic save failure")

        with self.assertRaisesRegex(ScheduleProblem, schedule.WRITE_ERROR):
            schedule.configure(self.old, 1, False)

        self.assertEqual(self.files[self.old_settings], old_settings)
        self.assertIs(self.tasks[self.old_spec.name].Definition, old_definition)
        status = schedule.get_status(self.old)
        self.assertTrue(status["enabled"])
        self.assertEqual(status["hours"], 3)

    def test_failed_upgrade_leaves_unrecognized_task_intact(self):
        schedule.configure(self.old, 3, False, sync=True)
        unknown = SimpleNamespace(Definition=definition(None, self.new_spec, "unknown", 3), Enabled=True)
        self.tasks[self.new_spec.name] = unknown

        with self.assertRaisesRegex(ScheduleProblem, schedule.CONFLICT):
            schedule.configure(self.new, 3, False)

        self.assertIs(self.tasks[self.new_spec.name], unknown)
        self.folder.DeleteTask.assert_not_called()
        self.new["write"].assert_not_called()
        self.assertTrue(schedule.get_status(self.old)["enabled"])

    def test_preserve_consent_for_verified_task_without_write_access(self):
        schedule.configure(self.old, 3, False, True)
        self.old["require_write"].reset_mock()
        status = schedule.configure(self.old, 1, True, None)
        self.assertTrue(status["syncLabels"])
        self.assertTrue(status["notify"])
        self.assertEqual(status["hours"], 1)
        self.old["require_write"].assert_not_called()
        first = status["nextRunAt"]
        self.now += timedelta(minutes=7)
        self.assertEqual(schedule.configure(self.old, 1, False, None)["nextRunAt"], first)
        self.assertFalse(schedule.configure(self.old, 1, False, False)["syncLabels"])
        self.assertFalse(schedule.configure(self.old, 3, True, None)["syncLabels"])

    def test_preserve_refuses_unconfirmed_transfer_or_modified_trigger(self):
        schedule.configure(self.old, 3, False, True)
        original = self.files[self.old_settings].copy()
        with self.assertRaisesRegex(ScheduleProblem, "同步授权"):
            schedule.configure(self.new, 3, False, None)
        self.new["require_write"].side_effect = ScheduleProblem("只读")
        with self.assertRaisesRegex(ScheduleProblem, "只读"):
            schedule.configure(self.new, 3, False, True)
        self.assertEqual(self.files[self.old_settings], original)
        self.assertEqual(list(self.tasks), [self.old_spec.name])
        self.tasks[self.old_spec.name].Definition.Triggers.Item(1).Repetition.Interval = "PT1M"
        with self.assertRaisesRegex(ScheduleProblem, "同步授权"):
            schedule.configure(self.old, 6, True, None)
        self.assertEqual(self.files[self.old_settings], original)

    def test_legacy_task_runs_before_resave_and_preserves_consent(self):
        token = "0" * 32
        self.files[self.old_settings] = dict(hours=3, notify=False, syncLabels=True, token=token)
        self.tasks[self.old_spec.name] = SimpleNamespace(Definition=definition(None, self.old_spec, token, 3),
                                                          Enabled=True)
        self.assertTrue(schedule.get_status(self.old)["enabled"])
        self.assertEqual(schedule.get_status(self.old)["recoveryMinutes"], 0)
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        self.old["review_and_sync"].assert_called_once()
        state = schedule.configure(self.old, 3, True, None)
        self.assertTrue(state["syncLabels"] and state["managedCadence"])
        self.assertEqual(state["recoveryMinutes"], 5)
        self.assertIsNotNone(state["nextRecoveryAt"])
        self.assertNotEqual(self.files[self.old_settings]["token"], token)

    def test_recovery_interval_only_reported_for_enabled_modern_sync(self):
        self.assertEqual(schedule.get_status(self.old)["recoveryMinutes"], 0)
        self.assertEqual(schedule.configure(self.old, 3, False)["recoveryMinutes"], 0)
        self.assertEqual(schedule.configure(self.old, 3, False, True)["recoveryMinutes"], 5)
        self.tasks[self.old_spec.name].Enabled = False
        self.assertEqual(schedule.get_status(self.old)["recoveryMinutes"], 0)
        self.assertEqual(schedule.configure(self.old, 0, False, False)["recoveryMinutes"], 0)

    def test_modern_boundary_must_match_configured_instant(self):
        for sync in (True, False):
            with self.subTest(sync=sync):
                schedule.configure(self.old, 3, False, sync)
                trigger = self.tasks[self.old_spec.name].Definition.Triggers.Item(1)
                first = datetime.fromisoformat(trigger.StartBoundary.replace("Z", "+00:00"))
                trigger.StartBoundary = first.astimezone(timezone(timedelta(hours=8))).isoformat()
                self.assertTrue(schedule.get_status(self.old)["enabled"])
                original = self.files[self.old_settings].copy()
                for delay in (timedelta(days=1), timedelta(minutes=2)):
                    with self.subTest(delay=delay):
                        trigger.StartBoundary = (first + delay).isoformat()
                        state = schedule.get_status(self.old)
                        self.assertFalse(state["enabled"])
                        self.assertEqual(state["error"], schedule.MISMATCH)
                        self.assertIsNone(state["nextRunAt"])
                        self.assertEqual(schedule.run_scheduled(self.old), 0)
                        with self.assertRaises(ScheduleProblem):
                            schedule.configure(self.old, 3, True, None)
                        self.assertEqual(self.files[self.old_settings], original)
                self.old["set_write_permission"].assert_not_called()
                self.old["collect"].assert_not_called()

    def test_bad_native_boundary_on_registration_restores_previous_task(self):
        schedule.configure(self.old, 3, False, True)
        previous = self.tasks[self.old_spec.name].Definition
        original = self.files[self.old_settings].copy()

        def wrong_boundary(*args):
            result = definition(*args)
            result.Triggers.Item(1).StartBoundary = "2100-01-01T00:05:00Z"
            return result

        with patch.object(schedule, "_definition", wrong_boundary), self.assertRaisesRegex(ScheduleProblem, schedule.CHANGE_ERROR):
            schedule.configure(self.old, 1, True, None)
        self.assertIs(self.tasks[self.old_spec.name].Definition, previous)
        self.assertEqual(self.files[self.old_settings], original)
        self.assertTrue(schedule.get_status(self.old)["enabled"])

    def test_failed_full_sync_waits_for_next_full_slot_without_repeated_notification(self):
        schedule.configure(self.old, 3, True, True)
        self.now += timedelta(hours=3)
        self.old["review_and_sync"].side_effect = ScheduleProblem("synthetic failure")
        with patch.object(schedule, "_notify") as notify:
            self.assertEqual(schedule.run_scheduled(self.old), 1)
            failed = schedule.get_status(self.old)
            self.assertEqual(schedule._instant(failed["nextRunAt"]), self.now + timedelta(hours=3))
            for _ in range(35):
                self.now += timedelta(minutes=5)
                self.assertEqual(schedule.run_scheduled(self.old), 0)
            self.old["review_and_sync"].assert_called_once()
            self.assertEqual(self.old["quick_recovery"].call_count, 35)
            notify.assert_called_once()
            self.assertEqual(schedule.get_status(self.old)["last"], failed["last"])
            self.now += timedelta(minutes=5)
            self.assertEqual(schedule.run_scheduled(self.old), 1)
            self.assertEqual(self.old["review_and_sync"].call_count, 2)
            self.assertEqual(notify.call_count, 2)

    def test_fast_checks_do_not_delay_full_and_missed_periods_coalesce(self):
        state = schedule.configure(self.old, 1, True, True)
        first = state["nextRunAt"]
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        self.old["quick_recovery"].assert_not_called()
        self.now += timedelta(minutes=5)
        self.old["quick_recovery"].return_value = dict(checked=3, cleared=1, stillRequired=2,
                                                       unverified=0, pending=0)
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        self.old["quick_recovery"].assert_called_once()
        state = schedule.get_status(self.old)
        self.assertEqual(state["quick"]["reauthCleared"], 1)
        self.assertEqual(state["nextRunAt"], first)
        self.assertIsNone(state["last"])
        self.assertIsNone(state["lastSuccessAt"])
        self.now += timedelta(hours=7, minutes=2)
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        self.old["review_and_sync"].assert_called_once()
        self.old["quick_recovery"].assert_called_once()
        state = schedule.get_status(self.old)
        self.assertEqual(state["lastSuccessAt"], schedule._stamp(self.now))
        self.assertEqual(schedule._instant(state["nextRunAt"]), self.now + timedelta(minutes=53))
        self.assertNotIn("scheduleToken", str(state))
        self.now += timedelta(minutes=3)
        with patch.object(schedule, "_notify") as notify:
            self.old["quick_recovery"].side_effect = RuntimeError("private@example.invalid")
            self.assertEqual(schedule.run_scheduled(self.old), 1)
            self.now += timedelta(minutes=5)
            self.assertEqual(schedule.run_scheduled(self.old), 1)
            notify.assert_not_called()
        latest = schedule.get_status(self.old)
        self.assertEqual(latest["last"], state["last"])
        self.assertEqual(latest["nextRunAt"], state["nextRunAt"])
        self.assertEqual(latest["quick"]["stage"], "recovery")
        self.assertNotIn("private@", str(self.files))

    def test_read_only_catchup_once_and_preserve_last_success_on_failure(self):
        schedule.configure(self.old, 1, False)
        self.now += timedelta(days=2, minutes=3)
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        self.old["collect"].assert_called_once()
        state = schedule.get_status(self.old)
        self.now += timedelta(hours=1)
        self.old["collect"].side_effect = RuntimeError("sensitive path")
        self.assertEqual(schedule.run_scheduled(self.old), 1)
        failed = schedule.get_status(self.old)
        self.assertEqual(failed["lastSuccessAt"], state["lastSuccessAt"])
        self.assertEqual(failed["last"]["stage"], "assessment")
        self.assertEqual(failed["last"]["code"], "operation_failed")
        self.assertNotIn("accounts", failed["last"])
        self.old["set_write_permission"].assert_not_called()

    def test_partial_progress_on_failed_sync_only_reports_known_counts(self):
        schedule.configure(self.old, 1, False, True)
        self.now += timedelta(hours=1)

        def partial(*, progress, origin):
            self.assertEqual(origin, "scheduled")
            progress(dict(stage="authorization", stats=dict(reauthCleared=2)))
            err = ScheduleProblem("private@example.invalid")
            err.stage, err.code = "labels", "write_pending"
            err.stats = dict(labelsPending=3, synced=-1, private="fixture")
            raise err

        self.old["review_and_sync"].side_effect = partial
        self.assertEqual(schedule.run_scheduled(self.old), 1)
        receipt = schedule.get_status(self.old)["last"]
        self.assertEqual((receipt["stage"], receipt["code"]), ("labels", "write_pending"))
        self.assertEqual((receipt["reauthCleared"], receipt["labelsPending"]), (2, 3))
        self.assertNotIn("synced", receipt)
        self.assertNotIn("accounts", receipt)
        self.assertNotIn("private", str(self.files))
        self.old["set_write_permission"].assert_called_with(False)

    def test_busy_does_not_run_or_overwrite_receipt(self):
        schedule.configure(self.old, 1, False, True)
        self.now += timedelta(hours=1)
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        before = self.files.copy()
        self.now += timedelta(hours=1)
        busy = ScheduleProblem("another active operation")
        busy.code = "busy"
        self.old["exclusive"] = Mock(side_effect=busy)
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        self.old["review_and_sync"].assert_called_once()
        self.assertEqual(self.files, before)

    def test_task_replaced_before_lock_cannot_run_or_preserve_sync(self):
        schedule.configure(self.old, 1, False, True)
        self.now += timedelta(hours=1)
        original = self.files[self.old_settings].copy()

        @contextmanager
        def with_replacement():
            self.tasks[self.old_spec.name].Definition.Actions.Item(1).Arguments = "foreign-task"
            yield

        self.old["exclusive"] = with_replacement
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        self.old["review_and_sync"].assert_not_called()
        self.old["set_write_permission"].assert_not_called()
        with self.assertRaisesRegex(ScheduleProblem, schedule.CONFLICT):
            schedule.configure(self.old, 3, True, None)
        self.assertEqual(self.files[self.old_settings], original)


class NativeDefinitionTests(unittest.TestCase):
    def test_native_settings_coalesce_missed_ticks_without_wake_or_overlap(self):
        for sync, interval, start in ((True, "PT5M", "2026-01-01T01:05:00Z"),
                                      (False, "PT3H", "2026-01-01T04:00:00Z")):
            with self.subTest(sync=sync):
                task = SimpleNamespace(RegistrationInfo=SimpleNamespace(), Principal=SimpleNamespace(),
                                       Settings=SimpleNamespace(), Triggers=Mock(), Actions=Mock())
                spec = SimpleNamespace(sid="S-1-5-21-1", path="pythonw", arguments="scheduled", root="app")
                first_full = datetime(2026, 1, 1, 4, tzinfo=timezone.utc)
                service = Mock()
                service.NewTask.return_value = task
                schedule._definition(service, spec, "0"*32, 3, sync, first_full)
                self.assertTrue(task.Settings.StartWhenAvailable)
                self.assertFalse(task.Settings.WakeToRun)
                self.assertEqual(task.Settings.MultipleInstances, schedule.TASK_INSTANCES_IGNORE_NEW)
                self.assertEqual(task.Principal.UserId, spec.sid)
                self.assertEqual(task.Principal.LogonType, schedule.TASK_LOGON_INTERACTIVE_TOKEN)
                trigger = task.Triggers.Create.return_value
                self.assertEqual(trigger.Repetition.Interval, interval)
                self.assertEqual(trigger.StartBoundary, start)


if __name__ == "__main__":
    unittest.main()
