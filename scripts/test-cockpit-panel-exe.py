"""Verify a packaged Cockpit EXE using a clean profile and a synthetic offline report.

Usage: python scripts/test-cockpit-panel-exe.py --exe dist/cockpit-review-panel-windows-x64.exe
Add --ui-output DIR for an optional local Chrome / Playwright download test.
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
FIXTURE_PASSWORD = "synthetic-password-密码"
FIXTURE_TWO_FACTOR = "SYNTHETICFACTOR"
EXPECTED_CREDENTIALS = (
    f"alpha@example.invalid----{FIXTURE_PASSWORD}----{FIXTURE_TWO_FACTOR}\r\n"
    "beta@example.invalid--------\r\n"
).encode("utf-8")
PRIVATE_FIXTURE_FIELDS = (b"@example.invalid", b"fixture-id", b"synthetic-password-", FIXTURE_TWO_FACTOR.encode("ascii"))


def check_email_api(connection, headers, fixture, invocations):
    def post(**request):
        connection.request("POST", "/api", json.dumps(request), headers)
        response = connection.getresponse()
        return response.status, response.headers, response.read()

    def preview_key():
        status, _, raw = post(act="emailTags", confirm="list-local-tags")
        if status != 200 or any(field in raw for field in PRIVATE_FIXTURE_FIELDS):
            raise ValueError("Tag preview failed or exposed a private field")
        item = next(row for row in json.loads(raw)["items"] if row["label"] == "示例分组")
        if (item["members"], item["emails"], item["duplicates"], item["apiKeys"]) != (4, 2, 1, 1):
            raise ValueError("Unexpected tag statistics")
        return item["key"]

    def require_rejected(request):
        status, response_headers, raw = post(**request)
        if (status != 400 or response_headers.get("Content-Disposition")
                or any(field in raw for field in PRIVATE_FIXTURE_FIELDS)):
            raise ValueError("A rejected export returned an attachment or private fields")

    request = dict(act="emailTxt", confirm="export-real-emails", key=preview_key())
    status, response_headers, txt = post(**request)
    if status != 200 or response_headers.get("Content-Type") != "text/plain; charset=utf-8" or txt != EXPECTED_TXT:
        raise ValueError("Incorrect packaged TXT")
    require_rejected(request)

    request = dict(act="emailCredentialsTxt", key=preview_key())
    require_rejected(request)
    require_rejected(dict(request, confirm="export-real-emails"))
    if invocations.exists():
        raise ValueError("Backend was called before credential export confirmation")

    request["confirm"] = "export-account-credentials"
    status, response_headers, txt = post(**request)
    if (status != 200 or txt != EXPECTED_CREDENTIALS
            or response_headers.get("Content-Type") != "text/plain; charset=utf-8"
            or response_headers.get("Content-Disposition") != 'attachment; filename="cockpit-accounts.txt"'
            or response_headers.get("Cache-Control") != "no-store, private"
            or response_headers.get("X-Cockpit-Missing-Password") != "1"
            or response_headers.get("X-Cockpit-Missing-2FA") != "1"):
        raise ValueError("Incorrect packaged credential TXT or download headers")
    require_rejected(request)
    require_rejected(dict(request, act="emailTxt", confirm="export-real-emails"))
    if invocations.read_text(encoding="ascii").splitlines() != ["export-credentials"]:
        raise ValueError("Expected exactly one backend call for the confirmed export")

    request["key"] = preview_key()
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


def credential_fixture(profile):
    backend = profile / "backend.cmd"
    backend.write_bytes(
        b'@echo off\r\n'
        b'>>"%~dp0backend-calls.txt" echo export-credentials\r\n'
        b'if not "%*"=="export-credentials --confirm-sensitive-export" exit /b 1\r\n'
        b'type "%~dp0synthetic-credentials.json"\r\n'
    )
    fixture = profile / "synthetic-credentials.json"
    rows = [
        dict(id=f"fixture-id-{i}", email=name + "@example.invalid",
             account_password=FIXTURE_PASSWORD if i != 1 else None,
             two_factor_secret=FIXTURE_TWO_FACTOR if i != 1 else None)
        for i, name in enumerate(("alpha", "beta", "ALPHA"))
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


def check_email_browser(url, output):
    from playwright.sync_api import sync_playwright

    output.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page(accept_downloads=True, viewport={"width": 1366, "height": 860})
        page.set_default_timeout(10000)
        errors, calls = [], []
        page.on("pageerror", lambda error: errors.append(type(error).__name__))

        def intercept(route):
            if urlsplit(route.request.url).netloc != url.netloc:
                route.abort()
                return
            if route.request.method == "POST":
                calls.append(route.request.post_data_json)
            route.continue_()

        def preview():
            page.locator("#emailListButton").click()
            page.locator("#emailTag").select_option(label="示例分组")

        def check_private_fields():
            body = page.locator("body").inner_text().encode("utf-8")
            if any(field in body for field in PRIVATE_FIXTURE_FIELDS):
                raise AssertionError("The browser displayed a private preview field")

        def download(filename, expected):
            with page.expect_download() as event:
                page.locator("#emailDownload").click()
            if event.value.suggested_filename != filename or event.value.path().read_bytes() != expected:
                raise AssertionError("Incorrect browser download filename or contents")
            page.locator("#modal").wait_for(state="hidden")

        def reopen():
            page.locator("[data-act='tagEmails']").click()
            if (page.locator("#emailPicker").is_visible() or page.locator("#emailConsent").is_checked()
                    or page.locator("#emailFormat").input_value() != "emails"):
                raise AssertionError("Consent, mode or custom labels survived closing the dialog")

        page.route("**/*", intercept)
        page.goto(url.geturl())
        page.locator("#emailListButton").wait_for()
        if any(call.get("act") == "emailTags" for call in calls) or not page.locator("#emailDownload").is_disabled():
            raise AssertionError("Dashboard loaded tags or enabled download too early")
        preview()
        check_private_fields()
        if not page.locator("#emailDownload").is_disabled() or page.locator("#emailFormat").input_value() != "emails":
            raise AssertionError("The default email mode failed to require confirmation")
        page.locator("#emailTag").select_option(label="需要重新授权")
        if page.locator("#emailCleanupSection").is_visible():
            raise AssertionError("Read-only session offered a write")
        page.locator("#emailTag").select_option(label="示例分组")
        page.locator("#emailConsent").check()
        page.screenshot(path=output / "tag-emails.png")
        download("cockpit-emails.txt", EXPECTED_TXT)
        reopen()
        preview()

        for mode in ("credentials", "emails", "credentials"):
            page.locator("#emailConsent").check()
            page.locator("#emailFormat").select_option(mode)
            if page.locator("#emailConsent").is_checked() or not page.locator("#emailDownload").is_disabled():
                raise AssertionError("Changing the export format did not clear consent")
        check_private_fields()
        page.locator("#emailConsent").check()
        page.screenshot(path=output / "tag-credentials.png")
        download("cockpit-accounts.txt", EXPECTED_CREDENTIALS)
        check_private_fields()
        reopen()

        exports = [(call.get("act"), call.get("confirm")) for call in calls
                   if call.get("act") in {"emailTxt", "emailCredentialsTxt", "emailCleanup"}]
        if errors or exports != [("emailTxt", "export-real-emails"),
                                 ("emailCredentialsTxt", "export-account-credentials")]:
            raise AssertionError("Unexpected browser event")
        browser.close()
    print("Verified packaged browser consent, private previews, both TXT formats and dialog reset.")


def verify_gui(delivered, profile, env, allow_write, tag_emails=False, ui_output=None):
    """Capture the actual browser-open request, then read the isolated live panel."""
    address = profile / "local-session.txt"
    address.unlink(missing_ok=True)
    command = [f'"{Path(sys.executable).as_posix()}"', f'"{Path(__file__).resolve().as_posix()}"',
               "--capture-browser", f'"{address.as_posix()}"', '"%s"']
    child_env = dict(env, BROWSER=" ".join(command), COCKPIT_REVIEW_ALLOW_WRITE="1")
    args = [delivered, "--allow-write"] if allow_write else [delivered]
    if tag_emails:
        args.append("--tag-emails")
        backend, fixture, invocations = credential_fixture(profile)
        child_env["COCKPIT_REVIEW_BACKEND"] = str(backend)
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
            connection.request("GET", "/")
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
            if tag_emails:
                check_email_api(connection, headers, fixture, invocations)
                if ui_output is not None:
                    check_email_browser(url, ui_output)
                    if invocations.read_text(encoding="ascii").splitlines() != ["export-credentials"] * 3:
                        raise ValueError("Expected one backend call for the confirmed browser export")
                check_no_saved_credentials(profile)
        finally:
            connection.close()
    finally:
        # Stop only this smoke test's dedicated GUI process and its embedded interpreter.
        if process.poll() is None:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], check=True,
                           stdout=subprocess.DEVNULL, timeout=20)
        process.wait(timeout=20)


def verify(executable, ui_output=None):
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
        profile.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("COCKPIT")}
        env.update({k: str(profile) for k in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME", "TMP", "TEMP")})
        # The isolated process can only use this synthetic CLI, never the installed profile.
        fake_cli = profile / "roster.cmd"
        fake_cli.write_bytes(b'@echo off\r\nif not "%*"=="account list codex --json" exit /b 1\r\ntype "%~dp0synthetic.json"\r\n')
        records = [dict(id=f"fixture-id-{i}", plan="API_KEY" if i == 3 else "Plus",
                        email=name + "@example.invalid",
                        tags=["示例分组"] + (["需要重新授权"] if not i else []))
                   for i, name in enumerate(["alpha", "beta", "ALPHA", "skip"])]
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
        verify_gui(delivered, profile, env, allow_write=False)
        verify_gui(delivered, profile, env, allow_write=True)
        verify_gui(delivered, profile, env, allow_write=False, tag_emails=True, ui_output=ui_output)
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
    options = parser.parse_args()
    verify(options.exe.resolve(), options.ui_output)
