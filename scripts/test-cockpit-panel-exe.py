"""Verify a packaged Cockpit EXE using a clean profile and a synthetic offline report.

Usage: python scripts/test-cockpit-panel-exe.py --exe dist/cockpit-review-panel-windows-x64.exe
Add --ui-output DIR for local Chrome checks of exports and login preparation.
"""
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit


EXPECTED_TXT = b"alpha@example.invalid\r\nbeta@example.invalid\r\n"
EXPORT_TAGS = ("示例分组", "需要重新授权")
EXPORT_DOMAIN = "example.invalid"
SECOND_DOMAIN = "second.invalid"
EXCLUDED_DOMAIN = "third.invalid"
FIXTURE_PASSWORD = "synthetic-password-密码"
FIXTURE_TWO_FACTOR = "SYNTHETICFACTOR"
LOGIN_LIST = f"alpha@example.invalid,{FIXTURE_PASSWORD}\nbeta@example.invalid"
EXPECTED_CREDENTIALS = (
    f"alpha@example.invalid----{FIXTURE_PASSWORD}----{FIXTURE_TWO_FACTOR}\r\n"
    "beta@example.invalid--------\r\n"
).encode("utf-8")
PRIVATE_FIXTURE_FIELDS = (b"@example.invalid", b"fixture-id", b"synthetic-password-", FIXTURE_TWO_FACTOR.encode("ascii"))
MULTI_TXT = EXPECTED_TXT.replace(b"beta@example.invalid", b"beta@second.invalid")
MULTI_CREDENTIALS = EXPECTED_CREDENTIALS.replace(b"beta@example.invalid", b"beta@second.invalid")
MULTI_PRIVATE_FIELDS = PRIVATE_FIXTURE_FIELDS + (b"beta@second.invalid", b"gamma@third.invalid")
EXPECTED_APP_VERSION = re.search(
    r'^APP_VERSION\s*=\s*["\']([^"\']+)["\']',
    (Path(__file__).resolve().parents[1] / "cockpit_review_panel" / "runtime.py").read_text(encoding="utf-8"),
    re.MULTILINE,
).group(1)


def stop_test_process(process):
    """Stop only an owned test process, allowing it to exit during taskkill."""
    if process.poll() is None:
        result = subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=20)
        # The launcher can finish between poll() and taskkill. A nonzero kill
        # result is harmless only when the owned process has actually exited.
        if result.returncode and process.poll() is None:
            raise RuntimeError("The owned smoke-test process could not be stopped")
    process.wait(timeout=20)


def fixture_preview_key(scope, selected_domains, *, multi=False):
    def counts(item):
        return tuple(item[name] for name in ("members", "emails", "duplicates", "apiKeys", "invalid"))

    whole = (5, 3, 1, 1, 0) if multi else (4, 2, 1, 1, 0)
    domains = {EXPORT_DOMAIN: (2, 1, 1, 0, 0)} if multi else {EXPORT_DOMAIN: (3, 2, 1, 0, 0)}
    if multi:
        domains.update({SECOND_DOMAIN: (1, 1, 0, 0, 0), EXCLUDED_DOMAIN: (1, 1, 0, 0, 0)})
    filtered = whole
    if selected_domains:
        filtered = tuple(map(sum, zip(*(domains[name] for name in selected_domains))))
    key = scope["key"]
    if (scope["tagCount"] != len(EXPORT_TAGS) or scope["selectedDomains"] != selected_domains
            or counts(scope) != filtered
            or [(item["domain"], counts(item)) for item in scope["domains"]] != sorted(domains.items())
            or not re.fullmatch(r"[a-f0-9]{64}", key)):
        raise ValueError("Unexpected combined preview counts, domain or export key")
    return key


def post_api(connection, headers, **request):
    connection.request("POST", "/api", json.dumps(request), headers)
    response = connection.getresponse()
    return response.status, response.headers, response.read()


def check_combined_cleanup(connection, headers):
    status, _, raw = post_api(connection, headers, act="emailTags", confirm="list-local-tags")
    if status != 200 or any(field in raw for field in PRIVATE_FIXTURE_FIELDS):
        raise ValueError("Cleanup fixture catalog failed or exposed a private field")
    items = {row["label"]: row["key"] for row in json.loads(raw)["items"]}
    status, _, raw = post_api(connection, headers, act="emailPreview", confirm="preview-tag-export",
                              keys=[items[label] for label in EXPORT_TAGS], domains=None)
    if status != 200 or any(field in raw for field in PRIVATE_FIXTURE_FIELDS):
        raise ValueError("Cleanup fixture preview failed or exposed a private field")
    key = fixture_preview_key(json.loads(raw), None)
    status, response_headers, raw = post_api(connection, headers, act="emailCleanup",
                                             confirm="clean-recovered-tag", key=key)
    if (status != 400 or response_headers.get("Content-Disposition")
            or any(field in raw for field in PRIVATE_FIXTURE_FIELDS)
            or json.loads(raw).get("code") != "selection_invalid"):
        raise ValueError("Writable panel did not reject combined scope for cleanup")


