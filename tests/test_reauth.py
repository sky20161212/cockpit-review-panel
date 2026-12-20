import base64
import http.client
import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from cockpit_review_panel import reauth


FIRST_EMAIL = "first@example.test"
SECOND_EMAIL = "second@example.test"
THIRD_EMAIL = "third@example.test"
PASSWORD = "fixture password only"
TOTP_SEED = "JBSWY3DPEHPK3PXP"
ACCESS_TOKEN = "fixture-access-token"
REFRESH_TOKEN = "fixture-refresh-token"
ACCOUNT_ID = "fixture-account-id"
AUTH_CLAIM = "https://api.openai.com/auth"
ALIASES = {FIRST_EMAIL: "FIRST", SECOND_EMAIL: "SECOND", THIRD_EMAIL: "THIRD"}


def claims_fixture(**claims):
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"fixture.{payload}.fixture"


def token_fixture(email=FIRST_EMAIL):
    return {
        "id_token": claims_fixture(email=email, **{AUTH_CLAIM: {"chatgpt_account_id": ACCOUNT_ID}}),
        "access_token": ACCESS_TOKEN,
        "refresh_token": REFRESH_TOKEN,
    }


class ReauthTestCase(unittest.TestCase):
    def assert_error(self, code, action, *args, **kwargs):
        with self.assertRaises(reauth.ReauthError) as raised:
            action(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)
        return str(raised.exception)


