"""Synthetic multi-tag export tests for the local panel's read-only workflow."""

import json
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_email_domains as domain_tests
import test_public_panel as panel


FIRST = "Fixture first tag"
SECOND = "Fixture second tag"
EXCLUDED = "Fixture unrelated tag"
DUPE = "fixture-overlap@outlook.com"
OUTLOOK = "fixture-second@outlook.com"
OTHER = "fixture-other@mail.example.invalid"
UNTAGGED = "fixture-untagged@outlook.com"
UNTAGGED_OTHER = "fixture-untagged-other@mail.example.invalid"
PASSWORD = "synthetic-password"
SECRET = "synthetic-2fa"
COUNTS = ("members", "emails", "apiKeys", "invalid", "duplicates")
PREVIEW = {"act": "emailPreview", "confirm": "preview-tag-export"}
EMAIL = {"act": "emailTxt", "confirm": "export-real-emails"}
CREDENTIAL = {"act": panel.CREDENTIAL_ACTION, "confirm": panel.CREDENTIAL_CONFIRMATION}
CLEANUP = {"act": "emailCleanup", "confirm": "clean-recovered-tag"}


def roster_rows():
    entries = [
        (DUPE, "Plus", [FIRST, SECOND]),
        (DUPE.upper(), "Team", [SECOND]),
        (OUTLOOK, "Plus", [FIRST]),
        (OTHER, "Plus", [SECOND]),
        ("fixture-api@outlook.com", "API_KEY", [FIRST, SECOND]),
        ("fixture..invalid@outlook.com", "Plus", [FIRST, SECOND]),
        (UNTAGGED, "Plus", []),
        ("fixture-unrelated@outlook.com", "Plus", [EXCLUDED]),
        ("fixture-recovered@outlook.com", "Plus", [panel.RECOVERED]),
        (UNTAGGED_OTHER, "Plus", []),
    ]
    return [dict(id=f"multitag-fixture-{index}", email=email, plan=plan, tags=tags)
            for index, (email, plan, tags) in enumerate(entries)]


def credentials_for(rows):
    return [dict(id=row["id"], email=row["email"], account_password=PASSWORD, two_factor_secret=SECRET)
            for row in rows]


