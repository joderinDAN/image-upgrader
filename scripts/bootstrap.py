"""Standard-library-only Windows deployment and launch helper for start.bat."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from collections import deque


ROOT = Path(__file__).resolve().parents[1]
MIRRORS = {"tuna": "https://mirrors.tuna.tsinghua.edu.cn/pypi/web/simple"}
PROBE = """
import json, sys, struct
from importlib.metadata import version
from pathlib import Path
import PySide6.QtWidgets, PIL.Image, httpx, certifi, keyring, imagehash, scipy.fftpack
from playwright.sync_api import sync_playwright
with sync_playwright() as playwright:
    browser = Path(playwright.chromium.executable_path)
    print(json.dumps({'python': sys.version, 'bits': struct.calcsize('P') * 8,
                     'compatible': sys.version_info >= (3, 10),
                     'packages': {name: version(name) for name in
                         ('PySide6', 'Pillow', 'httpx', 'certifi', 'keyring', 'ImageHash', 'playwright')},
                     'browser': str(browser), 'browser_exists': browser.is_file()}))
"""


def probe(python):
    result = subprocess.run([str(python), "-c", PROBE], cwd=ROOT, capture_output=True, text=True)
    if result.returncode:
        return None
    try:
        data = json.loads(result.stdout)
        valid = (isinstance(data, dict) and data.get("bits") == 64 and data.get("compatible") is True
                 and isinstance(data.get("python"), str) and isinstance(data.get("packages"), dict)
                 and isinstance(data.get("browser"), str) and isinstance(data.get("browser_exists"), bool))
        return data if valid else None
    except (ValueError, KeyError, TypeError):
        return None


def run(python, *arguments):
    subprocess.run([str(python), *arguments], cwd=ROOT, check=True)


def requirements_satisfied(python, requirements):
    code = """
import sys
from pathlib import Path
from importlib.metadata import version
from pip._vendor.packaging.requirements import Requirement
try:
    for line in Path(sys.argv[1]).read_text(encoding='utf-8').splitlines():
        if not line.strip() or line.lstrip().startswith('#'): continue
        requirement = Requirement(line)
        if requirement.marker and not requirement.marker.evaluate(): continue
        if not requirement.specifier.contains(version(requirement.name), prereleases=True): sys.exit(1)
except Exception:
    sys.exit(1)