def check_email_api(connection, headers, fixture=None, invocations=None, roster=None):
    def post(**request):
        return post_api(connection, headers, **request)

    def catalog():
        status, _, raw = post(act="emailTags", confirm="list-local-tags")
        if status != 200 or any(field in raw for field in PRIVATE_FIXTURE_FIELDS):
            raise ValueError("Tag preview failed or exposed a private field")
        items = {row["label"]: row for row in json.loads(raw)["items"]}
        item = items[EXPORT_TAGS[0]]
        if (item["members"], item["emails"], item["duplicates"], item["apiKeys"]) != (4, 2, 1, 1):
            raise ValueError("Unexpected tag statistics")
        domains = item["domains"]
        if len(domains) != 1:
            raise ValueError("Expected one complete domain for the synthetic tag")
        domain = domains[0]
        if (domain["domain"], domain["members"], domain["emails"], domain["duplicates"], domain["apiKeys"], domain["invalid"]) != (
                "example.invalid", 3, 2, 1, 0, 0):
            raise ValueError("Unexpected synthetic domain or filtered counts")
        if domain["key"] == item["key"]:
            raise ValueError("The domain and whole tag share an export key")
        return item, domain, [items[label]["key"] for label in EXPORT_TAGS]

    def combined(keys, domains):
        status, _, raw = post(act="emailPreview", keys=keys, domains=domains, confirm="preview-tag-export")
        if status != 200 or any(field in raw for field in PRIVATE_FIXTURE_FIELDS):
            raise ValueError("Combined preview failed or exposed a private field")
        key = fixture_preview_key(json.loads(raw), domains)
        if key in keys:
            raise ValueError("Combined preview reused a tag key")
        return key

    def require_rejected(request):
        status, response_headers, raw = post(**request)
        if (status != 400 or response_headers.get("Content-Disposition")
                or any(field in raw for field in PRIVATE_FIXTURE_FIELDS)):
            raise ValueError("A rejected export returned an attachment or private fields")

    def download_emails(key):
        request = dict(act="emailTxt", confirm="export-real-emails", key=key)
        status, response_headers, txt = post(**request)
        if (status != 200 or response_headers.get("Content-Type") != "text/plain; charset=utf-8" or txt != EXPECTED_TXT
                or response_headers.get("X-Cockpit-Export-Count") != "2"
                or not re.fullmatch(r'attachment; filename="cockpit-emails-\d{8}-\d{6}-\d{6}\.txt"', response_headers.get("Content-Disposition", ""))):
            raise ValueError("Incorrect packaged TXT")
        require_rejected(request)

    first, first_domain, _ = catalog()
    second, second_domain, _ = catalog()
    if (first["choiceId"] != second["choiceId"]
            or len({first["key"], second["key"], first_domain["key"], second_domain["key"]}) != 4):
        raise ValueError("Refreshing tags did not preserve choices and rotate consent keys")
    for stale, current in ((first, second), (first_domain, second_domain)):
        require_rejected(dict(act="emailTxt", confirm="export-real-emails", key=stale["key"]))
        download_emails(current["key"])

    _, _, keys = catalog()
    status, _, raw = post(act="emailPreview", keys=keys, domain=EXPORT_DOMAIN, confirm="preview-tag-export")
    if status != 200 or any(field in raw for field in PRIVATE_FIXTURE_FIELDS):
        raise ValueError("Legacy preview failed or exposed a private field")
    legacy = json.loads(raw)
    if legacy["domain"] != EXPORT_DOMAIN or "selectedDomains" in legacy:
        raise ValueError("Legacy single-domain preview changed its scope format")
    download_emails(legacy["key"])
    all_domains = combined(keys, None)
    selected_domain = combined(keys, [EXPORT_DOMAIN])
    if all_domains == selected_domain:
        raise ValueError("Repreview did not rotate the combined key")
    require_rejected(dict(act="emailTxt", confirm="export-real-emails", key=all_domains))
    download_emails(selected_domain)

    expired = combined(keys, None)
    _, _, new_keys = catalog()
    require_rejected(dict(act="emailTxt", confirm="export-real-emails", key=expired))
    require_rejected(dict(act="emailPreview", confirm="preview-tag-export", keys=keys, domains=[EXPORT_DOMAIN]))
    request = dict(act="emailCredentialsTxt", key=combined(new_keys, [EXPORT_DOMAIN]))
    require_rejected(request)
    require_rejected(dict(request, confirm="export-real-emails"))
    if invocations is not None and invocations.exists():
        raise ValueError("Backend was called before credential export confirmation")

    request["confirm"] = "export-account-credentials"
    status, response_headers, txt = post(**request)
    if (status != 200 or txt != EXPECTED_CREDENTIALS
            or response_headers.get("Content-Type") != "text/plain; charset=utf-8"
            or not re.fullmatch(r'attachment; filename="cockpit-accounts-\d{8}-\d{6}-\d{6}\.txt"', response_headers.get("Content-Disposition", ""))
            or response_headers.get("X-Cockpit-Export-Count") != "2"
            or response_headers.get("Cache-Control") != "no-store, private"
            or response_headers.get("X-Cockpit-Missing-Password") != "1"
            or response_headers.get("X-Cockpit-Missing-2FA") != "1"):
        raise ValueError("Incorrect packaged credential TXT or download headers")
    require_rejected(request)
    require_rejected(dict(request, act="emailTxt", confirm="export-real-emails"))
    if invocations is not None and invocations.read_text(encoding="ascii").splitlines() != ["export-credentials"]:
        raise ValueError("Expected exactly one backend call for the confirmed export")

    if fixture is None:
        original = roster.read_bytes()
        changed = json.loads(original)
        changed[1]["email"] = "different@example.invalid"
        try:
            roster.write_text(json.dumps(changed), encoding="ascii")
            _, domain, _ = catalog()
            request["key"] = domain["key"]
            status, response_headers, body = post(**request)
            if status != 400 or json.loads(body).get("code") != "selection_stale" or response_headers.get("Content-Disposition"):
                raise ValueError("The actual native adapter did not reject mismatched roster identity")
            if any(field in body for field in PRIVATE_FIXTURE_FIELDS):
                raise ValueError("The actual adapter failure exposed private fields")
        finally:
            roster.write_bytes(original)
        return

    _, _, keys = catalog()
    request["key"] = combined(keys, [EXPORT_DOMAIN])
    original = fixture.read_bytes()
    conflicting = json.loads(original)
    conflicting["rows"][-1]["account_password"] = "synthetic-password-conflict"
    try:
        fixture.write_text(json.dumps(conflicting), encoding="ascii")
        require_rejected(request)
        require_rejected(request)
    finally:
        fixture.write_bytes(original)
    if invocations.read_text(encoding="ascii").splitlines() != ["export-credentials"] * 2:
        raise ValueError("Expected one backend call for the conflicting account rows")


