import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
HELPERS = (
    "backup-cockpit-members.py",
    "cockpit-api-service-stats.py",
    "cockpit-service-reliability.py",
)


class ConsoleSuppressionTests(unittest.TestCase):
    def test_assessment_helpers_hide_every_direct_child_process(self):
        """A future CLI probe must not bring a console over the user's editor."""
        for name in HELPERS:
            tree = ast.parse((ROOT / name).read_text(encoding="utf-8"), filename=name)
            calls = [
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "run"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "subprocess"
            ]
            self.assertTrue(calls, name)
            for call in calls:
                self.assertIn(
                    "creationflags",
                    {keyword.arg for keyword in call.keywords},
                    f"{name}:{call.lineno} starts an unhidden child",
                )

    def test_panel_capture_passes_background_mode_to_roster_loader(self):
        backup = (ROOT / "backup-cockpit-members.py").read_text(encoding="utf-8")
        reliability = (ROOT / "cockpit-service-reliability.py").read_text(encoding="utf-8")
        self.assertIn('load(cli, "codex", background=True)', backup)
        self.assertIn('load(p.cli, "codex", background=True)', reliability)


if __name__ == "__main__":
    unittest.main()
