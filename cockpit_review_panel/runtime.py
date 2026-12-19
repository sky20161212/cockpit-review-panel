"""Resolve installed components. Never search the working directory for a helper."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_VERSION = "0.4.0"
LOCAL = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
HOME = Path(os.environ.get("COCKPIT_REVIEW_HOME", LOCAL / "CockpitReviewPanel" / "data"))
PROGRAM_FILES = Path(os.environ.get("ProgramFiles", "C:/Program Files"))


def resolve(variable, candidates):
    explicit = os.environ.get(variable)
    if explicit:
        path = Path(explicit)
        if not path.is_absolute():
            raise ValueError(f"{variable} must be an absolute path")
        return path
    return next((p for p in candidates if p.is_file()), candidates[0])


# A downloaded launcher may be next to unrelated programs. Never guess a
# helper from its folder. The bundled adapter is in the verified payload.
cli_dirs = [LOCAL / "Cockpit Tools/bin", LOCAL / "Programs/Cockpit Tools", PROGRAM_FILES / "Cockpit Tools"]
cli_dirs.extend(Path(s) for s in os.get_exec_path() if s and Path(s).is_absolute())
CLI = resolve(
    "COCKPIT_CLI",
    [folder / name for folder in cli_dirs for name in ("cockpit-cli.exe", "cockpit-cli-bundled.exe")],
)
BACKEND = resolve(
    "COCKPIT_REVIEW_BACKEND",
    [ROOT / "cockpit-tag-review.exe", ROOT / "native/target/release/cockpit-tag-review.exe"],
)