def add_fixture_domains(records):
    records[1]["email"] = f"beta@{SECOND_DOMAIN}"
    records.append(dict(id="fixture-id-4", plan="Plus", email=f"gamma@{EXCLUDED_DOMAIN}", tags=[EXPORT_TAGS[0]]))
    return records


def check_multidomain_email_api(connection, headers, roster, url=None, output=None):
    original = roster.read_bytes()
    try:
        roster.write_text(json.dumps(add_fixture_domains(json.loads(original))), encoding="ascii")
        status, _, raw = post_api(connection, headers, act="emailTags", confirm="list-local-tags")
        if status != 200 or any(field in raw for field in MULTI_PRIVATE_FIELDS):
            raise ValueError("Multi-domain catalog failed or exposed a private field")
        items = {row["label"]: row["key"] for row in json.loads(raw)["items"]}
        request = dict(act="emailPreview", confirm="preview-tag-export", keys=[items[label] for label in EXPORT_TAGS])
        for scope in (dict(domains=[]), dict(domains=["unknown.invalid"]),
                      dict(domain=EXPORT_DOMAIN, domains=[SECOND_DOMAIN])):
            status, response_headers, raw = post_api(connection, headers, **request, **scope)
            if (status != 400 or response_headers.get("Content-Disposition")
                    or any(field in raw for field in MULTI_PRIVATE_FIELDS)):
                raise ValueError("An invalid multi-domain selection was accepted or exposed a private field")

        status, _, raw = post_api(connection, headers, **request, domains=None)
        if status != 200 or any(field in raw for field in MULTI_PRIVATE_FIELDS):
            raise ValueError("All-domains preview failed or exposed a private field")
        whole_key = fixture_preview_key(json.loads(raw), None, multi=True)
        status, _, raw = post_api(connection, headers, **request, domains=[SECOND_DOMAIN, EXPORT_DOMAIN, SECOND_DOMAIN])
        if status != 200 or any(field in raw for field in MULTI_PRIVATE_FIELDS):
            raise ValueError("Two-domain preview failed or exposed a private field")
        key = fixture_preview_key(json.loads(raw), [EXPORT_DOMAIN, SECOND_DOMAIN], multi=True)
        if key == whole_key or key in items.values():
            raise ValueError("Two-domain preview reused a previous key")
        status, response_headers, txt = post_api(connection, headers, act="emailTxt", confirm="export-real-emails", key=key)
        if (status != 200 or txt != MULTI_TXT or response_headers.get("X-Cockpit-Export-Count") != "2"
                or response_headers.get("Content-Type") != "text/plain; charset=utf-8"):
            raise ValueError("Two-domain TXT included the unselected domain or incorrect emails")
        if output is not None:
            fixture = roster.with_name("synthetic-credentials.json")
            original_fixture = fixture.read_bytes()
            try:
                _, _, calls = credential_fixture(roster.parent)
                check_email_browser(url, output, multi=True)
                if calls.read_text(encoding="ascii").splitlines() != ["export-credentials"] * 3:
                    raise ValueError("Expected one backend call for the confirmed multi-domain browser export")
            finally:
                fixture.write_bytes(original_fixture)
    finally:
        roster.write_bytes(original)


def credential_fixture(profile):
    backend = profile / "backend.cmd"
    backend.write_bytes(
        b'@echo off\r\n'
        b'if "%*"=="capabilities" (echo {"version":"0.5.1","protocol":1,"features":["metadata","credential_export"]} & exit /b 0)\r\n'
        b'>>"%~dp0backend-calls.txt" echo export-credentials\r\n'
        b'if not "%*"=="export-credentials --confirm-sensitive-export" exit /b 1\r\n'
        b'type "%~dp0synthetic-credentials.json"\r\n'
    )
    fixture = profile / "synthetic-credentials.json"
    accounts = json.loads((profile / "synthetic.json").read_text(encoding="utf-8"))
    rows = [
        dict(id=account["id"], email=account["email"],
             account_password=FIXTURE_PASSWORD if i != 1 else None,
             two_factor_secret=FIXTURE_TWO_FACTOR if i != 1 else None)
        for i, account in enumerate(accounts[:3])
    ]
    fixture.write_text(json.dumps(dict(rows=rows)), encoding="ascii")
    return backend, fixture, profile / "backend-calls.txt"


