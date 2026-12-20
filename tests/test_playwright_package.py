import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile


REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "build_cockpit_panel_payload", REPO / "scripts" / "build-cockpit-panel-payload.py"
)
BUILDER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BUILDER)


class PlaywrightPackageTests(unittest.TestCase):
    def test_wheel_allowlist_preserves_driver_and_licenses(self):
        for name in (
            "playwright/sync_api/__init__.py",
            "playwright/driver/node.exe",
            "playwright/driver/package/cli.js",
            "playwright/driver/package/ThirdPartyNotices.txt",
            "playwright/driver/package/lib/utilsBundle.js.LICENSE",
            "playwright-1.66.1.dist-info/licenses/LICENSE",
            "greenlet/_greenlet.cp313-win_amd64.pyd",
            "greenlet-3.5.6.dist-info/licenses/LICENSE.PSF",
        ):
            with self.subTest(name=name):
                self.assertTrue(BUILDER.wheel_member(name))

        for name in ("chromium/chrome.exe", "greenlet/tests/test_greenlet.py", "Scripts/playwright.exe"):
            with self.subTest(name=name):
                self.assertFalse(BUILDER.wheel_member(name))

    def test_reauthorization_sources_and_static_assets_enter_payload(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            repo = root / "repo"
            app = repo / "cockpit_review_panel"
            app.mkdir(parents=True)
            stage = root / "stage"
            stage.mkdir()
            output = root / "payload.zip"
            for name in BUILDER.REQUIRED:
                (repo / name).touch()
            for name in ("reauth.py", "reauth.js", "test_reauth.py", "reauth.env"):
                (app / name).touch()

            with patch.object(BUILDER, "install_runtime"):
                BUILDER.build(repo, stage, root / "downloads", output, native=None)

            with ZipFile(output) as payload:
                names = payload.namelist()
                self.assertIn("cockpit_review_panel/reauth.py", names)
                self.assertIn("cockpit_review_panel/reauth.js", names)
                self.assertNotIn("cockpit_review_panel/test_reauth.py", names)
                self.assertNotIn("cockpit_review_panel/reauth.env", names)


if __name__ == "__main__":
    unittest.main()
