"""Synthetic HTTP checks for the reauthorization routes.

The fixture replaces the manager and Cockpit adapters, so no account or browser
credentials are read while the panel protocol is exercised.
"""

import http.client
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]


FIXTURE = r'''
import json, sys
from pathlib import Path
from types import SimpleNamespace
from runpy import run_path

class ReauthError(Exception):
    def __init__(self, code): self.code = code; super().__init__("fixture error")

class Manager:
    def __init__(self, *args):
        self.calls = []
        self.busy = False
    def info(self): return {"count": 0, "saved": False, "busy": self.busy}
    def import_accounts(self, text, persist=False):
        self.calls.append(("import", text, persist)); return self.info()
    def clear_accounts(self): self.calls.append(("clear",)); return self.info()
    def preview(self, mode="dropped"):
        self.calls.append(("preview", mode))
        return {"nonce":"N", "mode":mode, "total":0, "ready":0, "missingPassword":0,
                "missingTotp":0, "unmatched":0, "rows":[]}
    def start(self, nonce): self.calls.append(("start", nonce)); return self.info()
    def status(self): return {"busy":self.busy, "total":0, "completed":0, "succeeded":0,
        "failed":0, "current":"", "step":"idle", "needsHuman":False, "canDownload":False, "rows":[]}
    def cancel(self): self.calls.append(("cancel",)); return self.status()
    def download(self): self.calls.append(("download",)); return b'{"fixture":true}'
    def close(self): self.calls.append(("close",))

def fake_loader(name):
    if name == "export-cockpit-tag-emails":
        class Emails:
            def __init__(self): pass
        return {"EmailSession": Emails, "read_cockpit": lambda: []}
    return real_loader(name)

module = run_path(sys.argv[1])
ctx = module["main"].__globals__
real_loader = ctx["loadmod"]
ctx["loadmod"] = fake_loader
ctx["reauth_module"] = lambda: SimpleNamespace(Manager=Manager, ReauthError=ReauthError)
ctx["PRIV"] = {"seal": lambda b: b, "unseal": lambda b: b,
               "aliaser": lambda home: (lambda value, kind="account": "AAAAAAAAAA"),
               "public_view": lambda context, value: value}
ctx["HOME"] = Path(sys.argv[2])
ctx["serve"](False)
'''


class ReauthApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.proc = subprocess.Popen(
            [sys.executable, "-c", FIXTURE, str(ROOT / "cockpit-review-panel.py"), self.temp.name],
            cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        reader = ThreadPoolExecutor(max_workers=1)
        future = reader.submit(self.proc.stdout.readline)
        try:
            line = future.result(timeout=10).strip()
        except Exception:
            self.proc.terminate()
            self.proc.wait(timeout=5)
            self.fail("fixture panel did not start")
        finally:
            reader.shutdown(wait=False, cancel_futures=True)
        if not line:
            error = self.proc.stderr.read(2000)
            self.fail("fixture panel did not start: " + error)
        self.url = urlsplit(line)
        self.headers = {"Content-Type": "application/json", "Origin": f"http://{self.url.netloc}",
                        "X-Panel": self.url.fragment}

    def tearDown(self):
        self.proc.terminate()
        self.proc.wait(timeout=5)
        self.proc.stdout.close()
        self.proc.stderr.close()
        self.temp.cleanup()

    def post(self, payload, headers=None):
        conn = http.client.HTTPConnection(self.url.hostname, self.url.port, timeout=5)
        try:
            conn.request("POST", "/api", json.dumps(payload), {**self.headers, **(headers or {})})
            response = conn.getresponse()
            return response.status, response.getheaders(), response.read()
        finally:
            conn.close()

    def test_session_and_confirmations(self):
        self.assertEqual(self.post({"act":"reauthInfo"}, {"X-Panel":"wrong"})[0], 403)
        status, _, body = self.post({"act":"reauthImport", "text":"a@example.invalid"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["code"], "confirmation_required")
        status, _, body = self.post({"act":"reauthImport", "text":"a@example.invalid",
                                     "confirm":"import-login-accounts"})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.post({"act":"reauthClear"})[0], 400)
        self.assertEqual(self.post({"act":"reauthStart", "nonce":"N"})[0], 400)

    def test_import_envelope_and_download_headers(self):
        # JSON escaping can expand a valid 200 KB UTF-8 import beyond 262144 bytes.
        text = "a@example.invalid," + ("x" * 199900)
        status, _, body = self.post({"act":"reauthImport", "text":text,
                                     "confirm":"import-login-accounts"})
        self.assertEqual(status, 200, body)
        status, headers, body = self.post({"act":"reauthDownload", "confirm":"download-login-tokens"})
        self.assertEqual(status, 200)
        normalized = {key.casefold(): value for key, value in headers}
        self.assertEqual(normalized["content-type"], "application/json; charset=utf-8")
        self.assertRegex(normalized["content-disposition"], r'cockpit-reauth-\d{8}-\d{6}-\d{6}\.json')
        self.assertEqual(body, b'{"fixture":true}')

    def test_non_import_payload_keeps_262144_limit(self):
        status, _, body = self.post({"act":"reauthStatus", "padding":"x" * 300000})
        self.assertEqual(status, 400)
        self.assertIn("请求格式不正确", json.loads(body)["error"])


if __name__ == "__main__":
    unittest.main()