"""
    return subprocess.run([str(python), "-c", code, str(requirements)], cwd=ROOT, capture_output=True).returncode == 0


def pip_version(python):
    output = subprocess.run([str(python), "-m", "pip", "--version"], cwd=ROOT, capture_output=True, text=True)
    match = re.search(r"pip (\d+)\.(\d+)", output.stdout)
    return tuple(map(int, match.groups())) if match else (0, 0)


def installation_environment(direct=False):
    environment = os.environ.copy()
    environment['PYTHONIOENCODING'] = 'utf-8'
    if direct:
        for key in list(environment):
            if key.lower() in {"http_proxy", "https_proxy", "all_proxy", "pip_proxy", "no_proxy"}:
                del environment[key]
        environment["NO_PROXY"] = "*"
        # Explicit empty value overrides a proxy from pip's configuration file.
        environment["PIP_PROXY"] = ""
    return environment


def install_network_error(error):
    return bool(re.search(r"SSLError|SSLEOFError|CERTIFICATE_VERIFY_FAILED|certificate verify failed|"
                          r"ProxyError|ConnectTimeout|ReadTimeout|connection (?:broken|reset|aborted)|"
                          r"connection timed out|network is unreachable", str(error.output or ''), re.I))


def run_install_command(command, environment):
    # Keep the console live during large downloads, retaining only a bounded tail
    # for diagnosing old pip's occasional success exit after an SSL failure.
    tail = deque(maxlen=120)
    with subprocess.Popen(command, cwd=ROOT, env=environment, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace') as process:
        for line in process.stdout:
            print(line, end='', flush=True)
            tail.append(line)
        code = process.wait()
    output = ''.join(tail)
    error = subprocess.CalledProcessError(code or 1, command, output=output)
    if code or install_network_error(error):
        raise error
    return output


def install_dependencies(python, requirements, direct=False, mirror=None):
    profiles = [(direct, mirror)]
    if not direct and mirror is None:
        # Double-click installs used to wait on the configured index first. In
        # mainland China that is often far slower than the HTTPS mirror, so try
        # the mirror through the configured network first while keeping the
        # normal index and direct routes as automatic fallbacks.
        profiles = [(False, 'tuna'), (False, None), (True, None), (True, 'tuna')]
    for index, (use_direct, use_mirror) in enumerate(profiles):
        environment = installation_environment(use_direct)
        flags = ['--disable-pip-version-check', '--retries', '1', '--timeout', '15']
        if use_direct:
            flags += ['--proxy', '']
        package_index = ['--index-url', MIRRORS[use_mirror]] if use_mirror else []
        print(f"Installation route {index + 1}/{len(profiles)}: "
              f"{'direct' if use_direct else 'configured network'} / {use_mirror or 'configured index'}; HTTPS verified", flush=True)
        def pip(*arguments):
            return run_install_command([str(python), '-m', 'pip', *flags, *arguments, *package_index], environment)
        try:
            if pip_version(python) < (24, 2):
                print('Updating old pip for current certificate support...', flush=True)
                try:
                    pip('install', '--upgrade', 'pip')
                except subprocess.CalledProcessError as error:
                    if install_network_error(error):
                        raise
                    print('pip update did not complete; checking required packages with the existing pip.', flush=True)
            pip('install', '--upgrade-strategy', 'only-if-needed', '-r', str(requirements))
            return use_direct, use_mirror
        except subprocess.CalledProcessError as error:
            if index + 1 == len(profiles) or not install_network_error(error):
                raise
            print('TLS/proxy connection failed. Automatically trying the next installation route; '
                  'certificate checks remain enabled.', flush=True)


def deploy(repair=False, *, direct=False, mirror=None):
    if sys.version_info < (3, 10) or struct.calcsize("P") != 8:
        raise RuntimeError("64-bit Python 3.10 or newer is required.")
    environment = ROOT / ".venv"
    python = environment / "Scripts" / "python.exe"
    requirements = ROOT / "requirements.txt"
    marker = environment / ".image_upgrader_setup.json"
    if not python.is_file():
        if environment.exists():
            raise RuntimeError("The existing .venv is incomplete. Rename it and run start.bat again.")
        print("Creating the local Python environment...", flush=True)
        run(sys.executable, "-m", "venv", str(environment))
    runtime = subprocess.run([str(python), "-c",
        "import struct, sys; sys.exit(not (sys.version_info >= (3, 10) and struct.calcsize('P') == 8 "
        "and sys.prefix != sys.base_prefix))"], cwd=ROOT, capture_output=True)
    if runtime.returncode:
        raise RuntimeError("The existing .venv is invalid or incompatible. Rename it and run start.bat again.")
    signature = hashlib.sha256(requirements.read_bytes()).hexdigest()
    try:
        saved = json.loads(marker.read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            saved = {}
    except (OSError, ValueError):
        saved = {}
    state = probe(python)
    # A failed/absent marker is not proof that packages need another download.
    # Verify imports and the current version constraints before using the network.
    install = repair or not state or not requirements_satisfied(python, requirements)
    download_direct = direct
    if install:
        print("Installing/checking project dependencies (HTTPS verification enabled)...", flush=True)
        route = install_dependencies(python, requirements, direct, mirror)
        if isinstance(route, tuple):
            download_direct = route[0]
        state = probe(python)
        if not state:
            raise RuntimeError("Dependency checks failed. Run start.bat --repair after checking the error above.")
    if not state["browser_exists"]:
        print("Installing/checking Playwright Chromium...", flush=True)
        if download_direct:
            subprocess.run([str(python), "-m", "playwright", "install", "chromium"],
                           cwd=ROOT, check=True, env=installation_environment(True))
        else:
            run(python, "-m", "playwright", "install", "chromium")
        state = probe(python)
    if not state or not state["browser_exists"]:
        raise RuntimeError("Playwright Chromium is missing; browser deployment did not complete.")
    # Write success only after all steps complete. A failed install stays retryable.
    record = {"requirements": signature, "runtime": state}
    data = json.dumps(record, indent=2)
    if saved != record:
        handle, name = tempfile.mkstemp(prefix=".setup-", dir=environment)
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                stream.write(data)
            os.replace(name, marker)
        finally:
            Path(name).unlink(missing_ok=True)
    return python


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repair", action="store_true", help="recheck/update dependencies and Chromium")
    parser.add_argument("--setup-only", action="store_true", help="deploy/check without launching the app")
    parser.add_argument("--direct", action="store_true", help="bypass proxies for installation only")
    parser.add_argument("--mirror", choices=tuple(MIRRORS), help="temporary HTTPS package index (tuna)")
    options = parser.parse_args(arguments)
    try:
        python = (deploy(options.repair, direct=options.direct, mirror=options.mirror)
                  if options.direct or options.mirror else deploy(options.repair))
        if options.setup_only:
            print("Setup complete. Run start.bat to open Image Upgrader.", flush=True)
            return 0
        print("Starting Image Upgrader...", flush=True)
        return subprocess.call([str(python), str(ROOT / "main.py")], cwd=ROOT)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Setup/start failed: {exc}", file=sys.stderr)
        print("A TLS/SSL connection error can also produce 'No matching distribution found'.\n"
              "Try: start.bat --repair --direct --mirror tuna\n"
              "If your network requires a proxy, omit --direct. The mirror changes Python package downloads only.\n"
              "See README.md; HTTPS certificate verification remains enabled.",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
