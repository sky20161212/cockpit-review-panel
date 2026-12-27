from contextlib import nullcontext, redirect_stderr, redirect_stdout
import io
import json
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_public_panel as panel


OTHER_TAG = "Separate fixture tag"
OUTLOOK = "fixture-selected@outlook.com"
SUBDOMAIN = "fixture-subdomain@sub.outlook.com"
LOOKALIKE = "fixture-lookalike@outlook.com.evil.invalid"
IDN = "xn--fsq092h.invalid"


def roster_rows():
    entries = [
        (OUTLOOK, "Plus", [panel.TAGGED, panel.RECOVERED]),
        (OUTLOOK.upper(), "Plus", [panel.TAGGED]),
        (SUBDOMAIN, "Plus", [panel.TAGGED, panel.RECOVERED]),
        (LOOKALIKE, "Plus", [panel.TAGGED]),
        ("fixture-unicode@示例.invalid", "Plus", [panel.TAGGED]),
        (f"fixture-ascii@{IDN}", "Plus", [panel.TAGGED]),
        ("fixture-api@outlook.com", "API_KEY", [panel.TAGGED]),
        ("fixture-api-only@api-only.invalid", "API_KEY", [panel.TAGGED]),
        ("fixture..malformed@invalid-only.invalid", "Plus", [panel.TAGGED]),
        ("fixture-other-tag@outlook.com", "Plus", [OTHER_TAG]),
        ("fixture-untagged@OUTLOOK.COM", "Plus", []),
        ("fixture-untagged-other@other.invalid", "Plus", []),
    ]
    return [dict(id=f"domain-fixture-{index}", email=email, plan=plan, tags=tags)
            for index, (email, plan, tags) in enumerate(entries)]


def domain_choices(item):
    return {choice["domain"]: choice for choice in item["domains"]}


def credentials_for(rows):
    return [dict(id=row["id"], email=row["email"],
                 account_password="fixture-password" if index < 2 else f"excluded-password-{index}",
                 two_factor_secret="fixture-secret" if index < 2 else f"excluded-secret-{index}")
            for index, row in enumerate(rows)]


