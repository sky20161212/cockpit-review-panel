"""User-initiated local login jobs. Secrets never enter panel/history responses.

Only the explicit download method returns OAuth credentials. Browser automation
uses a fresh system-browser context and leaves challenges to the account owner.
"""

import base64
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import struct
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

AUTH_ORIGIN = "https://auth.openai.com"
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
PORT = 1455
REDIRECT = f"http://127.0.0.1:{PORT}/auth/callback"
MAX_TEXT = 200_000
MAX_ACCOUNTS = 2000
VAULT_HEADER = b"CPLOGIN1\x00"
DPAPI_HEADER = b"CPRV2\x00"
MESSAGES = {
    "invalid_input": "账号清单格式不正确，请核对格式与行数。",
    "credential_conflict": "清单中同一邮箱的登录资料不一致，请先处理重复行。",
    "empty_accounts": "尚未导入账号清单，或当前范围没有可登录的账号。",
    "busy": "登录任务正在运行，请等待完成或取消。",
    "preview_expired": "登录预览已失效，请重新预览。",
    "selection_changed": "账号范围已变化，请重新预览。",
    "port_busy": "本机 1455 端口被占用，请关闭 Cockpit 添加账号窗口后重试。",
    "browser_missing": "无法启动系统 Chrome 或 Edge，请确认至少安装了一个浏览器。",
    "dependency_missing": "缺少浏览器自动化组件，请更新到完整安装包。",
    "login_timeout": "登录等待超时，可重新预览后再次登录。",
    "oauth_failed": "本次授权未完成，请在浏览器核对登录状态后重试。",
    "identity_mismatch": "登录返回的邮箱与清单不一致，本次凭证未导出。",
    "vault_invalid": "本机保存的登录资料无法读取，请清除后重新导入。",
    "no_results": "本次没有可下载的成功授权。",
    "cancelled": "已取消本次登录。",
}


class ReauthError(Exception):
    def __init__(self, code):
        self.code = code if code in MESSAGES else "oauth_failed"
        super().__init__(MESSAGES[self.code])


@dataclass(frozen=True, repr=False)
class Credential:
    email: str
    password: str = ""
    totp: str = ""


def email_key(value):
    if not isinstance(value, str):
        raise ReauthError("invalid_input")
    value = value.strip()
    if (len(value) > 254 or not re.fullmatch(r"[^\s@,;|<>\x00-\x1f]+@[^\s@,;|<>\x00-\x1f]+\.[^\s@,;|<>\x00-\x1f]+", value)):
        raise ReauthError("invalid_input")
    return value.casefold()


def parse_accounts(text):
    if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_TEXT:
        raise ReauthError("invalid_input")
    accounts = {}
    for line in text.lstrip("\ufeff").splitlines():
        if not line.strip() or line.lstrip().startswith(("#", "//")):
            continue
        if "\x00" in line or len(line) > 8192:
            raise ReauthError("invalid_input")
        # Choose the first field separator, not punctuation inside a password.
        separators = [(line.find(s), s) for s in ("----", "\t", "|", ",") if s in line]
        delimiter = min(separators)[1] if separators else ","
        if delimiter == "----":
            parts = line.split("----")
        elif delimiter == "\t":
            parts = line.split("\t")
        elif delimiter == "|":
            parts = line.split("|")
        else:
            try:
                parts = next(csv.reader([line], strict=True))
            except (csv.Error, StopIteration):
                raise ReauthError("invalid_input") from None
        if parts[0].strip().casefold() in {"email", "邮箱", "account"}:
            continue
        if not 1 <= len(parts) <= 3:
            raise ReauthError("invalid_input")
        parts += [""] * (3 - len(parts))
        email = email_key(parts[0])
        password, totp = parts[1], parts[2].strip()
        if any(ord(c) < 32 or ord(c) == 127 for c in password + totp):
            raise ReauthError("invalid_input")
        if totp.casefold() in {"none", "null", "无", "-", "n/a"}:
            totp = ""
        if len(password) > 4096 or len(totp) > 4096:
            raise ReauthError("invalid_input")
        if totp:
            totp_config(totp)
        item = Credential(email, password, totp)
        if email in accounts and accounts[email] != item:
            raise ReauthError("credential_conflict")
        accounts[email] = item
        if len(accounts) > MAX_ACCOUNTS:
            raise ReauthError("invalid_input")
    if not accounts:
        raise ReauthError("empty_accounts")
    return accounts