def check_no_saved_credentials(profile):
    data = profile / "CockpitReviewPanel" / "data"
    if (data / "exports").exists() or any(profile.rglob("cockpit-accounts*.txt")):
        raise ValueError("The panel stored an extra export copy")
    for path in data.rglob("*"):
        if not path.is_file():
            continue
        contents = path.read_bytes()
        if any(marker in contents for marker in PRIVATE_FIXTURE_FIELDS[2:]):
            raise ValueError("The panel persisted a private fixture field")


def check_reauth_browser(page, output, expect):
    entry = page.get_by_role("button", name="登录与补授权", exact=True)
    dialog = page.get_by_role("dialog", name="登录与补授权", exact=True)
    saved = page.locator("#reauthSaved")
    mode = page.locator("#reauthMode")
    textarea = page.locator("#reauthText")
    preview = page.locator("#reauthPreviewResult")
    start = page.locator("#reauthStart")

    entry.click()
    expect(dialog).to_be_visible()
    expect(saved).to_have_text("当前运行 0 个账号 · 本机加密保存 0 个")
    expect(mode).to_have_value("dropped")
    expect(page.locator("#reauthPersist")).not_to_be_checked()
    textarea.fill(LOGIN_LIST)
    page.locator("#reauthImport").click()
    expect(textarea).to_have_value("")
    expect(saved).to_have_text("当前运行 2 个账号 · 本机加密保存 0 个")
    mode.select_option("all")
    page.locator("#reauthPreview").click()
    expect(preview).to_contain_text("可登录 2 个")
    expect(preview).to_contain_text("缺密码 1 个")
    labels = preview.locator("tbody tr td:first-child")
    expect(labels).to_have_count(2)
    rows = labels.all_text_contents()
    if len(set(rows)) != 2 or any(not re.fullmatch(r"账号 [0-9A-F]{10}", label) for label in rows):
        raise AssertionError("Login preview did not show distinct anonymous account labels")
    markup = dialog.evaluate("node => node.outerHTML").encode("utf-8")
    if any(field in markup for field in PRIVATE_FIXTURE_FIELDS):
        raise AssertionError("Login preview exposed synthetic login details")
    expect(page.locator("#reauthConsent")).not_to_be_checked()
    expect(start).to_be_disabled()
    page.screenshot(path=output / "login-dialog.png")

    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    entry.click()
    expect(saved).to_have_text("当前运行 2 个账号 · 本机加密保存 0 个")
    expect(textarea).to_have_value("")
    expect(mode).to_have_value("dropped")
    expect(preview).to_be_hidden()
    expect(start).to_be_hidden()
    page.locator("#reauthAskClear").click()
    expect(page.locator("#reauthClearConfirm")).to_be_visible()
    expect(saved).to_have_text("当前运行 2 个账号 · 本机加密保存 0 个")
    page.locator("#reauthClear").click()
    expect(saved).to_have_text("当前运行 0 个账号 · 本机加密保存 0 个")
    expect(page.locator("#reauthPreview")).to_be_disabled()
    dialog.get_by_role("button", name="关闭", exact=True).first.click()
    expect(dialog).to_be_hidden()


