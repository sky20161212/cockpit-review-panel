"""Exercise schedule handover against synthetic tasks and shared settings."""
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from cockpit_review_panel import schedule


class ScheduleProblem(Exception):
    pass


def item(value):
    return SimpleNamespace(Count=1, Item=lambda _index: value)


def definition(_service, spec, token, hours):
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
            StartBoundary="2026-01-01T00:00:00Z",
            EndBoundary="",
            Repetition=SimpleNamespace(Interval=f"PT{hours}H", Duration=""),
        )),
        Settings=SimpleNamespace(
            StartWhenAvailable=False,
            WakeToRun=False,
            MultipleInstances=schedule.TASK_INSTANCES_IGNORE_NEW,
        ),
    )


class ScheduleUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.files = {}
        self.tasks = {}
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
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        self.old["review_and_sync"].assert_called_once_with(origin="scheduled")
        self.old["review_and_sync"].reset_mock()

        status = schedule.configure(self.new, 3, False, sync=True)

        self.assertTrue(status["enabled"] and status["syncLabels"])
        self.assertNotEqual(self.files[self.old_settings]["token"], old_token)
        self.assertIs(self.tasks[self.old_spec.name], old_task)
        self.folder.DeleteTask.assert_not_called()
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        self.old["collect"].assert_not_called()
        self.old["review_and_sync"].assert_not_called()
        self.assertEqual(schedule.run_scheduled(self.new), 0)
        self.new["review_and_sync"].assert_called_once_with(origin="scheduled")

    def test_new_read_only_task_does_not_inherit_sync(self):
        schedule.configure(self.old, 3, False, sync=True)

        status = schedule.configure(self.new, 3, False)

        self.assertTrue(status["enabled"])
        self.assertFalse(status["syncLabels"])
        self.new["require_write"].assert_not_called()
        self.assertEqual(schedule.run_scheduled(self.old), 0)
        self.old["review_and_sync"].assert_not_called()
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


if __name__ == "__main__":
    unittest.main()