def totp_config(value):
    secret, digits, period, algorithm = value, 6, 30, "SHA1"
    try:
        if value.lower().startswith("otpauth://"):
            parsed = urllib.parse.urlsplit(value)
            if parsed.netloc.lower() != "totp":
                raise ValueError()
            query = urllib.parse.parse_qs(parsed.query, strict_parsing=True)
            if any(len(v) != 1 for v in query.values()):
                raise ValueError()
            secret = query.get("secret", [""])[0]
            digits = int(query.get("digits", ["6"])[0])
            period = int(query.get("period", ["30"])[0])
            algorithm = query.get("algorithm", ["SHA1"])[0].upper()
        secret = re.sub(r"\s+", "", secret).upper().rstrip("=")
        if not re.fullmatch(r"[A-Z2-7]{16,256}", secret):
            raise ValueError()
        if digits not in (6, 8) or not 15 <= period <= 120 or algorithm not in ("SHA1", "SHA256", "SHA512"):
            raise ValueError()
        raw = base64.b32decode(secret + "=" * (-len(secret) % 8))
        return raw, digits, period, algorithm
    except (ValueError, TypeError):
        raise ReauthError("invalid_input") from None


def totp_code(value, now=None):
    key, digits, period, algorithm = totp_config(value)
    now = time.time() if now is None else now
    digest = hmac.new(key, struct.pack(">Q", int(now // period)), getattr(hashlib, algorithm.lower())).digest()
    offset = digest[-1] & 15
    number = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7fffffff) % 10 ** digits
    return str(number).zfill(digits), period - int(now) % period


def b64url(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def authorize_url(state, verifier):
    return AUTH_ORIGIN + "/oauth/authorize?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": CLIENT_ID, "redirect_uri": REDIRECT,
        "scope": "openid profile email offline_access", "state": state,
        "code_challenge": b64url(hashlib.sha256(verifier.encode("ascii")).digest()),
        "code_challenge_method": "S256", "id_token_add_organizations": "true",
        "codex_cli_simplified_flow": "true",
    })


class Callback:
    """Accept only one matching callback; unrelated requests never end a job."""
    def __init__(self, state, port=PORT):
        self.state, self.code, self.error = state, None, False
        self.event = threading.Event()
        self.transition = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                try:
                    parsed = urllib.parse.urlsplit(self.path)
                    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                    valid = (len(self.path) <= 16384 and parsed.path == "/auth/callback"
                             and self.headers.get("Host") in {f"localhost:{owner.server.server_port}",
                                                                            f"127.0.0.1:{owner.server.server_port}"}
                             and len(query.get("state", [])) == 1
                             and secrets.compare_digest(query["state"][0].encode("utf-8"), owner.state.encode("utf-8")))
                    code = query.get("code", [])
                    err = query.get("error", [])
                    with owner.transition:
                        valid = valid and not owner.event.is_set()
                        if valid and len(code) == 1 and 0 < len(code[0]) <= 8192 and not err:
                            owner.code = code[0]
                            owner.event.set()
                        elif valid and len(err) == 1 and not code:
                            owner.error = True
                            owner.event.set()
                        else:
                            valid = False
                    body = ("Authorization received. Return to the account review panel."
                            if valid else "This callback does not match an active login.").encode()
                    self.send_response(200 if valid else 400)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.end_headers()
                    self.wfile.write(body)
                except (OSError, ValueError):
                    pass

        try:
            self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            self.server.daemon_threads = True
        except OSError:
            raise ReauthError("port_busy") from None
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .1}, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


def claims(token):
    """Project identity from the HTTPS token response; not an offline JWT verifier."""
    try:
        part = token.split(".")[1]
        if len(part) > 100_000:
            raise ValueError()
        value = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return value if isinstance(value, dict) else {}
    except (ValueError, IndexError, TypeError):
        return {}