class EmailDomainTests(unittest.TestCase):
    setUp = panel.ReviewTests.setUp
    loopback = panel.ReviewTests.loopback
    save_roster = staticmethod(panel.ReviewTests.save_roster)
    email_tags = panel.ReviewTests.email_tags
    assert_email_download = panel.ReviewTests.assert_email_download

    def fixtures(self):
        exporter = self.ctx["loadmod"]("export-cockpit-tag-emails")
        rows = roster_rows()
        return exporter, exporter["normalize_accounts"]({row["id"]: row for row in rows})

    def test_selection_matches_full_domain_with_normalization_and_deduplication(self):
        exporter, accounts = self.fixtures()
        select = exporter["select"]
        selection = select(accounts, panel.TAGGED, "@Outlook.COM")
        self.assertEqual(selection.domain, "outlook.com")
        self.assertEqual(selection.emails, (OUTLOOK,))
        self.assertEqual(tuple(account.email for account in selection.members), (OUTLOOK, OUTLOOK.upper()))
        self.assertEqual((selection.api_key_count, selection.invalid_count, selection.duplicate_count), (0, 0, 1))
        self.assertEqual(select(accounts, panel.TAGGED, "sub.outlook.com").emails, (SUBDOMAIN,))
        self.assertEqual(select(accounts, panel.TAGGED, "outlook.com.evil.invalid").emails, (LOOKALIKE,))
        self.assertEqual(select(accounts, OTHER_TAG, "outlook.com").emails, ("fixture-other-tag@outlook.com",))

        for domain in ("@示例.INVALID", IDN.upper()):
            with self.subTest(domain=domain):
                selected = select(accounts, panel.TAGGED, domain)
                self.assertEqual(selected.domain, IDN)
                self.assertCountEqual(selected.emails, (f"fixture-ascii@{IDN}", "fixture-unicode@示例.invalid"))

    def test_missing_domain_has_no_members_and_empty_input_cannot_export_all(self):
        exporter, accounts = self.fixtures()
        select = exporter["select"]
        missing = select(accounts, panel.TAGGED, "missing.invalid")
        self.assertFalse(missing.members)
        self.assertFalse(missing.emails)
        with self.assertRaises(exporter["ExportError"]) as missing_export:
            exporter["email_bytes"](missing)
        self.assertEqual(missing_export.exception.code, "empty_selection")
        for domain in ("", "@", "*.outlook.com", ".outlook.com"):
            with self.subTest(domain=domain):
                with self.assertRaises(exporter["ExportError"]) as invalid:
                    select(accounts, panel.TAGGED, domain)
                self.assertEqual(invalid.exception.code, "selection_invalid")

    def test_preview_lists_sorted_domain_counts_and_keeps_all_key(self):
        exporter, accounts = self.fixtures()
        session = exporter["EmailSession"]()
        items = {item["label"]: item for item in session.list_items(accounts)["items"]}
        item = items[panel.TAGGED]
        found = domain_choices(item)
        self.assertEqual([choice["domain"] for choice in item["domains"]],
                         sorted(["outlook.com", "sub.outlook.com", "outlook.com.evil.invalid", IDN]))
        fields = ("members", "emails", "apiKeys", "invalid", "duplicates")
        self.assertEqual(tuple(item[name] for name in fields), (9, 5, 2, 1, 1))
        for domain, counts in {"outlook.com": (2, 1, 0, 0, 1), IDN: (2, 2, 0, 0, 0),
                               "sub.outlook.com": (1, 1, 0, 0, 0),
                               "outlook.com.evil.invalid": (1, 1, 0, 0, 0)}.items():
            with self.subTest(domain=domain):
                choice = found[domain]
                self.assertEqual(set(choice), {"key", "domain", *fields})
                self.assertEqual(tuple(choice[name] for name in fields), counts)
        other = domain_choices(items[OTHER_TAG])["outlook.com"]
        self.assertEqual(len({item["key"], found["outlook.com"]["key"], other["key"]}), 3)

        with patch.dict(exporter["select"].__globals__, read_cockpit=Mock(return_value=accounts)):
            tag, selected = session.resolve(found["outlook.com"]["key"])
            self.assertEqual((tag, selected.domain, selected.emails), (panel.TAGGED, "outlook.com", (OUTLOOK,)))
            tag, selected = session.resolve(other["key"])
            self.assertEqual((tag, selected.domain, selected.emails),
                             (OTHER_TAG, "outlook.com", ("fixture-other-tag@outlook.com",)))
            tag, selected = session.resolve(item["key"])
            self.assertEqual((tag, selected.domain), (panel.TAGGED, None))
            self.assertIn(SUBDOMAIN, selected.emails)

    def test_preview_expires_even_when_the_clock_advances_during_roster_read(self):
        exporter, accounts = self.fixtures()
        session = exporter["EmailSession"]()
        clock = Mock()
        with patch.dict(exporter["select"].__globals__, time=SimpleNamespace(monotonic=clock),
                        read_cockpit=Mock(return_value=accounts)):
            for call_times, code in (((0, 901), "preview_expired"), ((0, 899, 901), "selection_stale")):
                with self.subTest(code=code):
                    clock.side_effect = call_times
                    item = next(item for item in session.list_items(accounts)["items"] if item["label"] == panel.TAGGED)
                    key = domain_choices(item)["outlook.com"]["key"]
                    with self.assertRaises(exporter["ExportError"]) as caught:
                        session.resolve(key)
                    self.assertEqual(caught.exception.code, code)

    def assert_rejected(self, post, request, code, private=()):
        status, _, body = post(request)
        self.assertIn(status, (400, 409))
        self.assertEqual(json.loads(body)["code"], code)
        for value in private:
            self.assertNotIn(value.encode("utf-8"), body)

    def test_http_email_download_refreshes_keys_and_keeps_domain_and_label(self):
        rows = roster_rows()
        with self.loopback(rows) as (post, _):
            _, before, _ = self.email_tags(post)
            _, after, preview = self.email_tags(post)
            for row in rows:
                self.assertNotIn(row["email"].casefold(), preview.decode("utf-8").casefold())
                self.assertNotIn(row["id"].encode("utf-8"), preview)
            action = dict(act="emailTxt", confirm="export-real-emails")
            old_key = domain_choices(before[panel.TAGGED])["outlook.com"]["key"]
            new_key = domain_choices(after[panel.TAGGED])["outlook.com"]["key"]
            self.assertNotEqual(old_key, new_key)
            self.assert_rejected(post, dict(action, key=old_key), "preview_expired", (OUTLOOK,))
            self.assert_email_download(post, new_key, (OUTLOOK,))
            self.assert_rejected(post, dict(action, key=new_key), "preview_expired", (OUTLOOK,))
            other = domain_choices(after[OTHER_TAG])["outlook.com"]["key"]
            self.assert_email_download(post, other, ("fixture-other-tag@outlook.com",))
            untagged = domain_choices(after[panel.UNTAGGED])["outlook.com"]["key"]
            self.assert_email_download(post, untagged, ("fixture-untagged@OUTLOOK.COM",))
            self.assertEqual(list(self.home.rglob("*.txt")), [])

    def test_http_credentials_download_has_only_matching_rows_and_consumes_key(self):
        rows = roster_rows()
        marker = self.home / "credential-calls"
        with self.loopback(rows, credentials_for(rows)) as (post, _):
            initial = {act: post({"act": act})[2] for act in ("load", "status")}
            _, items, preview = self.email_tags(post)
            self.assertNotIn(b"fixture-secret", preview)
            key = domain_choices(items[panel.TAGGED])["outlook.com"]["key"]
            request = dict(act=panel.CREDENTIAL_ACTION, confirm=panel.CREDENTIAL_CONFIRMATION, key=key)
            self.assert_rejected(post, dict(request, confirm="export-real-emails"), "confirmation_required")
            self.assertFalse(marker.exists())
            headers = {}
            status, mime, body = post(request, headers_out=headers)
            self.assertEqual(status, 200, body)
            self.assertEqual(mime, "text/plain; charset=utf-8")
            self.assertEqual(body, f"{OUTLOOK}----fixture-password----fixture-secret\r\n".encode("utf-8"))
            self.assertEqual(headers["x-cockpit-export-count"], "1")
            for action in (request, dict(act="emailTxt", confirm="export-real-emails", key=key)):
                self.assert_rejected(post, action, "preview_expired", (OUTLOOK, "fixture-secret"))
            self.assertEqual(marker.read_bytes(), b".")
            for act, previous in initial.items():
                self.assertEqual(post({"act": act})[2], previous)
            self.assertEqual(list(self.home.rglob("*.txt")), [])

    def test_http_domain_roster_is_checked_before_and_after_credential_read(self):
        rows = roster_rows()
        marker = self.home / "credential-calls"
        private = (OUTLOOK, "fixture-secret", "fixture-password", "excluded-password")
        action = dict(act=panel.CREDENTIAL_ACTION, confirm=panel.CREDENTIAL_CONFIRMATION)
        changed = [dict(row) for row in rows]
        changed[2]["email"] = "fixture-new-match@outlook.com"
        with self.loopback(rows, credentials_for(rows)) as (post, roster):
            _, items, _ = self.email_tags(post)
            self.save_roster(roster, changed)
            key = domain_choices(items[panel.TAGGED])["outlook.com"]["key"]
            self.assert_rejected(post, dict(action, key=key), "selection_stale", private)
            self.assertFalse(marker.exists())

            self.save_roster(roster, rows)
            _, items, _ = self.email_tags(post)
            self.save_roster(self.home / "changed-roster.json", changed)
            key = domain_choices(items[panel.TAGGED])["outlook.com"]["key"]
            request = dict(action, key=key)
            self.assert_rejected(post, request, "selection_stale", private)
            self.assertEqual(marker.read_bytes(), b".")
            self.assert_rejected(post, request, "preview_expired", private)
            self.assertEqual(marker.read_bytes(), b".")

    def test_domain_preview_tracks_matching_members_even_if_email_counts_are_unchanged(self):
        exporter, accounts = self.fixtures()
        session = exporter["EmailSession"]()
        items = {item["label"]: item for item in session.list_items(accounts)["items"]}
        rows = roster_rows()
        rows[2]["email"] = "fixture-unrelated-change@sub.outlook.com"
        rows[9]["id"] = "domain-fixture-replacement"
        changed = exporter["normalize_accounts"]({row["id"]: row for row in rows})
        with patch.dict(exporter["select"].__globals__, read_cockpit=Mock(return_value=changed)):
            unaffected = domain_choices(items[panel.TAGGED])["outlook.com"]["key"]
            self.assertEqual(session.resolve(unaffected)[1].emails, (OUTLOOK,))
            replaced = domain_choices(items[OTHER_TAG])["outlook.com"]["key"]
            with self.assertRaises(exporter["ExportError"]) as caught:
                session.resolve(replaced)
            self.assertEqual(caught.exception.code, "selection_stale")

    def test_credentials_adapter_receives_only_selected_identities(self):
        exporter, accounts = self.fixtures()
        selection = exporter["select"](accounts, panel.TAGGED, "outlook.com")
        rows = roster_rows()[:2]
        reply = subprocess.CompletedProcess([], 0, json.dumps({"rows": credentials_for(rows)}), "")
        with patch.object(subprocess, "run", return_value=reply) as run:
            exporter["read_credentials"](selection)
        run.assert_called_once()
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), [
            dict(id=row["id"], email=row["email"], tags=sorted(row["tags"])) for row in rows
        ])

    def test_cleanup_rejects_domain_key_even_with_write_permission(self):
        exporter, accounts = self.fixtures()
        session = exporter["EmailSession"]()
        read = Mock(return_value=accounts)
        loadmod = Mock(side_effect=AssertionError("cleanup implementation must not load"))
        args = dict(act="emailCleanup", confirm="clean-recovered-tag")
        with patch.dict(exporter["select"].__globals__, read_cockpit=read), \
             patch.dict(exporter, read_cockpit=read), \
             patch.dict(self.ctx, WRITES_ENABLED=True, exclusive=nullcontext, loadmod=loadmod):
            preview = self.ctx["email_action"](exporter, session, dict(act="emailTags", confirm="list-local-tags"))
            recovery = next(item for item in preview["items"] if item["label"] == panel.RECOVERED)
            self.assertTrue(recovery["cleanup"])
            self.assertEqual(recovery["members"], 2)
            key = domain_choices(recovery)["outlook.com"]["key"]
            with self.assertRaises(self.ctx["Problem"]) as rejected:
                self.ctx["email_action"](exporter, session, dict(args, key=key))
            self.assertEqual(rejected.exception.code, "selection_invalid")
            loadmod.assert_not_called()

    def test_cli_applies_domain_to_tagged_and_untagged_exports(self):
        exporter, accounts = self.fixtures()
        main = exporter["main"]
        for index, (args, expected) in enumerate((
            (["--tag", panel.TAGGED, "--domain", "@OUTLOOK.COM"], (OUTLOOK,)),
            (["--untagged", "--domain", "outlook.com"], ("fixture-untagged@OUTLOOK.COM",)),
            (["--untagged"], ("fixture-untagged@OUTLOOK.COM", "fixture-untagged-other@other.invalid")),
        )):
            with self.subTest(args=args):
                output = self.home / f"cli-export-{index}"
                with patch.object(sys, "argv", ["export", *args, "--output-dir", str(output)]), \
                     patch.dict(main.__globals__, read_cockpit=Mock(return_value=accounts)), \
                     redirect_stdout(io.StringIO()):
                    self.assertEqual(main(), 0)
                saved, = output.glob("*.txt")
                self.assertCountEqual(saved.read_text(encoding="utf-8").splitlines(), expected)

    def test_cli_rejects_domain_without_tag_selection_before_reading(self):
        exporter, _ = self.fixtures()
        main = exporter["main"]
        read = Mock(side_effect=AssertionError("unexpected roster read"))
        launch_panel = Mock(side_effect=AssertionError("unexpected panel launch"))
        self_test = Mock(side_effect=AssertionError("unexpected self-test"))
        for action in ([], ["--list-tags"], ["--self-test"]):
            with self.subTest(action=action), redirect_stderr(io.StringIO()), \
                 patch.object(sys, "argv", ["export", *action, "--domain", "outlook.com"]), \
                 patch.dict(main.__globals__, read_cockpit=read, self_test=self_test,
                            runpy=SimpleNamespace(run_path=launch_panel)):
                with self.assertRaises(SystemExit) as rejected:
                    main()
                self.assertEqual(rejected.exception.code, 2)
        read.assert_not_called()
        launch_panel.assert_not_called()
