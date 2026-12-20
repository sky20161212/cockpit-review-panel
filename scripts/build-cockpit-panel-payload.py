"""Build a Windows x64 Cockpit Review Panel payload from a narrow file allowlist.

Example: python scripts/build-cockpit-panel-payload.py --repo . --output work/payload.zip
The optional --downloads directory caches only SHA-256 verified official archives.
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

PYTHON_VERSION = "3.13.17"
PYTHON_NAME = f"python-{PYTHON_VERSION}-embed-amd64.zip"
PACKAGES = {
    PYTHON_NAME: (
        f"https://www.python.org/ftp/python/{PYTHON_VERSION}/{PYTHON_NAME}",
        "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38",
    ),
    "pywin32-312-cp313-cp313-win_amd64.whl": (
        "https://files.pythonhosted.org/packages/ba/db/36a78e3403099d31d9746d13fdcde5accc43c1155f375a34d15983a479a7/"
        "pywin32-312-cp313-cp313-win_amd64.whl",
        "c53e878d15a1c44788082bfe712a905433473aa38f86375b7cf8b45e3acbaaf9",
    ),
    "lxml-6.2.1-cp313-cp313-win_amd64.whl": (
        "https://files.pythonhosted.org/packages/44/6b/c168017b37756c556810023f65fb3cb19ee7ec2fdf06dd40801d1e7c899a/"
        "lxml-6.2.1-cp313-cp313-win_amd64.whl",
        "312dcab1b25318de631490c7ba849bf4fcaa93715a3f79ac1ef05c4f2835a368",
    ),
    "playwright-1.66.1-py3-none-win_amd64.whl": (
        "https://files.pythonhosted.org/packages/87/ce/8e0ad92509795caa7114e1111afeb4b50ed78d3fbf7481b83c38044663a3/"
        "playwright-1.66.1-py3-none-win_amd64.whl",
        "da81808829484d9986f571d8cf85781d12e9d747e44a77c2bc2abd5ae13e31db",
    ),
    "greenlet-3.5.6-cp313-cp313-win_amd64.whl": (
        "https://files.pythonhosted.org/packages/86/da/b7669b09586365654083a62bd0724cf06cb74bd5085a15cdd161271f992f/"
        "greenlet-3.5.6-cp313-cp313-win_amd64.whl",
        "5b602b4201b965a8354d74e232364a66ff243dd142e350d035f46169bb36e13d",
    ),
}
REQUIRED = ("LICENSE", "cockpit-review-panel.py", "demo-cockpit-review.py")
ASSET_TYPES = {".py", ".css", ".js", ".html", ".svg", ".png", ".woff", ".woff2", ".ico"}


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1048576), b""):
            result.update(block)
    return result.hexdigest()


def official_package(directory, name):
    directory.mkdir(exist_ok=True, parents=True)
    url, expected = PACKAGES[name]
    target = directory / name
    if not target.is_file():
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as output:
            tmp = Path(output.name)
        try:
            with urlopen(url, timeout=120) as source, tmp.open("wb") as output:
                shutil.copyfileobj(source, output)
            if digest(tmp) != expected:
                raise ValueError(f"Downloaded SHA-256 mismatch for {name}")
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
    if digest(target) != expected:
        raise ValueError(f"Cached SHA-256 mismatch for {name}")
    return target


def copy_source(repo, stage, relative):
    source = repo / relative
    for part in (source, *source.parents):
        if part == repo:
            break
        if part.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Source contains a reparse point: {relative}")
    destination = stage / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


def wheel_member(name):
    parts = name.lower().split("/")
    # Keep the complete Playwright driver and its bundled notices.
    if parts[0].endswith(".dist-info") or parts[0] == "playwright":
        return True
    if any(p in {"tests", "test", "demos", "demo", "__pycache__"} for p in parts[:-1]):
        return False
    if parts[-1].startswith("test") and parts[-1].endswith(".py"):
        return False
    return parts[0] in {"greenlet", "lxml", "win32", "win32com", "win32comext", "pythoncom.py", "pywin32_system32"}


def install_runtime(stage, downloads):
    runtime = stage / "runtime"
    with ZipFile(official_package(downloads, PYTHON_NAME)) as embedded:
        embedded.extractall(runtime)
    site = runtime / "Lib" / "site-packages"
    for name in PACKAGES:
        if not name.endswith(".whl"):
            continue
        with ZipFile(official_package(downloads, name)) as wheel:
            for member in wheel.infolist():
                if member.is_dir() or not wheel_member(member.filename):
                    continue
                # Windows searches the executable directory for pywintypes313.dll
                # and pythoncom313.dll. This also works for direct helper processes.
                if member.filename.startswith("pywin32_system32/") and member.filename.endswith(".dll"):
                    (runtime / Path(member.filename).name).write_bytes(wheel.read(member))
                else:
                    wheel.extract(member, site)
    # Explicit paths keep the runtime independent from system site packages and .pth hooks.
    (runtime / "python313._pth").write_text(
        "python313.zip\n.\nLib/site-packages\nLib/site-packages/win32\nLib/site-packages/win32/lib\n..\n",
        encoding="ascii",
    )
    required = [
        runtime / "LICENSE.txt",
        site / "pywin32-312.dist-info/licenses/win32/License.txt",
        site / "lxml-6.2.1.dist-info/licenses/LICENSE.txt",
        site / "lxml-6.2.1.dist-info/licenses/LICENSES.txt",
        site / "playwright-1.66.1.dist-info/licenses/LICENSE",
        site / "playwright/driver/LICENSE",
        site / "playwright/driver/package/LICENSE",
        site / "playwright/driver/package/NOTICE",
        site / "playwright/driver/package/ThirdPartyNotices.txt",
        site / "greenlet-3.5.6.dist-info/licenses/LICENSE",
        site / "greenlet-3.5.6.dist-info/licenses/LICENSE.PSF",
    ]
    if not all(path.is_file() and path.stat().st_size > 0 for path in required):
        raise ValueError("Missing a required third-party license")
    probe = (
        "import sys, struct, sqlite3, win32crypt, win32api, win32com.client, "
        "win32event, win32security, win32gui, win32process, pythoncom\n"
        "from lxml import etree\n"
        "from playwright.sync_api import sync_playwright\n"
        "assert etree.fromstring(b'<doc/>').tag == 'doc'\n"
        "assert struct.calcsize('P') == 8\n"
        f"assert sys.version_info[:3] == {tuple(map(int, PYTHON_VERSION.split('.')))}\n"
        "with sync_playwright() as driver:\n"
        "    assert driver.chromium.name == 'chromium'\n"
    )
    env = os.environ.copy()
    for name in ("PLAYWRIGHT_NODEJS_PATH", "NODE_OPTIONS", "NODE_PATH"):
        env.pop(name, None)
    subprocess.run(
        [runtime / "python.exe", "-X", "utf8", "-B", "-c", probe],
        cwd=runtime,
        env=env,
        check=True,
        timeout=60,
    )


def build(repo, stage, downloads, output, native):
    for name in REQUIRED:
        copy_source(repo, stage, Path(name))
    for source in repo.glob("*.py"):
        if not source.name.lower().startswith("test") and source.name not in REQUIRED:
            copy_source(repo, stage, source.relative_to(repo))
    assets = repo / "cockpit_review_panel"
    for folder, subdirs, filenames in os.walk(assets):
        subdirs[:] = [s for s in subdirs if not s.startswith(".") and s not in {"__pycache__", "test", "tests"}]
        for name in filenames:
            path = Path(folder, name)
            if path.suffix.lower() in ASSET_TYPES and not name.lower().startswith((".", "test")):
                copy_source(repo, stage, path.relative_to(repo))
    if native:
        if native.name != "cockpit-tag-review.exe":
            raise ValueError("Expected a built cockpit-tag-review.exe")
        shutil.copyfile(native, stage / native.name)
        for name in ("docs/NATIVE.md", "native/NOTICE.md", "native/THIRD_PARTY_LICENSES.txt"):
            copy_source(repo, stage, Path(name))
    install_runtime(stage, downloads)
    sources = sorted(p for p in stage.rglob("*") if p.is_file())
    manifest = "".join(f"{digest(p)}  {p.relative_to(stage).as_posix()}\n" for p in sources)
    output.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(output, mode="x", compression=ZIP_DEFLATED) as archive:
        for source in sources:
            name = source.relative_to(stage).as_posix()
            archive.writestr(ZipInfo(name), source.read_bytes(), compress_type=ZIP_DEFLATED)
        archive.writestr(ZipInfo("MANIFEST.sha256"), manifest.encode("utf-8"), compress_type=ZIP_DEFLATED)
    print(f"{output}: {len(sources)} files, SHA-256 {digest(output)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--downloads", type=Path)
    parser.add_argument("--native", type=Path, help="Optional independently built cockpit-tag-review.exe")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("Windows x64 is required to execute the embedded import probe")
    with tempfile.TemporaryDirectory(prefix="cockpit-payload-") as tmp:
        root = Path(tmp)
        stage = root / "payload"
        stage.mkdir()
        build(args.repo.resolve(), stage, args.downloads or root / "downloads", args.output.resolve(), args.native)


if __name__ == "__main__":
    main()
