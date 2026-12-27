"""Offline HTTP regressions for selecting multiple email suffixes."""

import json
import subprocess
import unittest
from unittest.mock import patch

import test_multitag_export as multi
import test_public_panel as panel


OUTLOOK = "outlook.com"
HOTMAIL = "hotmail.com"
OUTLOOK_EMAIL = "fixture-shared@outlook.com"
HOTMAIL_EMAIL = "fixture-hotmail@hotmail.com"
UNTAGGED_EMAIL = "fixture-untagged@hotmail.com"
IDN_EMAIL = "fixture-idn@示例.invalid"
IDN_DOMAIN = "xn--fsq092h.invalid"
SUBDOMAIN = "sub.outlook.com"
LOOKALIKE = "hotmail.com.evil.invalid"
PASSWORD = "synthetic-multi-domain-password"
SECRET = "synthetic-multi-domain-secret"


def roster_rows():
    entries = [
        (OUTLOOK_EMAIL, "Plus", [multi.FIRST, multi.SECOND]),
        (OUTLOOK_EMAIL.upper(), "Team", [multi.SECOND]),
        (HOTMAIL_EMAIL, "Plus", [multi.FIRST, multi.SECOND]),
        (f"fixture-subdomain@{SUBDOMAIN}", "Plus", [multi.FIRST]),
        (f"fixture-lookalike@{LOOKALIKE}", "Plus", [multi.SECOND]),
        (IDN_EMAIL, "Plus", [multi.FIRST]),
        ("fixture-api@hotmail.com", "API_KEY", [multi.SECOND]),
        ("fixture..malformed@outlook.com", "Plus", [multi.FIRST]),
        (UNTAGGED_EMAIL, "Plus", []),
        ("fixture-excluded@hotmail.com", "Plus", [multi.EXCLUDED]),
        ("fixture-recovered@outlook.com", "Plus", [panel.RECOVERED]),
        ("fixture-recovered@hotmail.com", "Plus", [panel.RECOVERED]),
        ("fixture-excluded-domain@example.invalid", "Plus", [multi.EXCLUDED]),
    ]
    return [dict(id=f"multidomain-fixture-{index:02d}", email=email, plan=plan, tags=tags)
            for index, (email, plan, tags) in enumerate(entries)]


def credentials_for(rows):
    return [dict(id=row["id"], email=row["email"], account_password=PASSWORD, two_factor_secret=SECRET)
            for row in rows]