class AccountInputTests(ReauthTestCase):
    def test_mixed_rows_allow_email_only_and_empty_optional_columns(self):
        accounts = reauth.parse_accounts(
            "\ufeffemail,password,totp\r\n"
            "# Personal list\r\n"
            f" {FIRST_EMAIL.upper()} \r\n"
            f"{SECOND_EMAIL}\t\t{TOTP_SEED}\r\n"
            f"{THIRD_EMAIL}||n/a\r\n"
        )
        self.assertEqual(list(accounts), [FIRST_EMAIL, SECOND_EMAIL, THIRD_EMAIL])
        self.assertEqual((accounts[FIRST_EMAIL].password, accounts[FIRST_EMAIL].totp), ("", ""))
        self.assertEqual((accounts[SECOND_EMAIL].password, accounts[SECOND_EMAIL].totp), ("", TOTP_SEED))
        self.assertEqual((accounts[THIRD_EMAIL].password, accounts[THIRD_EMAIL].totp), ("", ""))

    def test_quoted_csv_preserves_password_whitespace_and_literal_separators(self):
        password = '  spaced, with | and ---- and "quotes"  '
        accounts = reauth.parse_accounts(f'{FIRST_EMAIL},"  spaced, with | and ---- and ""quotes""  ",')
        self.assertEqual(accounts[FIRST_EMAIL].password, password)

    def test_identical_duplicate_collapses_but_conflict_rejects_the_batch(self):
        first = f"{FIRST_EMAIL}----{PASSWORD}----{TOTP_SEED}"
        duplicate = f"{FIRST_EMAIL.upper()}----{PASSWORD}----{TOTP_SEED}"
        self.assertEqual(list(reauth.parse_accounts(f"{first}\n{duplicate}")), [FIRST_EMAIL])
        conflict = self.assert_error(
            "credential_conflict", reauth.parse_accounts,
            f"{SECOND_EMAIL}\n{first}\n{FIRST_EMAIL.upper()}----another",
        )
        self.assertNotIn(FIRST_EMAIL, conflict)
        self.assertNotIn(PASSWORD, conflict)

    def test_limits_use_byte_count_and_bound_password_and_account_count(self):
        self.assert_error("invalid_input", reauth.parse_accounts, "#" + "界" * (reauth.MAX_TEXT // 3 + 1))
        longest_password = "x" * 4096
        accounts = reauth.parse_accounts(f"{FIRST_EMAIL},{longest_password}")
        self.assertEqual(accounts[FIRST_EMAIL].password, longest_password)
        self.assert_error("invalid_input", reauth.parse_accounts, f"{FIRST_EMAIL},{longest_password}x")
        emails = [f"account-{number}@example.test" for number in range(reauth.MAX_ACCOUNTS + 1)]
        self.assertEqual(len(reauth.parse_accounts("\n".join(emails[:-1]))), reauth.MAX_ACCOUNTS)
        self.assert_error("invalid_input", reauth.parse_accounts, "\n".join(emails))

    def test_malformed_rows_and_authenticator_configs_are_rejected(self):
        self.assert_error("empty_accounts", reauth.parse_accounts, "# absent\n\n")
        for line in (
            "not-an-email",
            f"{FIRST_EMAIL},one,two,three",
            f'{FIRST_EMAIL},"unterminated',
            f"{FIRST_EMAIL},pass\x00word",
            f"{FIRST_EMAIL},password,abc123",
            f"{FIRST_EMAIL},,otpauth://hotp/Test?secret={TOTP_SEED}",
            f"{FIRST_EMAIL},,otpauth://totp/Test?secret={TOTP_SEED}&secret={TOTP_SEED}",
            f"{FIRST_EMAIL},,otpauth://totp/Test?secret={TOTP_SEED}&algorithm=MD5",
            f"{FIRST_EMAIL},,otpauth://totp/Test?secret={TOTP_SEED}&digits=9",
            f"{FIRST_EMAIL},,otpauth://totp/Test?secret={TOTP_SEED}&period=0",
        ):
            with self.subTest(line=line):
                self.assert_error("invalid_input", reauth.parse_accounts, line)

    def test_totp_matches_rfc_6238_appendix_b(self):
        vectors = [
            ("SHA1", b"12345678901234567890", "94287082", "07081804"),
            ("SHA256", b"12345678901234567890123456789012", "46119246", "68084774"),
            ("SHA512", b"1234567890123456789012345678901234567890123456789012345678901234",
             "90693936", "25091201"),
        ]
        for algorithm, key, first_code, second_code in vectors:
            with self.subTest(algorithm=algorithm):
                secret = base64.b32encode(key).decode().rstrip("=")
                uri = f"otpauth://totp/RFC6238?secret={secret}&digits=8&algorithm={algorithm}"
                self.assertEqual(reauth.totp_code(uri, now=59), (first_code, 1))
                self.assertEqual(reauth.totp_code(uri, now=1111111109), (second_code, 1))


class ManagerTests(ReauthTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.home = Path(self.directory.name) / "profile"
        self.candidates = []

    def manager(self, runner=None, *, seal=None, unseal=None):
        manager = reauth.Manager(
            self.home, seal or Mock(side_effect=AssertionError("unexpected seal")),
            unseal or Mock(side_effect=AssertionError("unexpected unseal")),
            lambda: list(self.candidates), ALIASES.__getitem__,
            runner=runner or Mock(side_effect=AssertionError("unexpected login")),
        )
        self.addCleanup(manager.close)
        return manager

    def finish(self, manager):
        manager.worker.join(timeout=5)
        self.assertFalse(manager.worker.is_alive())
        self.assertFalse(manager.status()["busy"])
        return manager.status()

    def dpapi(self):
        try:
            from cockpit_review_panel import privacy
        except ImportError:
            self.skipTest("Windows win32crypt is unavailable")
        return {"seal": privacy.seal, "unseal": privacy.unseal}

    def test_dpapi_round_trip_keeps_credentials_out_of_the_vault_bytes(self):
        codec = self.dpapi()
        line = f'{FIRST_EMAIL},"  {PASSWORD}  ",{TOTP_SEED}'
        manager = self.manager(**codec)
        self.assertEqual(manager.import_accounts(line, persist=True),
                         {"count": 1, "saved": True, "busy": False, "invalidSaved": False})
        raw = manager.path.read_bytes()
        self.assertTrue(raw.startswith(reauth.VAULT_HEADER + reauth.DPAPI_HEADER))
        for marker in (line, FIRST_EMAIL, PASSWORD, TOTP_SEED):
            self.assertNotIn(marker.encode(), raw)
        self.assertEqual(list(self.home.iterdir()), [manager.path])

        seen = []

        def runner(account, _cancel, _progress):
            seen.append((account.email, account.password, account.totp))
            return {"tokens": token_fixture(account.email)}

        reopened = self.manager(runner, **codec)
        self.assertTrue(reopened.info()["saved"])
        reopened.start(reopened.preview("all")["nonce"])
        self.assertEqual(self.finish(reopened)["succeeded"], 1)
        self.assertEqual(seen, [(FIRST_EMAIL, f"  {PASSWORD}  ", TOTP_SEED)])

        reopened.import_accounts(SECOND_EMAIL, persist=False)
        self.assertEqual(reopened.info()["count"], 1)
        self.assertFalse(reopened.info()["saved"])
        self.assertFalse(manager.path.exists())
        self.assertEqual(self.manager().info()["count"], 0)

    def test_clear_revokes_another_managers_saved_preview(self):
        codec = self.dpapi()
        writer = self.manager(**codec)
        writer.import_accounts(f"{FIRST_EMAIL},{PASSWORD},{TOTP_SEED}", persist=True)
        runner = Mock()
        reader = self.manager(runner, **codec)
        nonce = reader.preview("all")["nonce"]

        self.assertFalse(writer.clear_accounts()["saved"])

        self.assert_error("preview_expired", reader.start, nonce)
        self.assertEqual(reader.info()["count"], 0)
        self.assertFalse(reader.info()["saved"])
        runner.assert_not_called()

    def test_replacing_a_saved_list_revokes_another_managers_preview(self):
        codec = self.dpapi()
        writer = self.manager(**codec)
        writer.import_accounts(f"{FIRST_EMAIL},{PASSWORD}", persist=True)
        runner = Mock()
        reader = self.manager(runner, **codec)
        nonce = reader.preview("all")["nonce"]

        writer.import_accounts(f"{FIRST_EMAIL},replacement password", persist=True)

        self.assert_error("preview_expired", reader.start, nonce)
        self.assertTrue(writer.path.is_file())
        self.assertEqual(self.manager(**codec).info()["count"], 1)
        runner.assert_not_called()

    def test_clear_in_another_manager_cancels_result_without_status_polling(self):
        codec = self.dpapi()
        writer = self.manager(**codec)
        writer.import_accounts(f"{FIRST_EMAIL}\n{SECOND_EMAIL}", persist=True)
        entered, release = threading.Event(), threading.Event()
        calls = []

        def runner(account, _cancel, _progress):
            calls.append(account.email)
            entered.set()
            if not release.wait(timeout=5):
                raise AssertionError("runner release did not arrive")
            return {"tokens": token_fixture(account.email)}

        reader = self.manager(runner, **codec)
        reader.start(reader.preview("all")["nonce"])
        try:
            self.assertTrue(entered.wait(timeout=5))
            writer.clear_accounts()
        finally:
            release.set()

        status = self.finish(reader)
        self.assertEqual(calls, [FIRST_EMAIL])
        self.assertEqual(status["step"], "cancelled")
        self.assertEqual([row["status"] for row in status["rows"]], ["cancelled", "cancelled"])
        self.assert_error("no_results", reader.download)

    def test_plaintext_vault_is_rejected_before_unsealing(self):
        self.home.mkdir()
        raw = reauth.VAULT_HEADER + json.dumps({"version": 1, "text": FIRST_EMAIL}).encode()
        (self.home / "login-accounts-v1.bin").write_bytes(raw)
        unseal = Mock()
        manager = self.manager(unseal=unseal)
        self.assertEqual(manager.info()["count"], 0)
        self.assertTrue(manager.info()["invalidSaved"])
        self.assert_error("vault_invalid", manager.preview, "all")
        unseal.assert_not_called()
        self.assertEqual(manager.path.read_bytes(), raw)
        self.assertFalse(manager.clear_accounts()["invalidSaved"])
        self.assertFalse(manager.path.exists())

    def test_linked_vault_cannot_be_read_or_replaced(self):
        self.home.mkdir()
        target = self.home.parent / "outside.bin"
        target.write_bytes(b"outside fixture")
        vault = self.home / "login-accounts-v1.bin"
        try:
            vault.symlink_to(target)
        except OSError as exc:
            self.skipTest(f"Cannot create a local test symlink: {exc.strerror}")
        unseal = Mock()
        manager = self.manager(unseal=unseal)
        self.assertTrue(manager.info()["invalidSaved"])
        self.assert_error("vault_invalid", manager.import_accounts, FIRST_EMAIL, persist=True)
        self.assert_error("vault_invalid", manager.clear_accounts)
        unseal.assert_not_called()
        self.assertTrue(vault.is_symlink())
        self.assertEqual(target.read_bytes(), b"outside fixture")

    def test_conflicting_import_keeps_existing_accounts(self):
        manager = self.manager()
        manager.import_accounts(FIRST_EMAIL)
        self.assert_error(
            "credential_conflict", manager.import_accounts, f"{SECOND_EMAIL},one\n{SECOND_EMAIL},two",
        )
        preview = manager.preview("all")
        self.assertEqual([row["key"] for row in preview["rows"]], ["FIRST"])
        self.assertFalse(self.home.exists())

    def test_preview_limits_dropped_mode_to_matching_unique_candidates(self):
        manager = self.manager()
        manager.import_accounts(f"{FIRST_EMAIL},{PASSWORD},{TOTP_SEED}\n{SECOND_EMAIL}")
        self.candidates[:] = [
            {"email": SECOND_EMAIL.upper()}, {"email": SECOND_EMAIL}, {"email": THIRD_EMAIL},
        ]
        dropped = manager.preview("dropped")
        self.assertEqual([row["key"] for row in dropped["rows"]], ["SECOND"])
        self.assertEqual((dropped["unmatched"], dropped["missingPassword"], dropped["missingTotp"]), (1, 1, 1))
        all_accounts = manager.preview("all")
        self.assertEqual([row["key"] for row in all_accounts["rows"]], ["FIRST", "SECOND"])
        self.assertEqual(all_accounts["unmatched"], 0)
        for marker in (FIRST_EMAIL, SECOND_EMAIL, THIRD_EMAIL, PASSWORD, TOTP_SEED):
            self.assertNotIn(marker, json.dumps([dropped, all_accounts]))

    def test_start_rejects_an_expired_preview_without_launching_runner(self):
        runner = Mock()
        manager = self.manager(runner)
        manager.import_accounts(FIRST_EMAIL)
        with patch.object(reauth.time, "monotonic", return_value=1000):
            nonce = manager.preview("all")["nonce"]
        with patch.object(reauth.time, "monotonic", return_value=1301):
            self.assert_error("preview_expired", manager.start, nonce)
        runner.assert_not_called()

    def test_start_rejects_replay_and_requires_fresh_preview(self):
        runner = Mock(return_value={"tokens": token_fixture()})
        manager = self.manager(runner)
        manager.import_accounts(FIRST_EMAIL)
        nonce = manager.preview("all")["nonce"]
        manager.start(nonce)
        self.assertEqual(self.finish(manager)["succeeded"], 1)
        self.assert_error("preview_expired", manager.start, nonce)
        runner.assert_called_once()
        self.assertTrue(manager.status()["canDownload"])

    def test_start_rejects_a_malformed_nonce_without_launching_runner(self):
        runner = Mock()
        manager = self.manager(runner)
        manager.import_accounts(FIRST_EMAIL)
        for malformed in ("状态", "\ud800"):
            with self.subTest(nonce=malformed):
                manager.preview("all")
                self.assert_error("preview_expired", manager.start, malformed)
        runner.assert_not_called()

    def test_candidate_change_after_preview_prevents_start(self):
        runner = Mock()
        manager = self.manager(runner)
        manager.import_accounts(f"{FIRST_EMAIL}\n{SECOND_EMAIL}")
        self.candidates[:] = [{"email": FIRST_EMAIL}]
        nonce = manager.preview("dropped")["nonce"]
        self.candidates[:] = [{"email": SECOND_EMAIL}]
        self.assert_error("selection_changed", manager.start, nonce)
        self.assert_error("preview_expired", manager.start, nonce)
        runner.assert_not_called()

    def test_empty_intersection_cannot_start_any_account(self):
        runner = Mock()
        manager = self.manager(runner)
        manager.import_accounts(FIRST_EMAIL)
        self.candidates[:] = [{"email": SECOND_EMAIL}]
        nonce = manager.preview("dropped")["nonce"]
        self.assert_error("empty_accounts", manager.start, nonce)
        self.assert_error("no_results", manager.download)
        runner.assert_not_called()

    def test_failed_account_is_redacted_and_next_account_succeeds(self):
        reports = []

        def runner(account, _cancel, progress):
            if account.email == FIRST_EMAIL:
                progress(f"{account.email} {account.password} {ACCESS_TOKEN}", True)
                reports.append(manager.status())
                raise RuntimeError(f"{account.email} {account.password} {REFRESH_TOKEN}")
            return {"tokens": token_fixture(account.email)}

        manager = self.manager(runner)
        manager.import_accounts(f"{FIRST_EMAIL},{PASSWORD}\n{SECOND_EMAIL}")
        manager.start(manager.preview("all")["nonce"])
        status = self.finish(manager)
        self.assertEqual((status["completed"], status["failed"], status["succeeded"]), (2, 1, 1))
        self.assertEqual([row["status"] for row in status["rows"]], ["failed", "succeeded"])
        self.assertEqual(status["rows"][0]["message"], "oauth_failed")
        self.assertEqual(reports[0]["step"], "manual")
        self.assertTrue(reports[0]["needsHuman"])
        exported = json.loads(manager.download())
        self.assertEqual([entry["tokens"]["id_token"] for entry in exported],
                         [token_fixture(SECOND_EMAIL)["id_token"]])
        for marker in (FIRST_EMAIL, SECOND_EMAIL, PASSWORD, ACCESS_TOKEN, REFRESH_TOKEN):
            self.assertNotIn(marker, json.dumps([*reports, status]))
        self.assertFalse(self.home.exists())

    def test_manager_refuses_download_when_runner_returns_another_identity(self):
        runner = Mock(return_value={"tokens": token_fixture(SECOND_EMAIL)})
        manager = self.manager(runner)
        manager.import_accounts(FIRST_EMAIL)
        manager.start(manager.preview("all")["nonce"])
        status = self.finish(manager)
        self.assertEqual(status["rows"][0]["message"], "identity_mismatch")
        self.assertFalse(status["canDownload"])
        self.assert_error("no_results", manager.download)

    def test_cancel_during_validation_discards_uncommitted_result(self):
        entered, release = threading.Event(), threading.Event()
        validate = reauth.token_document

        def pause_validation(response, email):
            entered.set()
            if not release.wait(timeout=5):
                raise AssertionError("validation release did not arrive")
            return validate(response, email)

        manager = self.manager(Mock(return_value={"tokens": token_fixture()}))
        manager.import_accounts(FIRST_EMAIL)
        nonce = manager.preview("all")["nonce"]
        with patch.object(reauth, "token_document", side_effect=pause_validation):
            manager.start(nonce)
            try:
                self.assertTrue(entered.wait(timeout=5))
                manager.cancel()
            finally:
                release.set()
            status = self.finish(manager)

        self.assertEqual(status["rows"][0]["status"], "cancelled")
        self.assertFalse(status["canDownload"])
        self.assert_error("no_results", manager.download)

    def test_cancel_preserves_completed_download_and_busy_prevents_overwrite(self):
        entered = threading.Event()
        calls = []

        def runner(account, cancel, progress):
            calls.append(account.email)
            if account.email == FIRST_EMAIL:
                return {"tokens": token_fixture(account.email)}
            progress("challenge", True)
            entered.set()
            if not cancel.wait(timeout=5):
                raise AssertionError("cancel signal did not arrive")
            raise reauth.ReauthError("cancelled")

        manager = self.manager(runner)
        manager.import_accounts(f"{FIRST_EMAIL}\n{SECOND_EMAIL}\n{THIRD_EMAIL}")
        nonce = manager.preview("all")["nonce"]
        manager.start(nonce)
        self.assertTrue(entered.wait(timeout=5))
        self.assertEqual(manager.status()["step"], "challenge")
        self.assertTrue(manager.status()["needsHuman"])
        self.assert_error("busy", manager.import_accounts, THIRD_EMAIL)
        self.assert_error("busy", manager.clear_accounts)
        self.assert_error("busy", manager.preview, "all")
        self.assert_error("busy", manager.start, nonce)
        manager.cancel()
        status = self.finish(manager)
        self.assertEqual(calls, [FIRST_EMAIL, SECOND_EMAIL])
        self.assertEqual(status["step"], "cancelled")
        self.assertEqual((status["succeeded"], status["failed"]), (1, 0))
        self.assertEqual([row["status"] for row in status["rows"]], ["succeeded", "cancelled", "cancelled"])
        self.assertTrue(status["canDownload"])
        self.assertEqual(len(json.loads(manager.download())), 1)
        self.assertEqual(manager.info()["count"], 3)


class OAuthBoundaryTests(ReauthTestCase):
    def callback_request(self, callback, path, parameters, headers=None):
        port = callback.server.server_address[1]
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            connection.request("GET", f"{path}?{urlencode(parameters)}", headers=headers or {})
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def test_loopback_callback_accepts_exactly_one_matching_request(self):
        callback = reauth.Callback("fixture-state", port=0)
        self.addCleanup(callback.close)

        path = "/auth/callback"
        correct = [("state", "fixture-state"), ("code", "fixture-authorization-code")]
        unrelated = [
            ("/other", correct),
            (path, [("state", "wrong-state"), correct[1]]),
            (path, [("state", "状态"), correct[1]]),
            (path, [*correct, correct[0]]),
            (path, [*correct, correct[1]]),
        ]
        for target, parameters in unrelated:
            with self.subTest(target=target, parameters=parameters):
                self.assertEqual(self.callback_request(callback, target, parameters)[0], 400)
                self.assertFalse(callback.event.is_set())
        self.assertEqual(self.callback_request(callback, path, correct, {"Host": "elsewhere.test"})[0], 400)
        self.assertFalse(callback.event.is_set())
        status, body = self.callback_request(callback, path, correct)
        self.assertEqual(status, 200)
        self.assertTrue(callback.event.is_set())
        self.assertEqual(callback.code, "fixture-authorization-code")
        self.assertNotIn(b"fixture-authorization-code", body)
        self.assertEqual(self.callback_request(callback, path, [correct[0], ("code", "second-code")])[0], 400)
        self.assertEqual(callback.code, "fixture-authorization-code")

    def test_simultaneous_loopback_callbacks_record_only_one_code(self):
        callback = reauth.Callback("fixture-state", port=0)
        self.addCleanup(callback.close)
        ready = threading.Barrier(4, timeout=5)

        def submit(code):
            ready.wait()
            status, _ = self.callback_request(callback, "/auth/callback", {"state": "fixture-state", "code": code})
            return status, code

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(submit, (f"fixture-code-{number}" for number in range(4))))
        self.assertEqual(sorted(status for status, _ in results), [200, 400, 400, 400])
        self.assertEqual([code for status, code in results if status == 200], [callback.code])

    def test_token_document_projects_expected_fields_for_matching_identity(self):
        response = token_fixture(FIRST_EMAIL.upper())
        response["raw_extra"] = PASSWORD
        document = reauth.token_document(response, FIRST_EMAIL)
        self.assertEqual(set(document), {"OPENAI_API_KEY", "type", "tokens", "last_refresh"})
        self.assertEqual(document["type"], "codex")
        self.assertIsNone(document["OPENAI_API_KEY"])
        self.assertEqual(document["tokens"], {
            **token_fixture(FIRST_EMAIL.upper()), "account_id": ACCOUNT_ID,
        })
        self.assertTrue(document["last_refresh"].endswith("Z"))

    def test_access_token_account_claim_can_supply_the_account_id(self):
        response = token_fixture()
        response["id_token"] = claims_fixture(email=FIRST_EMAIL)
        response["access_token"] = claims_fixture(**{AUTH_CLAIM: {"chatgpt_account_id": ACCOUNT_ID}})
        self.assertEqual(reauth.token_document(response, FIRST_EMAIL)["tokens"]["account_id"], ACCOUNT_ID)

    def test_wrong_identity_missing_claims_and_invalid_token_fields_are_rejected(self):
        self.assert_error("identity_mismatch", reauth.token_document, token_fixture(SECOND_EMAIL), FIRST_EMAIL)
        for invalid_identity in ("opaque", claims_fixture(), claims_fixture(email=17)):
            self.assert_error("identity_mismatch", reauth.token_document,
                              {**token_fixture(), "id_token": invalid_identity}, FIRST_EMAIL)
        self.assert_error("oauth_failed", reauth.token_document,
                          {**token_fixture(), "id_token": claims_fixture(email=FIRST_EMAIL)}, FIRST_EMAIL)
        for field in ("id_token", "access_token", "refresh_token"):
            for invalid_value in (None, "", 17):
                with self.subTest(field=field, value=invalid_value):
                    self.assert_error("oauth_failed", reauth.token_document,
                                      {**token_fixture(), field: invalid_value}, FIRST_EMAIL)

    def test_credentials_are_only_supplied_to_exact_https_origins(self):
        for url in ("https://auth.openai.com/login", "https://AUTH0.OPENAI.COM:443/login"):
            self.assertTrue(reauth.trusted_login_page(url), url)
        for url in (
            "http://auth.openai.com/login",
            "https://auth.openai.com.evil.test/login",
            "https://evil.test/auth.openai.com/login",
            "https://auth.openai.com@evil.test/login",
            "https://user:pass@auth.openai.com/login",
            "https://@auth.openai.com/login",
            "https://auth.openai.com:444/login",
            "https://auth.openai.com:not-a-port/login",
            "https://auth.openai.com./login",
        ):
            self.assertFalse(reauth.trusted_login_page(url), url)


if __name__ == "__main__":
    unittest.main()