def check_email_browser(url, output, *, multi=False):
    from playwright.sync_api import expect, sync_playwright

    output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(accept_downloads=True, viewport={"width": 1366, "height": 860})
        page.set_default_timeout(10000)
        errors, calls = [], []
        fail_next = False
        selected_domains = [EXPORT_DOMAIN, SECOND_DOMAIN] if multi else [EXPORT_DOMAIN]
        available_domains = selected_domains + ([EXCLUDED_DOMAIN] if multi else [])
        email_txt = MULTI_TXT if multi else EXPECTED_TXT
        credential_txt = MULTI_CREDENTIALS if multi else EXPECTED_CREDENTIALS
        page.on("pageerror", lambda error: errors.append(type(error).__name__))

        def intercept(route):
            nonlocal fail_next
            if urlsplit(route.request.url).netloc != url.netloc:
                route.abort()
                return
            if route.request.method == "POST":
                request = route.request.post_data_json
                calls.append(request)
                if request.get("act") == "reauthStart":
                    route.abort()
                    return
                if fail_next and request.get("act") == "emailCredentialsTxt":
                    fail_next = False
                    route.fulfill(status=400, content_type="application/json", body=json.dumps({
                        "code":"credential_conflict", "error":"synthetic-password-private-error"}))
                    return
            route.continue_()

        def click_api(selector, action):
            with page.expect_response(lambda response: response.request.method == "POST"
                                      and response.request.post_data_json.get("act") == action) as event:
                page.locator(selector).click()
            response = event.value
            private_fields = MULTI_PRIVATE_FIELDS if multi else PRIVATE_FIXTURE_FIELDS
            if response.status != 200 or any(field in response.body() for field in private_fields):
                raise AssertionError("Browser preview failed or exposed a private field")
            return response.request.post_data_json, response.json()

        def catalog():
            _, result = click_api("#emailListButton", "emailTags")
            expect(page.locator("#emailListButton")).to_be_enabled()
            return {item["label"]: item for item in result["items"]}

        def domain_options(*, counted=False):
            counts = [1, 1, 1] if multi else [2]
            expected = [f"@{name}（{counts[i]}）" if counted else f"@{name}"
                        for i, name in enumerate(available_domains)]
            expect(page.locator("#emailDomain .emailDomainChoice span")).to_have_text(expected)

        def domain_box(name):
            return page.locator(f'#emailDomain input[value="{name}"]')

        def preview(items, domains):
            expect(page.locator("#emailPreviewButton")).to_have_text("核对所选范围")
            request, scope = click_api("#emailPreviewButton", "emailPreview")
            keys = {items[label]["key"] for label in EXPORT_TAGS}
            sent_keys = request.pop("keys")
            if (len(sent_keys) != len(keys) or set(sent_keys) != keys
                    or request != dict(act="emailPreview", domains=domains, confirm="preview-tag-export")):
                raise AssertionError("Browser preview did not request the checked tags and selected domains")
            key = fixture_preview_key(scope, domains, multi=multi)
            if key in keys:
                raise AssertionError("Browser preview reused a tag key")
            members, emails = str(scope["members"]), str(scope["emails"])
            expect(page.locator("#emailPreview .kv b")).to_have_text(
                [members, emails, "0" if domains else "1", "0", "1"])
            domain_options(counted=True)
            expect(page.locator("#emailConsent")).to_be_enabled()
            expect(page.locator("#emailDownload")).to_be_disabled()
            return key

        def require_new_preview():
            expect(page.locator("#emailPreview")).to_be_hidden()
            expect(page.locator("#emailConsent")).not_to_be_checked()
            expect(page.locator("#emailConsent")).to_be_disabled()
            expect(page.locator("#emailDownload")).to_be_disabled()

        def check_tags():
            for label in EXPORT_TAGS:
                page.get_by_label(label, exact=True).check()
            expect(page.locator("#emailTag input:checked")).to_have_count(len(EXPORT_TAGS))
            expect(page.locator("#emailDomainAll")).to_be_checked()
            domain_options()
            require_new_preview()

        def select_domains(items):
            whole_key = preview(items, None)
            page.locator("#emailConsent").check()
            domain_box(EXPORT_DOMAIN).check()
            require_new_preview()
            expect(page.locator("#emailDomainAll")).not_to_be_checked()
            domain_box(EXPORT_DOMAIN).uncheck()
            expect(page.locator("#emailDomain input:checked")).to_have_count(0)
            expect(page.locator("#emailDomainAll")).not_to_be_checked()
            expect(page.locator("#emailPreviewButton")).to_be_disabled()
            domain_box(EXPORT_DOMAIN).check()
            page.locator("#emailDomainClear").click()
            expect(page.locator("#emailDomainAll")).not_to_be_checked()
            expect(page.locator("#emailDomain input:checked")).to_have_count(0)
            expect(page.locator("#emailPreviewButton")).to_be_disabled()
            page.locator("#emailDomainAll").check()
            expect(page.locator("#emailPreviewButton")).to_be_enabled()
            for domain in selected_domains:
                domain_box(domain).check()
            domain_key = preview(items, selected_domains)
            if domain_key == whole_key:
                raise AssertionError("Changing domains did not rotate the combined key")
            return domain_key

        def refresh_domain(items, previous_key):
            refreshed = catalog()
            for label in EXPORT_TAGS:
                expect(page.get_by_label(label, exact=True)).to_be_checked()
                if (refreshed[label]["choiceId"] != items[label]["choiceId"]
                        or refreshed[label]["key"] == items[label]["key"]):
                    raise AssertionError("Refreshing did not retain the tag choice and rotate its key")
            expect(page.locator("#emailTag input:checked")).to_have_count(len(EXPORT_TAGS))
            expect(page.locator("#emailDomainAll")).not_to_be_checked()
            expect(page.locator("#emailDomain input:checked")).to_have_count(len(selected_domains))
            for domain in selected_domains:
                expect(domain_box(domain)).to_be_checked()
            domain_options()
            require_new_preview()
            key = preview(refreshed, selected_domains)
            if key == previous_key:
                raise AssertionError("Refresh and repreview did not rotate the combined key")
            return key

        def check_private_fields():
            body = page.locator("body").inner_text().encode("utf-8")
            fixture_emails = (b"alpha@example.invalid", b"beta@example.invalid", b"skip@example.invalid",
                              b"beta@second.invalid", b"gamma@third.invalid")
            if (any(email in body.lower() for email in fixture_emails)
                    or any(field in body for field in PRIVATE_FIXTURE_FIELDS[1:])):
                raise AssertionError("The browser displayed a private preview field")

        def download(kind, expected):
            with page.expect_download() as event:
                page.locator("#emailDownload").click()
            if not re.fullmatch(r"cockpit-" + kind + r"-\d{8}-\d{6}-\d{6}\.txt", event.value.suggested_filename) or event.value.path().read_bytes() != expected:
                raise AssertionError("Incorrect browser download filename or contents")
            page.locator("#modal").wait_for(state="hidden")

        def reopen():
            page.locator("[data-act='tagEmails']").click()
            if (page.locator("#emailPicker").is_visible() or page.locator("#emailConsent").is_checked()
                    or page.locator("#emailFormat").input_value() != "emails"
                    or not page.locator("#emailDomainAll").is_checked()
                    or page.locator("#emailDomain input:checked").count()):
                raise AssertionError("Consent, mode, domain or custom labels survived closing the dialog")

        page.route("**/*", intercept)
        page.goto(url.geturl())
        page.locator("#emailListButton").wait_for()
        if any(call.get("act") == "emailTags" for call in calls) or not page.locator("#emailDownload").is_disabled():
            raise AssertionError("Dashboard loaded tags or enabled download too early")
        items = catalog()
        check_private_fields()
        if not page.locator("#emailDownload").is_disabled() or page.locator("#emailFormat").input_value() != "emails":
            raise AssertionError("The default email mode failed to require confirmation")
        page.get_by_label(EXPORT_TAGS[1], exact=True).check()
        if page.locator("#emailCleanupSection").is_visible():
            raise AssertionError("Read-only session offered a write")
        page.locator("#emailSelectAll").click()
        expect(page.locator("#emailTag input:checked")).to_have_count(len(items))
        page.locator("#emailClear").click()
        expect(page.locator("#emailTag input:checked")).to_have_count(0)
        expect(page.locator("#emailPreviewButton")).to_be_disabled()
        check_tags()
        domain_key = select_domains(items)
        page.locator("#emailConsent").check()
        email_key = refresh_domain(items, domain_key)
        page.locator("#emailConsent").check()
        page.screenshot(path=output / "tag-emails.png")
        download("emails", email_txt)
        if "2" not in page.locator("#toast").inner_text():
            raise AssertionError("Missing email export count")
        reopen()
        items = catalog()
        check_tags()
        rejected_credentials_key = select_domains(items)

        for mode in ("credentials", "emails", "credentials"):
            page.locator("#emailConsent").check()
            page.locator("#emailFormat").select_option(mode)
            if page.locator("#emailConsent").is_checked() or not page.locator("#emailDownload").is_disabled():
                raise AssertionError("Changing the export format did not clear consent")
        check_private_fields()
        page.locator("#emailConsent").check()
        fail_next = True
        page.locator("#emailDownload").click()
        page.locator("#emailStatus").filter(has_text="冲突").wait_for()
        if not page.locator("#emailConsent").is_disabled() or "private-error" in page.locator("body").inner_text():
            raise AssertionError("Failed export did not require refresh or exposed a raw diagnostic")
        page.screenshot(path=output / "export-error.png")
        credentials_key = refresh_domain(items, rejected_credentials_key)
        page.locator("#emailConsent").check()
        page.screenshot(path=output / "tag-credentials.png")
        download("accounts", credential_txt)
        summary = page.locator("#toast").inner_text()
        if not all(value in summary for value in ("2", "密码", "1", "2FA")):
            raise AssertionError("Missing credential completeness summary")
        page.screenshot(path=output / "export-summary.png")
        check_private_fields()
        reopen()

        exports = [call for call in calls if call.get("act") in {"emailTxt", "emailCredentialsTxt", "emailCleanup"}]
        if errors or exports != [
            dict(act="emailTxt", confirm="export-real-emails", key=email_key),
            dict(act="emailCredentialsTxt", confirm="export-account-credentials", key=rejected_credentials_key),
            dict(act="emailCredentialsTxt", confirm="export-account-credentials", key=credentials_key),
        ]:
            raise AssertionError("Unexpected browser event")
        page.locator("#modal [data-act='close']").first.click()
        page.locator("[data-act='runtimeStatus']").first.click()
        page.wait_for_function("() => document.getElementById('runtimeRefresh') && !document.getElementById('runtimeRefresh').disabled")
        health = page.locator("#runtimeStatus").inner_text()
        if EXPECTED_APP_VERSION not in page.locator("#modal").inner_text() or "可用" not in health or "已连接" not in health:
            raise AssertionError("The runtime status panel did not display verified readiness")
        page.screenshot(path=output / "runtime-status.png")
        page.locator("#modal [data-act='close']").first.click()
        check_reauth_browser(page, output, expect)
        login_calls = [call for call in calls if call.get("act") in {"reauthImport", "reauthPreview", "reauthClear", "reauthStart"}]
        expected_login_calls = [
            dict(act="reauthImport", text=LOGIN_LIST, persist=False, confirm="import-login-accounts"),
            dict(act="reauthPreview", mode="all"),
            dict(act="reauthClear", confirm="clear-login-accounts"),
        ]
        if errors or login_calls != expected_login_calls:
            raise AssertionError("Unexpected browser login preparation request")
        browser.close()
    print("Verified packaged browser tag union, domain selection, consent, private previews, both TXT formats and dialog reset.")
    print("Verified packaged login list import, anonymous preview, reopen and confirmed clear.")