def token_document(response, expected_email):
    if not isinstance(response, dict):
        raise ReauthError("oauth_failed")
    tokens = {}
    for key in ("id_token", "access_token", "refresh_token"):
        value = response.get(key)
        if not isinstance(value, str) or not value or len(value) > 150_000:
            raise ReauthError("oauth_failed")
        tokens[key] = value
    identity = claims(tokens["id_token"])
    try:
        actual = email_key(identity.get("email"))
    except ReauthError:
        raise ReauthError("identity_mismatch") from None
    if actual != expected_email.casefold():
        raise ReauthError("identity_mismatch")
    auth = identity.get("https://api.openai.com/auth") or claims(tokens["access_token"]).get("https://api.openai.com/auth")
    account_id = auth.get("chatgpt_account_id") if isinstance(auth, dict) else None
    if not isinstance(account_id, str) or not account_id or len(account_id) > 512:
        raise ReauthError("oauth_failed")
    tokens["account_id"] = account_id
    return {"OPENAI_API_KEY": None, "tokens": tokens, "type": "codex",
            "last_refresh": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def exchange(code, verifier, email):
    data = urllib.parse.urlencode({"grant_type": "authorization_code", "code": code,
                                 "client_id": CLIENT_ID, "redirect_uri": REDIRECT,
                                 "code_verifier": verifier}).encode("ascii")
    request = urllib.request.Request(AUTH_ORIGIN + "/oauth/token", data=data,
                                     headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
            raw = response.read(600_001)
        if len(raw) > 600_000:
            raise ReauthError("oauth_failed")
        return token_document(json.loads(raw), email)
    except ReauthError:
        raise
    except Exception:
        raise ReauthError("oauth_failed") from None


def trusted_login_page(url):
    try:
        parsed = urllib.parse.urlsplit(url)
        return (parsed.scheme == "https" and parsed.hostname in {"auth.openai.com", "auth0.openai.com"}
                and parsed.port in (None, 443) and parsed.username is None and parsed.password is None)
    except ValueError:
        return False


def first_visible(page, selectors):
    for selector in selectors:
        try:
            loc = page.locator(selector).first
            if loc.count() and loc.is_visible():
                return loc
        except Exception:
            # A redirect may destroy the DOM between two selector reads.
            continue
    return None


def page_value(action, fallback):
    try:
        return action()
    except Exception:
        return fallback


def attempt(action):
    try:
        action()
        return True
    except Exception:
        return False


def trusted_fill(locator, value):
    """Bind the write and origin check to one document and one JS task.

    A locator can retarget after navigation. Its element handle cannot: a
    navigation destroys that execution context before any write can happen.
    """
    try:
        handle = locator.element_handle(timeout=2000)
        if handle is None:
            return False
        if not trusted_login_page(handle.evaluate("element => element.ownerDocument.URL")):
            return False
        return handle.evaluate("""(element, value) => {
          if ((location.origin !== 'https://auth.openai.com' && location.origin !== 'https://auth0.openai.com')
              || element.ownerDocument !== document || !element.isConnected) return false;
          const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
          setter.call(element, value);
          element.dispatchEvent(new Event('input', {bubbles: true}));
          element.dispatchEvent(new Event('change', {bubbles: true}));
          return true;
        }""", value) is True
    except Exception:
        return False


def trusted_click(locator):
    try:
        handle = locator.element_handle(timeout=2000)
        return handle is not None and handle.evaluate("""element => {
          if ((location.origin !== 'https://auth.openai.com' && location.origin !== 'https://auth0.openai.com')
              || element.ownerDocument !== document || !element.isConnected) return false;
          element.click(); return true;
        }""") is True
    except Exception:
        return False


def submit(page, field=None):
    button = first_visible(page, ['button[type="submit"]', 'button:has-text("Continue")',
                                  'button:has-text("继续")', 'button:has-text("Verify")', 'button:has-text("验证")'])
    if button:
        return trusted_click(button)
    return False


def login_account(account, cancel, progress, timeout=600):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise ReauthError("dependency_missing") from None
    state, verifier = secrets.token_urlsafe(32), b64url(secrets.token_bytes(32))
    callback = Callback(state)
    try:
        with sync_playwright() as playwright:
            browser = None
            for channel in ("chrome", "msedge"):
                if cancel.is_set():
                    raise ReauthError("cancelled")
                try:
                    browser = playwright.chromium.launch(channel=channel, headless=False, timeout=20000)
                    break
                except Exception:
                    continue
            if browser is None:
                raise ReauthError("browser_missing")
            try:
                context = browser.new_context(viewport={"width": 1100, "height": 800})
                page = context.new_page()
                page.set_default_timeout(2000)
                progress("browser", False)
                page.goto(authorize_url(state, verifier), wait_until="domcontentloaded", timeout=30000)
                deadline = time.monotonic() + timeout
                email_done = password_done = consent_done = False
                otp_codes = set()
                while time.monotonic() < deadline:
                    if cancel.is_set():
                        raise ReauthError("cancelled")
                    if callback.event.is_set():
                        if callback.error or not callback.code:
                            raise ReauthError("oauth_failed")
                        progress("exchanging", False)
                        return exchange(callback.code, verifier, account.email)
                    if page.is_closed():
                        raise ReauthError("cancelled")
                    if not trusted_login_page(page.url):
                        progress("manual", True)
                        cancel.wait(.5)
                        continue
                    # Challenge widgets may remain in the DOM after completion.
                    challenge = first_visible(page, ['iframe[src*="challenges.cloudflare.com"]',
                        'iframe[src*="arkoselabs"]', 'iframe[src*="funcaptcha"]'])
                    if challenge or "just a moment" in page_value(page.title, "").lower():
                        progress("challenge", True)
                        cancel.wait(.5)
                        continue
                    email_field = first_visible(page, ['input[type="email"]', 'input[name="username"]', 'input[autocomplete="username"]'])
                    password_field = first_visible(page, ['input[type="password"]'])
                    if email_field and not email_done:
                        progress("email", False)
                        email_done = trusted_fill(email_field, account.email)
                        if not email_done:
                            cancel.wait(.4)
                            continue
                        if not password_field:
                            submit(page, email_field)
                            cancel.wait(1)
                            continue
                    if password_field and not password_done and account.password:
                        progress("password", False)
                        password_done = trusted_fill(password_field, account.password)
                        if not password_done:
                            cancel.wait(.4)
                            continue
                        submit(page, password_field)
                        cancel.wait(1)
                        continue
                    otp = first_visible(page, ['input[autocomplete="one-time-code"]', 'input[name="code"]', 'input[data-testid*="otp"]'])
                    if otp and account.totp:
                        body = page_value(lambda: page.locator("body").inner_text(timeout=2000), "").lower()
                        other_method = any(word in body for word in (
                            "sms", "text message", "check your email", "sent a code to", "短信", "邮箱", "手机验证码"
                        ))
                        authenticator = any(word in body for word in ("authenticator", "身份验证器", "身份验证应用"))
                        if authenticator and not other_method and len(otp_codes) < 2:
                            value, remaining = totp_code(account.totp)
                            if remaining > 4 and value not in otp_codes:
                                progress("totp", False)
                                if not trusted_fill(otp, value):
                                    cancel.wait(.4)
                                    continue
                                otp_codes.add(value)
                                submit(page, otp)
                                cancel.wait(2)
                                continue
                    if not consent_done and (email_done or password_done) and not page_value(lambda: page.locator("input:visible").count(), 1):
                        button = first_visible(page, ['button:has-text("Allow")', 'button:has-text("Authorize")',
                                                      'button:has-text("允许")', 'button:has-text("授权")',
                                                      'button:has-text("Continue")', 'button:has-text("继续")'])
                        if button:
                            consent_done = trusted_click(button)
                            cancel.wait(1)
                            continue
                    progress("manual", True)
                    cancel.wait(.6)
                raise ReauthError("login_timeout")
            finally:
                browser.close()
    except ReauthError:
        raise
    except Exception:
        raise ReauthError("oauth_failed") from None
    finally:
        callback.close()


def _plain_file(path):
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400 or not path.is_file():
            raise ReauthError("vault_invalid")


class Manager:
    def __init__(self, home, seal, unseal, candidate_provider, aliaser, *, runner=None):
        self.home, self.seal, self.unseal = Path(home), seal, unseal
        self.provider, self.alias = candidate_provider, aliaser
        self.runner = runner or login_account
        self.path = self.home / "login-accounts-v1.bin"
        self.lock = threading.RLock()
        self.accounts, self.preview_item, self.results = {}, None, []
        self.cancel_event = threading.Event()
        self.worker = None
        self.saved = False
        self.vault_digest = None
        self.load_error = False
        self.state = dict(busy=False, total=0, completed=0, succeeded=0, failed=0,
                          current="", step="idle", needsHuman=False, canDownload=False, rows=[])
        try:
            _plain_file(self.path)
            if self.path.exists():
                self.saved = True
                raw = self.path.read_bytes()
                if not raw.startswith(VAULT_HEADER + DPAPI_HEADER) or len(raw) > MAX_TEXT * 3:
                    raise ValueError()
                data = json.loads(self.unseal(raw[len(VAULT_HEADER):]))
                if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("text"), str):
                    raise ValueError()
                self.accounts = parse_accounts(data["text"])
                self.vault_digest = hashlib.sha256(raw).digest()
        except Exception:
            self.load_error = True

    def info(self):
        with self.lock:
            self._sync_saved()
            return dict(count=len(self.accounts), saved=self.saved, busy=self.state["busy"],
                        invalidSaved=self.load_error)

    def _idle(self):
        if self.state["busy"]:
            raise ReauthError("busy")

    def _sync_saved(self):
        # Read-only and write-enabled panel windows are separate processes.
        # Clearing/replacing the shared saved file revokes older in-memory copies.
        if self.vault_digest is None:
            return
        try:
            _plain_file(self.path)
            unchanged = (self.path.is_file() and self.path.stat().st_size <= MAX_TEXT * 3
                         and hashlib.sha256(self.path.read_bytes()).digest() == self.vault_digest)
        except (OSError, ReauthError):
            unchanged = False
        if not unchanged:
            self.cancel_event.set()
            self.accounts.clear()
            self.preview_item = None
            self.vault_digest = None
            self.saved = self.path.is_file()

    def import_accounts(self, text, persist=False):
        if type(persist) is not bool:
            raise ReauthError("invalid_input")
        parsed = parse_accounts(text)
        with self.lock:
            self._idle()
            _plain_file(self.path)
            if persist:
                self.home.mkdir(parents=True, exist_ok=True)
                payload = json.dumps({"version": 1, "text": text}, ensure_ascii=False).encode("utf-8")
                try:
                    sealed = self.seal(payload)
                    if not sealed.startswith(DPAPI_HEADER):
                        raise ValueError()
                    stored_bytes = VAULT_HEADER + sealed
                    temp = self.path.with_name(self.path.name + "." + secrets.token_hex(8) + ".tmp")
                    try:
                        with temp.open("xb") as stream:
                            stream.write(stored_bytes)
                        os.replace(temp, self.path)
                    finally:
                        if temp.exists():
                            temp.unlink()
                except Exception:
                    raise ReauthError("vault_invalid") from None
            elif self.path.exists():
                self.path.unlink()
            self.accounts, self.saved, self.load_error = parsed, persist, False
            self.vault_digest = hashlib.sha256(stored_bytes).digest() if persist else None
            self.preview_item = None
            return self.info()

    def clear_accounts(self):
        with self.lock:
            self._idle()
            _plain_file(self.path)
            if self.path.exists():
                self.path.unlink()
            self.accounts, self.saved, self.load_error, self.preview_item = {}, False, False, None
            self.vault_digest = None
            return self.info()

    def _selection(self, mode):
        if mode == "all":
            return list(self.accounts.values()), 0
        if mode != "dropped":
            raise ReauthError("invalid_input")
        candidates = self.provider()
        if not isinstance(candidates, list):
            raise ReauthError("selection_changed")
        keys = {email_key(item["email"]) for item in candidates}
        return [a for key, a in self.accounts.items() if key in keys], len(keys - self.accounts.keys())

    def preview(self, mode="dropped"):
        with self.lock:
            self._sync_saved()
            self._idle()
            if self.load_error:
                raise ReauthError("vault_invalid")
            if not self.accounts:
                raise ReauthError("empty_accounts")
            selected, unmatched = self._selection(mode)
            nonce = secrets.token_urlsafe(32)
            self.preview_item = (nonce, time.monotonic(), mode, tuple(selected))
            rows = [dict(key=self.alias(a.email), label="账号 " + self.alias(a.email),
                         hasPassword=bool(a.password), hasTotp=bool(a.totp),
                         reason="provided_list" if mode == "all" else "requires_reauth") for a in selected]
            return dict(nonce=nonce, mode=mode, total=len(selected), ready=len(selected),
                        missingPassword=sum(not a.password for a in selected),
                        missingTotp=sum(not a.totp for a in selected), unmatched=unmatched, rows=rows)

    def start(self, nonce):
        with self.lock:
            self._sync_saved()
            self._idle()
            preview, self.preview_item = self.preview_item, None
            if (not preview or not isinstance(nonce, str) or not nonce.isascii() or not secrets.compare_digest(nonce, preview[0])
                    or not 0 <= time.monotonic() - preview[1] <= 300):
                raise ReauthError("preview_expired")
            selected, _ = self._selection(preview[2])
            if tuple(selected) != preview[3]:
                raise ReauthError("selection_changed")
            if not selected:
                raise ReauthError("empty_accounts")
            self.results = []
            self.cancel_event.clear()
            rows = [dict(key=self.alias(a.email), label="账号 " + self.alias(a.email), status="queued", message="") for a in selected]
            self.state.update(busy=True, total=len(rows), completed=0, succeeded=0, failed=0,
                              current="", step="starting", needsHuman=False, canDownload=False, rows=rows)
            self.worker = threading.Thread(target=self._run, args=(selected,), daemon=True)
            self.worker.start()
            return self.status()

    def _run(self, accounts):
        stop_monitor = threading.Event()

        def monitor_saved():
            while not stop_monitor.wait(.5):
                with self.lock:
                    self._sync_saved()

        monitor = threading.Thread(target=monitor_saved, daemon=True)
        monitor.start()
        try:
            for index, account in enumerate(accounts):
                with self.lock:
                    self._sync_saved()
                if self.cancel_event.is_set():
                    break
                with self.lock:
                    row = self.state["rows"][index]
                    row["status"] = "running"
                    self.state.update(current=row["label"], step="browser", needsHuman=False)

                def progress(step, human=False):
                    if step not in {"browser", "email", "password", "totp", "manual", "challenge", "exchanging"}:
                        step = "manual"
                    with self.lock:
                        self.state.update(step=step, needsHuman=bool(human))
                        row["status"] = "waiting" if human else "running"

                try:
                    result = self.runner(account, self.cancel_event, progress)
                    if self.cancel_event.is_set():
                        raise ReauthError("cancelled")
                    # Validate runner output once more before exposing a download.
                    result = token_document(result["tokens"], account.email)
                    with self.lock:
                        self._sync_saved()
                        if self.cancel_event.is_set():
                            raise ReauthError("cancelled")
                        self.results.append(result)
                        row["status"] = "succeeded"
                        self.state["succeeded"] += 1
                except Exception as exc:
                    code = exc.code if isinstance(exc, ReauthError) else "oauth_failed"
                    with self.lock:
                        row["status"] = "cancelled" if code == "cancelled" else "failed"
                        row["message"] = code
                        self.state["failed"] += code != "cancelled"
                    if code in {"cancelled", "port_busy", "dependency_missing", "browser_missing"}:
                        self.cancel_event.set()
                finally:
                    with self.lock:
                        self.state["completed"] += 1
                        self.state["canDownload"] = bool(self.results)
        finally:
            stop_monitor.set()
            with self.lock:
                for row in self.state["rows"]:
                    if row["status"] == "queued":
                        row.update(status="cancelled", message="cancelled")
                self.state.update(busy=False, current="", needsHuman=False,
                                  step="cancelled" if self.cancel_event.is_set() else "completed",
                                  canDownload=bool(self.results))

    def status(self):
        with self.lock:
            self._sync_saved()
            return {**self.state, "rows": [dict(row) for row in self.state["rows"]]}

    def cancel(self):
        with self.lock:
            self.cancel_event.set()
            return self.status()

    def download(self):
        with self.lock:
            if not self.results:
                raise ReauthError("no_results")
            return json.dumps(self.results, ensure_ascii=False, indent=2).encode("utf-8")

    def close(self):
        self.cancel_event.set()
        if self.worker:
            self.worker.join(timeout=5)
        with self.lock:
            self.accounts.clear()
            self.results.clear()
            self.preview_item = None
