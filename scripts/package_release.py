"""Build a source release from Git-tracked files without local user data."""

from __future__ import annotations

import argparse
import subprocess
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASES = ROOT / "releases"


def tracked_files() -> list[Path]:
    output = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached"], cwd=ROOT
    )
    result = []
    for name in output.decode("utf-8").split("\0"):
        if not name:
            continue
        relative = Path(name)
        if relative.parts[0] == "releases":
            continue
        if not (ROOT / relative).is_file():
            raise FileNotFoundError(f"Tracked file is missing: {relative}")
        result.append(relative)
    return sorted(result)


def package(version: str) -> Path:
    if not version or any(char not in "0123456789." for char in version):
        raise ValueError("Version must contain only digits and periods")
    if version != (ROOT / "VERSION").read_text(encoding="utf-8").strip():
        raise ValueError("Version does not match VERSION file")
    files = tracked_files()
    if not files:
        raise RuntimeError("No tracked files to package")
    RELEASES.mkdir(exist_ok=True)
    destination = RELEASES / f"image-upgrader-v{version}.zip"
    if destination.exists():
        raise FileExistsError(f"Release already exists: {destination}")
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for relative in files:
            archive.write(ROOT / relative, f"image-upgrader-v{version}/{relative.as_posix()}")
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="Version number from VERSION")
    arguments = parser.parse_args()
    print(package(arguments.version))