def verify_gui(delivered, profile, env, allow_write, tag_emails=False, ui_output=None, real_native=False):
    """Capture the actual browser-open request, then read the isolated live panel."""
    address = profile / "local-session.txt"
    address.unlink(missing_ok=True)
    command = [f'"{Path(sys.executable).as_posix()}"', f'"{Path(__file__).resolve().as_posix()}"',
               "--capture-browser", f'"{address.as_posix()}"', '"%s"']
    child_env = dict(env, BROWSER=" ".join(command), COCKPIT_REVIEW_ALLOW_WRITE="1")
    args = [delivered, "--allow-write"] if allow_write else [delivered]
    if tag_emails:
        args.append("--tag-emails")
        fixture = invocations = None
        if not real_native:
            backend, fixture, invocations = credential_fixture(profile)
            child_env["COCKPIT_REVIEW_BACKEND"] = str(backend)
    vault = profile / ".cockpit_tools"
    original_vault = {str(p.relative_to(vault)): p.read_bytes() for p in vault.rglob("*") if p.is_file()}
    process = subprocess.Popen(args, env=child_env, cwd=profile)
    try:
        deadline = time.monotonic() + 45
        while not address.is_file() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        if not address.is_file():
            raise RuntimeError("The GUI did not request a local panel URL")
        url = urlsplit(address.read_text(encoding="utf-8"))
        if url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port or not url.fragment:
            raise ValueError("Expected loopback browser launch")
        connection = http.client.HTTPConnection(url.hostname, url.port, timeout=10)
        try:
            connection.request("GET", url.path + ("?" + url.query if url.query else ""))
            page = connection.getresponse()
            if page.status != 200 or b"<html" not in page.read().lower():
                raise ValueError("Missing live panel HTML")
            headers = {"Content-Type": "application/json", "X-Panel": url.fragment, "Origin": "http://" + url.netloc}
            connection.request("POST", "/api", '{"act":"load"}', headers)
            response = connection.getresponse()
            state = json.loads(response.read())
            if response.status != 200 or state["writesEnabled"] is not allow_write:
                raise ValueError("Live panel did not honor the explicit write permission")
            if state.get("openTagEmails") is not tag_emails:
                raise ValueError("Unexpected email dialog startup mode")
            if state.get("appVersion") != EXPECTED_APP_VERSION:
                raise ValueError("Missing release version")
            # A second launcher must exit after reopening the existing same-mode
            # server. It must not create another interpreter or change consent.
            address.unlink()
            duplicate = subprocess.Popen(args, env=child_env, cwd=profile)
            try:
                duplicate.wait(timeout=30)
                if duplicate.returncode or not address.is_file():
                    raise ValueError("Repeated launch did not reuse the existing panel")
                reused = urlsplit(address.read_text(encoding="utf-8"))
                if (reused.netloc, reused.fragment) != (url.netloc, url.fragment):
                    raise ValueError("Repeated launch created a separate session")
            finally:
                stop_test_process(duplicate)
            connection.request("POST", "/api", '{"act":"enableWrite"}', headers)
            no_confirmation = connection.getresponse()
            no_confirmation.read()
            if no_confirmation.status != 400:
                raise ValueError("Write mode opened without explicit confirmation")
            if allow_write:
                check_combined_cleanup(connection, headers)
            if not allow_write and not tag_emails:
                address.unlink()
                connection.request("POST", "/api", json.dumps(dict(
                    act="enableWrite", confirm="open-write-session")), headers)
                opened = connection.getresponse()
                launch = json.loads(opened.read())
                if opened.status != 200 or launch.get("status") != "launched" or type(launch.get("pid")) is not int:
                    raise ValueError("Confirmed write-mode launcher did not start")
                try:
                    deadline = time.monotonic() + 30
                    while not address.is_file() and time.monotonic() < deadline:
                        time.sleep(0.1)
                    if not address.is_file():
                        raise ValueError("Confirmed write-mode launcher did not open a browser session")
                    write_url = urlsplit(address.read_text(encoding="utf-8"))
                    if write_url.netloc == url.netloc or write_url.fragment == url.fragment:
                        raise ValueError("Read-only session was silently promoted to write mode")
                    writer = http.client.HTTPConnection(write_url.hostname, write_url.port, timeout=10)
                    try:
                        writer.request("POST", "/api", '{"act":"load"}', {
                            "Content-Type": "application/json", "X-Panel": write_url.fragment,
                            "Origin": "http://" + write_url.netloc})
                        response = writer.getresponse()
                        if response.status != 200 or json.loads(response.read()).get("writesEnabled") is not True:
                            raise ValueError("Confirmed write-mode session remained read-only")
                    finally:
                        writer.close()
                    connection.request("POST", "/api", '{"act":"load"}', headers)
                    response = connection.getresponse()
                    if json.loads(response.read()).get("writesEnabled") is not False:
                        raise ValueError("Original read-only session changed permission")
                finally:
                    subprocess.run(["taskkill", "/PID", str(launch["pid"]), "/T", "/F"], check=True,
                                   stdout=subprocess.DEVNULL, timeout=20)
            if tag_emails:
                if real_native:
                    connection.request("POST", "/api", '{"act":"runtimeStatus"}', headers)
                    response = connection.getresponse()
                    health = json.loads(response.read())
                    if response.status != 200 or health != dict(appVersion=EXPECTED_APP_VERSION, cli=dict(state="connected"), adapter=dict(state="ready", version="0.5.1")):
                        raise ValueError("The actual bundled adapter or doctor failed readiness")
                check_email_api(connection, headers, fixture, invocations, profile / "synthetic.json")
                if not real_native:
                    check_multidomain_email_api(connection, headers, profile / "synthetic.json", url, ui_output)
                elif ui_output is not None:
                    check_email_browser(url, ui_output)
                check_no_saved_credentials(profile)
        finally:
            connection.close()
    finally:
        # Stop only this smoke test's dedicated GUI process and its embedded interpreter.
        stop_test_process(process)
    if {str(p.relative_to(vault)): p.read_bytes() for p in vault.rglob("*") if p.is_file()} != original_vault:
        raise ValueError("The read-only export changed the synthetic account store")