class MultiDomainExportTests(unittest.TestCase):
    setUp = panel.ReviewTests.setUp
    loopback = panel.ReviewTests.loopback
    save_roster = staticmethod(panel.ReviewTests.save_roster)
    email_tags = panel.ReviewTests.email_tags
    assert_email_download = panel.ReviewTests.assert_email_download
    assert_rejected = multi.MultiTagExportTests.assert_rejected
    assert_counts = multi.MultiTagExportTests.assert_counts

    def selected_tags(self, post, *tags):
        _, items, _ = self.email_tags(post)
        return [items[tag]["key"] for tag in tags]

    def preview(self, post, keys, **domain_request):
        status, _, body = post(dict(multi.PREVIEW, keys=keys, **domain_request))
        self.assertEqual(status, 200, body)
        scope = json.loads(body)
        text = json.dumps(scope, ensure_ascii=False).casefold()
        for row in roster_rows():
            self.assertNotIn(row["id"], text)
            self.assertNotIn(row["email"].casefold(), text)
        for value in (PASSWORD, SECRET):
            self.assertNotIn(value, text)
        fields = {"key", "tagCount", "domain", "domains", *multi.COUNTS}
        self.assertEqual(set(scope), fields | ({"selectedDomains"} if "domains" in domain_request else set()))
        return scope

    def test_union_counts_and_email_download_match_only_two_full_domains(self):
        with self.loopback(roster_rows()) as (post, roster):
            before = roster.read_bytes()
            keys = self.selected_tags(post, multi.SECOND, multi.FIRST, panel.UNTAGGED)
            scope = self.preview(post, keys, domains=["@Outlook.COM", HOTMAIL, "@HOTMAIL.com"])
            self.assertEqual(scope["selectedDomains"], [HOTMAIL, OUTLOOK])
            self.assertEqual(scope["tagCount"], 3)
            self.assert_counts(scope, (4, 3, 0, 0, 1))
            candidates = scope["domains"]
            self.assertEqual([item["domain"] for item in candidates], [HOTMAIL, LOOKALIKE, OUTLOOK, SUBDOMAIN, IDN_DOMAIN])
            counts_by_domain = {HOTMAIL: (2, 2, 0, 0, 0), OUTLOOK: (2, 1, 0, 0, 1)}
            for candidate in candidates:
                self.assertEqual(set(candidate), {"domain", *multi.COUNTS})
                self.assert_counts(candidate, counts_by_domain.get(candidate["domain"], (1, 1, 0, 0, 0)))
            self.assert_email_download(post, scope["key"], (OUTLOOK_EMAIL, HOTMAIL_EMAIL, UNTAGGED_EMAIL))
            for action in (multi.EMAIL, multi.CREDENTIAL):
                self.assert_rejected(post, dict(action, key=scope["key"]), "preview_expired", (OUTLOOK_EMAIL,))
            self.assertFalse((self.home / "credential-calls").exists())
            self.assertEqual(roster.read_bytes(), before)
            self.assertEqual(list(self.home.rglob("*.txt")), [])

    def test_null_idna_and_single_domain_compatibility(self):
        with self.loopback(roster_rows()) as (post, _):
            keys = self.selected_tags(post, multi.FIRST, multi.SECOND)
            legacy = self.preview(post, keys, domain=OUTLOOK)
            self.assertEqual(legacy["domain"], OUTLOOK)
            self.assert_counts(legacy, (2, 1, 0, 0, 1))
            self.assert_email_download(post, legacy["key"], (OUTLOOK_EMAIL,))

            idn = self.preview(post, keys, domains=["@示例.INVALID", IDN_DOMAIN.upper(), HOTMAIL])
            self.assertEqual(idn["selectedDomains"], [HOTMAIL, IDN_DOMAIN])
            self.assert_counts(idn, (2, 2, 0, 0, 0))
            self.assert_email_download(post, idn["key"], (HOTMAIL_EMAIL, IDN_EMAIL))

            all_domains = self.preview(post, keys, domains=None)
            self.assertIsNone(all_domains["selectedDomains"])
            self.assert_counts(all_domains, (8, 5, 1, 1, 1))
            self.assert_email_download(post, all_domains["key"], (
                OUTLOOK_EMAIL, HOTMAIL_EMAIL, IDN_EMAIL,
                f"fixture-subdomain@{SUBDOMAIN}", f"fixture-lookalike@{LOOKALIKE}",
            ))

    def test_invalid_domains_never_read_credentials_and_revoke_prior_scope(self):
        rows = roster_rows()
        marker = self.home / "credential-calls"
        with self.loopback(rows, credentials_for(rows)) as (post, _):
            keys = self.selected_tags(post, multi.FIRST, multi.SECOND)
            conditions = (
                {"domains": []},
                {"domains": HOTMAIL},
                {"domains": [HOTMAIL, None]},
                {"domains": [HOTMAIL, ""]},
                {"domains": [HOTMAIL, "*.outlook.com"]},
                {"domains": [HOTMAIL, "example.invalid"]},
                {"domains": [HOTMAIL] * 101},
                {"domain": OUTLOOK, "domains": [HOTMAIL]},
                {"domain": None, "domains": None},
            )
            for request in conditions:
                with self.subTest(request=request):
                    scope = self.preview(post, keys, domains=[HOTMAIL, OUTLOOK])
                    self.assert_rejected(post, dict(multi.PREVIEW, keys=keys, **request), "selection_invalid")
                    self.assert_rejected(post, dict(multi.CREDENTIAL, key=scope["key"]), "preview_expired")
                    self.assertFalse(marker.exists())

            scope = self.preview(post, keys, domains=[HOTMAIL] * 100)
            self.assertEqual(scope["selectedDomains"], [HOTMAIL])
            keys_new = self.selected_tags(post, multi.FIRST, multi.SECOND)
            self.assert_rejected(post, dict(multi.CREDENTIAL, key=scope["key"]), "preview_expired")
            self.assert_rejected(post, dict(multi.PREVIEW, keys=keys, domains=[HOTMAIL]), "preview_expired")
            fresh = self.preview(post, keys_new, domains=[HOTMAIL, OUTLOOK])
            latest = self.preview(post, keys_new, domains=[HOTMAIL])
            self.assert_rejected(post, dict(multi.EMAIL, key=fresh["key"]), "preview_expired")
            self.assert_email_download(post, latest["key"], (HOTMAIL_EMAIL,))
            self.assertFalse(marker.exists())

    def test_credentials_txt_deduplicates_equal_rows_and_rejects_conflicts(self):
        rows = roster_rows()
        marker = self.home / "credential-calls"
        for conflict in (False, True):
            with self.subTest(conflict=conflict):
                credentials = credentials_for(rows)
                if conflict:
                    credentials[1]["two_factor_secret"] = "synthetic-conflicting-secret"
                marker.unlink(missing_ok=True)
                with self.loopback(rows, credentials) as (post, _):
                    keys = self.selected_tags(post, multi.FIRST, multi.SECOND)
                    scope = self.preview(post, keys, domains=[OUTLOOK, HOTMAIL])
                    request = dict(multi.CREDENTIAL, key=scope["key"])
                    private = (OUTLOOK_EMAIL, HOTMAIL_EMAIL, PASSWORD, SECRET, "synthetic-conflicting-secret")
                    self.assertFalse(marker.exists())
                    if conflict:
                        self.assert_rejected(post, request, "credential_conflict", private)
                    else:
                        headers = {}
                        status, mime, body = post(request, headers_out=headers)
                        lines = [f"{email}----{PASSWORD}----{SECRET}\r\n" for email in (HOTMAIL_EMAIL, OUTLOOK_EMAIL)]
                        self.assertEqual((status, mime, body), (200, "text/plain; charset=utf-8", "".join(lines).encode()))
                        self.assertEqual(headers["x-cockpit-export-count"], "2")
                    for action in (multi.EMAIL, multi.CREDENTIAL):
                        self.assert_rejected(post, dict(action, key=scope["key"]), "preview_expired", private)
                    self.assertEqual(marker.read_bytes(), b".")
                    self.assertFalse(list(self.home.rglob("*.txt")))

    def test_native_credential_request_includes_each_matching_identity_once(self):
        exporter = self.ctx["loadmod"]("export-cockpit-tag-emails")
        rows = roster_rows()
        accounts = exporter["normalize_accounts"]({row["id"]: row for row in rows})
        chosen = exporter["select_many"](accounts, (multi.FIRST, multi.SECOND), (HOTMAIL, OUTLOOK))
        reply = subprocess.CompletedProcess([], 0, json.dumps({"rows": credentials_for(rows[:3])}), "")
        with patch.object(subprocess, "run", return_value=reply) as run:
            exporter["read_credentials"](chosen)
        run.assert_called_once()
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), [
            dict(id=row["id"], email=row["email"], tags=sorted(row["tags"])) for row in rows[:3]
        ])

    def test_credential_scope_checks_both_domains_before_and_after_native_read(self):
        rows = roster_rows()
        marker = self.home / "credential-calls"
        before_read = [dict(row) for row in rows]
        after_read = [dict(row) for row in rows]
        before_read[2]["email"] = "fixture-changed@hotmail.com"
        after_read[0]["email"] = "fixture-changed@outlook.com"
        private = (OUTLOOK_EMAIL, HOTMAIL_EMAIL, PASSWORD, SECRET, before_read[2]["email"], after_read[0]["email"])
        with self.loopback(rows, credentials_for(rows)) as (post, roster):
            keys = self.selected_tags(post, multi.FIRST, multi.SECOND)
            scope = self.preview(post, keys, domains=[HOTMAIL, OUTLOOK])
            self.save_roster(roster, before_read)
            self.assert_rejected(post, dict(multi.CREDENTIAL, key=scope["key"]), "selection_stale", private)
            self.assertFalse(marker.exists())

            self.save_roster(roster, rows)
            scope = self.preview(post, keys, domains=[HOTMAIL, OUTLOOK])
            self.save_roster(self.home / "changed-roster.json", after_read)
            request = dict(multi.CREDENTIAL, key=scope["key"])
            self.assert_rejected(post, request, "selection_stale", private)
            self.assert_rejected(post, request, "preview_expired", private)
            self.assertEqual(marker.read_bytes(), b".")

    def test_multidomain_consent_cannot_cleanup_even_one_recovered_tag(self):
        with self.loopback(roster_rows(), pending=True) as (post, roster):
            before = roster.read_bytes()
            _, items, _ = self.email_tags(post)
            recovered = items[panel.RECOVERED]
            self.assertTrue(recovered["cleanup"])
            scope = self.preview(post, [recovered["key"]], domains=[HOTMAIL, OUTLOOK])
            self.assert_rejected(post, dict(multi.CLEANUP, key=scope["key"]), "selection_invalid")
            self.assertFalse((self.home / "credential-calls").exists())
            self.assertEqual(roster.read_bytes(), before)
            self.assertFalse(list(self.home.rglob("*.txt")))


if __name__ == "__main__":
    unittest.main()
