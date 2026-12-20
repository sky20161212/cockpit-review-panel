"""Opt-in offline acceptance tests using the installed Google Chrome."""

from contextlib import ExitStack, contextmanager, nullcontext
import hashlib
import json
import os
import socket
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

from cockpit_review_panel import reauth


EMAIL = "fixture@example.invalid"
PASSWORD = "synthetic-browser-password"
TOTP_SEED = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
CALLBACK_CODE = "fake-authorization-code"
UNTRUSTED_URL = "https://auth.openai.com.invalid/credential-form"
ACCOUNT = reauth.Credential(EMAIL, PASSWORD, TOTP_SEED)


def form(title, action, fields, button="Continue"):
    return (
        f'<!doctype html><title>{title}</title><h1>{title}</h1>'
        f'<form method="post" action="{action}">{fields}'
        f'<button type="submit">{button}</button></form>'
        '<script>window.inputEvents = 0; document.addEventListener("input", () => window.inputEvents++);</script>'
    )


def navigate(url, delay=0):
    target = json.dumps(url)
    return (
        '<!doctype html><title>Continuing</title>'
        f'<script>addEventListener("load", () => setTimeout(() => location.assign({target}), {delay}));</script>'
    )


@unittest.skipUnless(os.environ.get("COCKPIT_TEST_BROWSER") == "1", "Set COCKPIT_TEST_BROWSER=1 to run Chrome")
class ReauthBrowserTests(unittest.TestCase):
    def setUp(self):
        self.pages = []
        self.steps = []
        self.submissions = []
        self.callbacks = []
        self.authorization = {}
        self.cancel = threading.Event()
        self.exchange = Mock(side_effect=AssertionError("Unexpected token exchange"))

    @contextmanager
    def offline_chrome(self, scenario):
        try:
            from playwright.sync_api import Error, sync_playwright
        except ImportError:
            self.skipTest("Playwright is unavailable")

        real_callback = reauth.Callback
        with ExitStack() as stack:
            playwright = stack.enter_context(sync_playwright())
            # Reserve a loopback port without a listener so unmatched traffic fails closed.
            blocked_proxy = stack.enter_context(socket.socket())
            blocked_proxy.bind(("127.0.0.1", 0))
            proxy_port = blocked_proxy.getsockname()[1]
            try:
                browser = playwright.chromium.launch(
                    channel="chrome",
                    headless=True,
                    timeout=15000,
                    proxy={"server": f"http://127.0.0.1:{proxy_port}", "bypass": "localhost,127.0.0.1"},
                    args=[
                        "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost",
                        "--disable-background-networking",
                        "--disable-quic",
                    ],
                )
            except Error as error:
                message = str(error).lower()
                if "distribution 'chrome' is not found" in message or "executable doesn't exist" in message:
                    self.skipTest("Google Chrome is unavailable")
                raise

            def intercept(route):
                request = route.request
                url = urlsplit(request.url)
                base_url = url._replace(query="", fragment="").geturl()
                if request.method == "POST":
                    self.submissions.append((url.path, parse_qs(request.post_data or "")))
                if base_url == reauth.REDIRECT:
                    self.callbacks.append(parse_qs(url.query))
                    route.continue_()
                elif base_url == UNTRUSTED_URL and scenario in {"untrusted", "switch-on-email"}:
                    route.fulfill(content_type="text/html", body=form(
                        "Untrusted sign-in", "/credential-form",
                        '<input name="email" type="email"><input name="password" type="password">'
                        '<input name="code" autocomplete="one-time-code">',
                    ))
                elif f"{url.scheme}://{url.netloc}" == reauth.AUTH_ORIGIN:
                    route.fulfill(content_type="text/html", body=self.auth_page(scenario, url))
                else:
                    route.abort("blockedbyclient")

            real_new_context = browser.new_context

            def new_context(**kwargs):
                context = real_new_context(service_workers="block", **kwargs)
                context.route("**/*", intercept)
                context.on("page", self.pages.append)
                return context

            def make_callback(state):
                callback = real_callback(state, port=0)
                port = callback.server.server_port
                stack.enter_context(patch.object(reauth, "REDIRECT", f"http://localhost:{port}/auth/callback"))
                return callback

            fake_launcher = SimpleNamespace(launch=Mock(return_value=browser))
            fake_playwright = SimpleNamespace(chromium=fake_launcher)
            stack.callback(browser.close)
            stack.enter_context(patch.object(browser, "new_context", side_effect=new_context))
            stack.enter_context(patch("playwright.sync_api.sync_playwright", return_value=nullcontext(fake_playwright)))
            stack.enter_context(patch.object(reauth, "Callback", side_effect=make_callback))
            stack.enter_context(patch.object(reauth, "exchange", self.exchange))
            yield

    def auth_page(self, scenario, url):
        if url.path == "/oauth/authorize":
            self.authorization = parse_qs(url.query)
            if scenario == "untrusted":
                return navigate(UNTRUSTED_URL, delay=150)
            if scenario == "sms":
                return form("Enter the SMS code", "/sms", '<input name="code" autocomplete="one-time-code"><a href="/otp">Use authenticator instead</a>')
            return form("Email address", "/password", '<input name="email" type="email">')
        if url.path == "/password":
            return form("Password", "/otp", '<input name="password" type="password">')
        if url.path == "/otp":
            return form("Enter your authenticator code", "/consent", '<input name="code" autocomplete="one-time-code">')
        if url.path == "/consent":
            return form("Allow account access", "/approved", "", button="Allow")
        if url.path == "/approved":
            callback = self.authorization["redirect_uri"][0]
            query = urlencode({"state": self.authorization["state"][0], "code": CALLBACK_CODE})
            return navigate(f"{callback}?{query}")
        return "<!doctype html><title>Unexpected request</title>"

    def progress(self, step, needs_human):
        self.steps.append((step, needs_human))

    def test_email_password_authenticator_consent_and_callback(self):
        claims = reauth.b64url(json.dumps({
            "email": EMAIL, "https://api.openai.com/auth": {"chatgpt_account_id": "fixture-id"},
        }).encode())
        response = {
            "id_token": f"synthetic.{claims}.signature",
            "access_token": "synthetic-access-token",
            "refresh_token": "synthetic-refresh-token",
        }
        self.exchange.side_effect = lambda code, verifier, email: reauth.token_document(response, email)
        actual_totp = reauth.totp_code
        with self.offline_chrome("success"), patch.object(
            reauth, "totp_code", side_effect=lambda seed: actual_totp(seed, now=55)
        ):
            document = reauth.login_account(ACCOUNT, self.cancel, self.progress, timeout=20)

        self.assertEqual(self.submissions, [
            ("/password", {"email": [EMAIL]}),
            ("/otp", {"password": [PASSWORD]}),
            ("/consent", {"code": ["287082"]}),
            ("/approved", {}),
        ])
        self.assertEqual(self.callbacks, [{"state": self.authorization["state"], "code": [CALLBACK_CODE]}])
        self.exchange.assert_called_once()
        code, verifier, email = self.exchange.call_args.args
        self.assertEqual((code, email), (CALLBACK_CODE, EMAIL))
        challenge = reauth.b64url(hashlib.sha256(verifier.encode("ascii")).digest())
        self.assertEqual(self.authorization["code_challenge"], [challenge])
        self.assertEqual(self.authorization["code_challenge_method"], ["S256"])
        self.assertEqual(document["tokens"]["account_id"], "fixture-id")
        for step in ("email", "password", "totp", "exchanging"):
            self.assertIn((step, False), self.steps)

    def assert_manual_cancel(self, scenario, expected_url, blank_input_count):
        observed = []

        def stop_after_manual(step, needs_human):
            self.progress(step, needs_human)
            page = self.pages[-1]
            if scenario == "switch-on-email" and step == "email":
                page.goto(UNTRUSTED_URL, wait_until="domcontentloaded")
            if step == "manual" and needs_human and page.url.startswith(expected_url):
                observed.append(page.evaluate(
                    "() => ({ values: Array.from(document.querySelectorAll('input'), i => i.value), "
                    "inputEvents: window.inputEvents })"
                ))
                self.cancel.set()

        with self.offline_chrome(scenario), self.assertRaises(reauth.ReauthError) as raised:
            reauth.login_account(ACCOUNT, self.cancel, stop_after_manual, timeout=10)

        self.assertEqual(raised.exception.code, "cancelled")
        self.assertIn(("manual", True), self.steps)
        self.assertEqual(observed, [{"values": [""] * blank_input_count, "inputEvents": 0}])
        self.assertEqual(self.submissions, [])
        self.assertEqual(self.callbacks, [])
        self.exchange.assert_not_called()

    def test_sms_waits_for_user_and_cancels_without_filling(self):
        self.assert_manual_cancel("sms", reauth.AUTH_ORIGIN + "/oauth/authorize?", 1)

    def test_untrusted_origin_receives_no_credentials(self):
        self.assert_manual_cancel("untrusted", UNTRUSTED_URL, 3)

    def test_changing_origin_between_field_lookup_and_fill_receives_no_credentials(self):
        self.assert_manual_cancel("switch-on-email", UNTRUSTED_URL, 3)
        self.assertIn(("email", False), self.steps)


if __name__ == "__main__":
    unittest.main()
