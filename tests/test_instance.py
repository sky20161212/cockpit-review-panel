import os
import multiprocessing
import time
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cockpit_review_panel import instance


def codec(data):
    # A reversible fixture codec keeps the tests independent from Windows
    # while production uses cockpit_review_panel.privacy's DPAPI codec.
    return b"fixture:" + bytes(item ^ 0xA5 for item in data)


def uncodec(data):
    assert data.startswith(b"fixture:")
    return bytes(item ^ 0xA5 for item in data[len(b"fixture:"):])


def acquire_process(root, result_queue):
    ctx = {"HOME": Path(root), "APP_VERSION": "9.1.0", "install_id": Path(root) / "install",
           "user": "fixture-user", "seal": codec, "unseal": uncodec, "SEAL_PREFIX": b"fixture:",
           "endpoint_live": lambda _endpoint: True}
    lease = instance.acquire(ctx, endpoint="http://127.0.0.1:43112", secret="Q" * 32)
    result_queue.put(bool(lease["reused"]))
    time.sleep(1)


class InstanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.opened = []
        self.ctx = {
            "HOME": Path(self.tmp.name), "APP_VERSION": "9.1.0", "install_id": Path(self.tmp.name) / "install",
            "user": "fixture-user", "seal": codec, "unseal": uncodec, "SEAL_PREFIX": b"fixture:",
            "endpoint_live": lambda _endpoint: True, "open_browser": self.opened.append,
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_same_mode_reuses_and_read_write_are_isolated(self):
        first = instance.acquire(self.ctx, endpoint="http://127.0.0.1:43101", secret="A" * 32)
        second = instance.acquire(self.ctx, endpoint="http://127.0.0.1:43102", secret="B" * 32)
        self.assertFalse(first["reused"])
        self.assertTrue(second["reused"])
        self.assertEqual(second.secret, first.secret)
        write = instance.acquire(self.ctx, "write", endpoint="http://127.0.0.1:43103", secret="C" * 32)
        self.assertFalse(write["reused"])
        self.assertNotEqual(write.secret, first.secret)

    def test_different_scope_has_its_own_slot_and_does_not_delete_live_state(self):
        first = instance.acquire(self.ctx, endpoint="http://127.0.0.1:43108", secret="G" * 32)
        other = dict(self.ctx, APP_VERSION="9.2.0", install_id=Path(self.tmp.name) / "other-install")
        second = instance.acquire(other, endpoint="http://127.0.0.1:43109", secret="H" * 32)
        self.assertFalse(first["reused"])
        self.assertFalse(second["reused"])
        self.assertIsNotNone(instance.reuse(self.ctx))

    def test_two_processes_have_one_owner(self):
        queue = multiprocessing.Queue()
        processes = [multiprocessing.Process(target=acquire_process, args=(self.tmp.name, queue)) for _ in range(2)]
        for process in processes:
            process.start()
        values = [queue.get(timeout=5) for _ in processes]
        for process in processes:
            process.join(timeout=5)
        self.assertEqual(sorted(values), [False, True])

    def test_reuse_opens_existing_url_without_claiming_other_pid(self):
        first = instance.acquire(self.ctx, endpoint="http://127.0.0.1:43104", secret="D" * 32)
        first_pid = first["pid"]
        found = instance.reuse(self.ctx, open_browser=True)
        self.assertEqual(found["pid"], first_pid)
        self.assertEqual(self.opened, [first.url])

    def test_state_is_sealed_and_cleanup_is_owner_bound(self):
        first = instance.acquire(self.ctx, endpoint="http://127.0.0.1:43105", secret="E" * 32)
        raw = next(Path(self.tmp.name).glob("instance-read-*/*.bin")).read_bytes()
        self.assertNotIn(first.secret.encode(), raw)
        self.assertTrue(instance.cleanup(self.ctx, first))
        self.assertIsNone(instance.reuse(self.ctx))

    def test_run_path_style_privacy_mapping_is_supported(self):
        ctx = dict(self.ctx)
        ctx.pop("seal")
        ctx.pop("unseal")
        ctx["PRIV"] = {"seal": codec, "unseal": uncodec, "PREFIX": b"fixture:"}
        lease = instance.acquire(ctx, endpoint="http://127.0.0.1:43113", secret="L" * 32)
        self.assertIsNotNone(instance.reuse(ctx))
        instance.cleanup(ctx, lease)

    def test_dpapi_fixture_does_not_persist_token(self):
        try:
            from cockpit_review_panel import privacy
            privacy.seal(b"probe")
        except Exception as exc:
            self.skipTest(f"DPAPI unavailable: {exc}")
        ctx = dict(self.ctx)
        ctx.pop("seal")
        ctx.pop("unseal")
        ctx.pop("SEAL_PREFIX")
        ctx["PRIV"] = {"seal": privacy.seal, "unseal": privacy.unseal, "PREFIX": privacy.PREFIX}
        lease = instance.acquire(ctx, endpoint="http://127.0.0.1:43114", secret="M" * 32)
        raw = next(Path(self.tmp.name).glob("instance-read-*/*.bin")).read_bytes()
        self.assertTrue(raw.startswith(privacy.PREFIX))
        self.assertNotIn(lease.secret.encode(), raw)
        instance.cleanup(ctx, lease)

    def test_expired_dead_and_unreachable_state_is_not_reused(self):
        lease = instance.acquire(self.ctx, endpoint="http://127.0.0.1:43110", secret="I" * 32)
        path = lease._state_path
        state = instance._read(self.ctx, path)
        state["expires"] = 0
        instance._write(self.ctx, path, state)
        self.assertIsNone(instance.reuse(self.ctx))
        lease = instance.acquire(self.ctx, endpoint="http://127.0.0.1:43110", secret="J" * 32)
        state = instance._read(self.ctx, lease._state_path)
        state["pid"] = 2147483647
        instance._write(self.ctx, lease._state_path, state)
        self.assertIsNone(instance.reuse(self.ctx))
        lease = instance.acquire(self.ctx, endpoint="http://127.0.0.1:43110", secret="K" * 32)
        state = instance._read(self.ctx, lease._state_path)
        state["endpoint"] = "http://127.0.0.1:43111"
        instance._write(self.ctx, lease._state_path, state)
        self.ctx["endpoint_live"] = lambda _endpoint: False
        self.assertIsNone(instance.reuse(self.ctx))

    def test_publish_requires_loopback_and_supports_browser(self):
        first = instance.acquire(self.ctx)
        with self.assertRaises(ValueError):
            instance.publish(self.ctx, first, "http://evil.invalid:43106")
        url = instance.publish(self.ctx, first, "http://127.0.0.1:43106", open_browser=True)
        self.assertEqual(url, first.url)
        self.assertEqual(self.opened, [url])

    def test_launch_write_uses_absolute_argv_without_shell(self):
        exe = Path(self.tmp.name) / "CockpitReviewLauncher.exe"
        exe.write_bytes(b"fixture")
        ctx = dict(self.ctx, launcher=str(exe), launcher_verified=True, cwd=self.tmp.name)
        process = type("P", (), {"pid": 8123})()
        with patch.object(instance.subprocess, "Popen", return_value=process) as popen:
            result = instance.launch_write(ctx)
        self.assertEqual(result["status"], "launched")
        self.assertEqual(popen.call_args.args[0], [str(exe.resolve()), "--allow-write"])
        self.assertFalse(popen.call_args.kwargs["shell"])

    def test_launcher_environment_is_used_as_verified_official_path(self):
        exe = Path(self.tmp.name) / "CockpitReviewLauncher.exe"
        exe.write_bytes(b"fixture")
        with patch.dict(os.environ, {"COCKPIT_REVIEW_LAUNCHER": str(exe)}, clear=False):
            self.assertEqual(instance._launch_command(self.ctx), [str(exe.resolve()), "--allow-write"])

    def test_lock_failure_is_fail_closed(self):
        path = Path(self.tmp.name) / "lock-test"
        if os.name == "nt":
            import msvcrt
            lock_module = msvcrt
            lock_name = "locking"
        else:
            import fcntl
            lock_module = fcntl
            lock_name = "flock"
        with patch.object(lock_module, lock_name, side_effect=OSError("busy")):
            with self.assertRaises(RuntimeError):
                with instance._file_lock(path):
                    pass

    def test_unverified_launcher_and_non_loopback_are_rejected(self):
        exe = Path(self.tmp.name) / "other.exe"
        exe.write_bytes(b"fixture")
        with self.assertRaises(ValueError):
            instance._launch_command(dict(self.ctx, launcher=str(exe)))
        with self.assertRaises(ValueError):
            instance._endpoint("http://127.0.0.1:43101/path-injection")

    def test_guard_removes_owned_slot(self):
        with instance.guard(self.ctx, endpoint="http://127.0.0.1:43107", secret="F" * 32):
            self.assertIsNotNone(instance.reuse(self.ctx))
        self.assertIsNone(instance.reuse(self.ctx))


if __name__ == "__main__":
    unittest.main()