def verify(executable, ui_output=None, fixture_writer=None):
    binary = executable.read_bytes()
    pe = struct.unpack_from("<I", binary, 0x3C)[0]
    if (binary[pe:pe+4] != b"PE\0\0" or struct.unpack_from("<H", binary, pe+4)[0] != 0x8664
            or struct.unpack_from("<H", binary, pe+24+68)[0] != 2):
        raise ValueError("Expected a Windows x64 GUI executable")
    digest = hashlib.sha256(binary).hexdigest()
    expected = executable.with_name("SHA256SUMS.txt").read_text(encoding="ascii").strip()
    if expected != f"{digest}  {executable.name}":
        raise ValueError("Release checksum differs from executable")
    with tempfile.TemporaryDirectory(prefix="cockpit-exe-smoke-") as directory:
        root = Path(directory)
        delivered = root / "评估 工具.exe"
        shutil.copyfile(executable, delivered)
        profile = root / "synthetic-profile"
        if fixture_writer:
            subprocess.run([fixture_writer, "prepare", profile], check=True, capture_output=True, timeout=30)
            # The test-only writer must never replace an existing profile.
            duplicate = subprocess.run([fixture_writer, "prepare", profile], capture_output=True, timeout=30)
            if duplicate.returncode == 0:
                raise ValueError("Synthetic fixture writer accepted an existing profile")
        else:
            profile.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("COCKPIT")}
        env.update({k: str(profile) for k in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "TMP", "TEMP")})
        # The isolated process can only use this synthetic CLI, never the installed profile.
        fake_cli = profile / "roster.cmd"
        fake_cli.write_bytes(b'@echo off\r\nif "%*"=="doctor --json" (echo {"connected":true,"protocolVersion":1,"targets":[]} & exit /b 0)\r\nif not "%*"=="account list codex --json" exit /b 1\r\ntype "%~dp0synthetic.json"\r\n')
        records = [dict(id=f"fixture-id-{i}", plan="API_KEY" if i == 3 else "Plus",
                        email=name + "@example.invalid",
                        tags=["示例分组"] + (["需要重新授权"] if not i else []))
                   for i, name in enumerate(["alpha", "beta", "ALPHA", "skip"])]
        if not fixture_writer:
            (profile / "synthetic.json").write_text(json.dumps(records), encoding="ascii")
        env["COCKPIT_CLI"] = str(fake_cli)

        def run(*args):
            result = subprocess.run([delivered, *args], env=env, cwd=root, timeout=120, capture_output=True)
            if result.returncode:
                reason = result.stderr.decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"{args[0]} exited with {result.returncode}: {reason}")

        run("--self-test")
        cache_root = profile / "CockpitReviewPanel" / "runtime"
        caches = [p for p in cache_root.iterdir() if re.fullmatch(r"[a-f0-9]{64}", p.name)]
        if len(caches) != 1:
            raise ValueError("Expected exactly one extracted runtime")
        if not (caches[0] / "cockpit-tag-review.exe").is_file():
            raise ValueError("Missing bundled native adapter")
        if list(caches[0].rglob("*test-fixture*")):
            raise ValueError("A test-only fixture writer was included in the delivered payload")
        verify_gui(delivered, profile, env, allow_write=False)
        verify_gui(delivered, profile, env, allow_write=True)
        verify_gui(delivered, profile, env, allow_write=False, tag_emails=True,
                   ui_output=ui_output / "multi-domain" if ui_output is not None else None)
        if fixture_writer:
            verify_gui(delivered, profile, env, allow_write=False, tag_emails=True,
                       ui_output=ui_output, real_native=True)
        stylesheet = caches[0] / "cockpit_review_panel" / "v2.css"
        original_css = stylesheet.read_bytes()
        stylesheet.write_bytes(b"/* synthetic cache-integrity probe */")
        # Relative UTF-8 path with spaces verifies Windows quoting and caller working directory.
        name = "示例 报告.html"
        run("--demo", "--output", name)
        if stylesheet.read_bytes() != original_css:
            raise ValueError("Tampered cached stylesheet was not restored")
        html = (root / name).read_text(encoding="utf-8")
        marker = "const INITIAL="
        if marker not in html or "<html" not in html.lower():
            raise ValueError("Offline HTML document or data missing")
        packet, _ = json.JSONDecoder().raw_decode(html.split(marker, 1)[1].lstrip())
        data = packet["data"]
        if (data.get("demo") is not True or data.get("privacy") != "anonymous-v2"
                or data.get("canApply") or data.get("written") or not data.get("rows")):
            raise ValueError("Offline demo data did not pass verification")
        if "fixture-" in html or "@example.invalid" in html or str(profile) in html:
            raise ValueError("Private fixture detail in exported demo")
    print("Verified x64 GUI launch, write permission, single-use TXT exports, self-test, cache repair and offline demo HTML.")
    if fixture_writer:
        print("Verified actual bundled native adapter against synthetic encrypted accounts, identity binding and unchanged store.")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--capture-browser":
        path = Path(sys.argv[2])
        temporary = path.with_suffix(".tmp")
        temporary.write_text(sys.argv[3], encoding="utf-8")
        temporary.rename(path)
        sys.exit(0)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe", required=True, type=Path)
    parser.add_argument("--ui-output", type=Path, help="Also check the GUI in an isolated Chrome browser")
    parser.add_argument("--fixture-writer", type=Path, help="Test-only native fixture binary, required for actual-adapter coverage")
    options = parser.parse_args()
    verify(options.exe.resolve(), options.ui_output, options.fixture_writer.resolve() if options.fixture_writer else None)