class MultiTagExportTests(unittest.TestCase):
    setUp = panel.ReviewTests.setUp
    loopback = panel.ReviewTests.loopback
    save_roster = staticmethod(panel.ReviewTests.save_roster)
    email_tags = panel.ReviewTests.email_tags
    assert_email_download = panel.ReviewTests.assert_email_download
    assert_rejected = domain_tests.EmailDomainTests.assert_rejected

    def preview(self, post, keys, domain=None):
        status, _, body = post(dict(PREVIEW, keys=keys, domain=domain))
        self.assertEqual(status, 200, body)
        scope = json.loads(body)
        self.assertEqual(set(scope), {"key", "tagCount", "domain", "domains", *COUNTS})
        for row in roster_rows():
            self.assertNotIn(row["id"].encode(), body)
            self.assertNotIn(row["email"].casefold().encode(), body.lower())
        self.assertNotIn(PASSWORD.encode(), body)
        self.assertNotIn(SECRET.encode(), body)
        return scope

    def assert_counts(self, scope, expected):
        self.assertEqual(tuple(scope[name] for name in COUNTS), expected)

    def test_union_counts_domains_and_untagged_download(self):
        rows = roster_rows()
        with self.loopback(rows) as (post, roster):
            before = roster.read_bytes()
            total, items, _ = self.email_tags(post)
            self.assertEqual(total, len(rows))
            keys = [items[tag]["key"] for tag in (SECOND, FIRST)]
            scope = self.preview(post, keys)
            self.assertEqual(scope["tagCount"], 2)
            self.assertIsNone(scope["domain"])
            self.assert_counts(scope, (6, 3, 1, 1, 1))
            self.assertEqual(sum(items[tag]["members"] for tag in (FIRST, SECOND)), 9)
            self.assertEqual([entry["domain"] for entry in scope["domains"]],
                             ["mail.example.invalid", "outlook.com"])
            for entry, expected in zip(scope["domains"], ((1, 1, 0, 0, 0), (3, 2, 0, 0, 1))):
                self.assertEqual(set(entry), {"domain", *COUNTS})
                self.assert_counts(entry, expected)
            self.assert_email_download(post, scope["key"], (DUPE, OUTLOOK, OTHER))
            for action in (EMAIL, CREDENTIAL):
                self.assert_rejected(post, dict(action, key=scope["key"]), "preview_expired", (DUPE,))

            keys.append(items[panel.UNTAGGED]["key"])
            outlook = self.preview(post, keys, "outlook.com")
            self.assertEqual((outlook["tagCount"], outlook["domain"]), (3, "outlook.com"))
            self.assert_counts(outlook, (4, 3, 0, 0, 1))
            self.assert_email_download(post, outlook["key"], (DUPE, OUTLOOK, UNTAGGED))
            other = self.preview(post, keys, "mail.example.invalid")
            self.assert_email_download(post, other["key"], (OTHER, UNTAGGED_OTHER))
            self.assertFalse((self.home / "credential-calls").exists())
            self.assertEqual(roster.read_bytes(), before)
            self.assertEqual(list(self.home.rglob("*.txt")), [])

    def test_preview_validates_tag_keys_and_keeps_only_latest_combined_consent(self):
        with self.loopback(roster_rows()) as (post, _):
            _, items, _ = self.email_tags(post)
            first, second = (items[tag]["key"] for tag in (FIRST, SECOND))
            domain_key = items[FIRST]["domains"][0]["key"]
            cases = [
                (None, "selection_invalid"),
                (first, "selection_invalid"),
                ([], "selection_invalid"),
                ([first, first], "selection_invalid"),
                ([first, 1], "selection_invalid"),
                ([first, "bad-key"], "selection_invalid"),
                ([first, "0" * 64], "preview_expired"),
                ([first, domain_key], "selection_invalid"),
                ([f"{index:064x}" for index in range(101)], "selection_invalid"),
            ]
            for keys, code in cases:
                with self.subTest(keys=keys if not isinstance(keys, list) else len(keys)):
                    self.assert_rejected(post, dict(PREVIEW, keys=keys), code, (DUPE,))
            self.assert_rejected(post, dict(PREVIEW, keys=[first], domain="*.outlook.com"),
                                 "selection_invalid")
            self.assert_rejected(post, dict(PREVIEW, keys=[first], confirm="list-local-tags"),
                                 "confirmation_required")

            original = self.preview(post, [first, second])
            latest = self.preview(post, [second], "outlook.com")
            self.assertNotEqual(original["key"], latest["key"])
            self.assert_rejected(post, dict(EMAIL, key=original["key"]), "preview_expired")
            self.assert_rejected(post, dict(PREVIEW, keys=[latest["key"]]), "preview_expired")
            self.assert_rejected(post, dict(EMAIL, key=latest["key"]), "preview_expired")

            latest = self.preview(post, [first, second])
            _, refreshed, _ = self.email_tags(post)
            self.assert_rejected(post, dict(EMAIL, key=latest["key"]), "preview_expired")
            self.assert_rejected(post, dict(PREVIEW, keys=[first, second]), "preview_expired")
            fresh = self.preview(post, [refreshed[FIRST]["key"], refreshed[SECOND]["key"]])
            self.assert_email_download(post, fresh["key"], (DUPE, OUTLOOK, OTHER))
            self.assertFalse((self.home / "credential-calls").exists())

    def test_combined_preview_does_not_extend_tag_expiry(self):
        exporter = self.ctx["loadmod"]("export-cockpit-tag-emails")
        rows = roster_rows()
        accounts = exporter["normalize_accounts"]({row["id"]: row for row in rows})
        session = exporter["EmailSession"]()
        clock = Mock(return_value=100)
        read = Mock(return_value=accounts)
        with patch.dict(exporter["select"].__globals__, time=SimpleNamespace(monotonic=clock), read_cockpit=read):
            items = {item["label"]: item for item in session.list_items(accounts)["items"]}
            keys = [items[tag]["key"] for tag in (FIRST, SECOND)]
            clock.return_value = 999
            scope = session.preview(keys)
            read.assert_called_once_with()
            clock.return_value = 1000
            for call in (lambda: session.resolve(scope["key"]), lambda: session.preview(keys)):
                with self.assertRaises(exporter["ExportError"]) as caught:
                    call()
                self.assertEqual(caught.exception.code, "preview_expired")
            read.assert_called_once_with()

    def test_credentials_merge_equal_duplicate_and_fail_closed_on_conflict(self):
        rows = roster_rows()
        for conflict in (False, True):
            with self.subTest(conflict=conflict):
                credentials = credentials_for(rows)
                if conflict:
                    credentials[1]["account_password"] = "synthetic-conflict"
                marker = self.home / "credential-calls"
                marker.unlink(missing_ok=True)
                with self.loopback(rows, credentials) as (post, _):
                    _, items, _ = self.email_tags(post)
                    scope = self.preview(post, [items[tag]["key"] for tag in (FIRST, SECOND)], "outlook.com")
                    request = dict(CREDENTIAL, key=scope["key"])
                    private = (DUPE, OUTLOOK, PASSWORD, SECRET, "synthetic-conflict")
                    self.assert_rejected(post, dict(request, confirm=EMAIL["confirm"]),
                                         "confirmation_required", private)
                    self.assertFalse(marker.exists())
                    if conflict:
                        self.assert_rejected(post, request, "credential_conflict", private)
                    else:
                        headers = {}
                        status, mime, body = post(request, headers_out=headers)
                        self.assertEqual((status, mime), (200, "text/plain; charset=utf-8"))
                        expected = "".join(f"{email}----{PASSWORD}----{SECRET}\r\n" for email in (DUPE, OUTLOOK))
                        self.assertEqual(body, expected.encode())
                        self.assertEqual(headers["x-cockpit-export-count"], "2")
                    for action in (EMAIL, CREDENTIAL):
                        self.assert_rejected(post, dict(action, key=scope["key"]), "preview_expired", private)
                    self.assertEqual(marker.read_bytes(), b".")
                    self.assertEqual(list(self.home.rglob("*.txt")), [])

    def test_credentials_native_request_contains_each_matching_id_once(self):
        exporter = self.ctx["loadmod"]("export-cockpit-tag-emails")
        rows = roster_rows()
        accounts = exporter["normalize_accounts"]({row["id"]: row for row in rows})
        selected = exporter["select_many"](accounts, (FIRST, SECOND), "outlook.com")
        reply = subprocess.CompletedProcess([], 0, json.dumps({"rows": credentials_for(rows[:3])}), "")
        with patch.object(subprocess, "run", return_value=reply) as run:
            exporter["read_credentials"](selected)
        run.assert_called_once()
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), [
            dict(id=row["id"], email=row["email"], tags=sorted(row["tags"])) for row in rows[:3]
        ])

    def test_freshness_before_preview_and_before_and_after_credential_read(self):
        rows = roster_rows()
        changed = [dict(row) for row in rows]
        changed[2]["email"] = "fixture-changed@outlook.com"
        marker = self.home / "credential-calls"
        private = (DUPE, OUTLOOK, PASSWORD, SECRET, changed[2]["email"])
        with self.loopback(rows, credentials_for(rows)) as (post, roster):
            _, items, _ = self.email_tags(post)
            keys = [items[tag]["key"] for tag in (FIRST, SECOND)]
            self.save_roster(roster, changed)
            self.assert_rejected(post, dict(PREVIEW, keys=keys, domain="outlook.com"), "selection_stale", private)
            self.assertFalse(marker.exists())

            self.save_roster(roster, rows)
            scope = self.preview(post, keys, "outlook.com")
            self.save_roster(roster, changed)
            self.assert_rejected(post, dict(CREDENTIAL, key=scope["key"]), "selection_stale", private)
            self.assertFalse(marker.exists())

            self.save_roster(roster, rows)
            scope = self.preview(post, keys, "outlook.com")
            self.save_roster(self.home / "changed-roster.json", changed)
            request = dict(CREDENTIAL, key=scope["key"])
            self.assert_rejected(post, request, "selection_stale", private)
            self.assert_rejected(post, request, "preview_expired", private)
            self.assertEqual(marker.read_bytes(), b".")

    def test_cleanup_rejects_combined_keys_even_for_one_cleanup_capable_label(self):
        with self.loopback(roster_rows(), pending=True) as (post, roster):
            before = roster.read_bytes()
            _, items, _ = self.email_tags(post)
            recover = items[panel.RECOVERED]
            self.assertTrue(recover["cleanup"])
            for keys in ([recover["key"]], [recover["key"], items[FIRST]["key"]]):
                with self.subTest(tags=len(keys)):
                    scope = self.preview(post, keys)
                    self.assert_rejected(post, dict(CLEANUP, key=scope["key"]), "selection_invalid")
            self.assertFalse((self.home / "credential-calls").exists())
            self.assertEqual(roster.read_bytes(), before)
            self.assertEqual(list(self.home.rglob("*.txt")), [])


if __name__ == "__main__":
    unittest.main()
