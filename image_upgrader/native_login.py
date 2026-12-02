"""Human login in a dedicated installed-browser profile, without browser automation."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from threading import Event

BROWSERS = {"msedge": ("edge", "msedge.exe", "Microsoft/Edge/Application/msedge.exe"),
            "chrome": ("chrome", "chrome.exe", "Google/Chrome/Application/chrome.exe")}
_active = {}


def installed_browser(channel):
    _, executable, relative = BROWSERS[channel]
    candidates = []
    if os.name == "nt":
        import winreg
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{executable}") as key:
                    candidates.append(Path(winreg.QueryValue(key, None).strip('"')))
            except OSError:
                pass
    for name in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        if os.environ.get(name):
            candidates.append(Path(os.environ[name]) / relative)
    return next((path for path in candidates if path.is_file()), None)


def native_channel(profiles, platform):
    marker = Path(profiles) / platform / "login-browser.json"
    if not marker.exists():
        return None
    try:
        channel = json.loads(marker.read_text(encoding="utf-8"))["channel"]
        if channel in BROWSERS:
            return channel
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise ValueError("专用登录窗口配置损坏，请清除本站登录数据后重新登录")


def ensure_native_closed(profiles, platform):
    key = str((Path(profiles) / platform).resolve())
    process = _active.get(key)
    if process is not None:
        if process.poll() is None:
            raise ValueError(f"请先关闭 {platform} 专用登录窗口，再查询、获取候选或再次登录；程序不会强制关闭窗口")
        _active.pop(key, None)


def open_native_login(platform, profiles, url, stop=None):
    signal = stop if stop is not None else Event()
    if signal.is_set():
        return
    ensure_native_closed(profiles, platform)
    preferred = native_channel(profiles, platform)
    channels = [preferred] if preferred else list(BROWSERS)
    available = [(channel, installed_browser(channel)) for channel in channels]
    selected = next(((channel, path) for channel, path in available if path), None)
    if selected is None:
        raise ValueError("未找到专用登录会话对应的 Edge 或 Chrome。请安装/恢复该浏览器；如需换浏览器，请先清除本站登录数据")
    channel, executable = selected
    profile = (Path(profiles) / platform / BROWSERS[channel][0]).resolve()
    profile.mkdir(parents=True, exist_ok=True)
    process = subprocess.Popen([str(executable), f"--user-data-dir={profile}", "--no-first-run",
                                "--no-default-browser-check", "--disable-background-mode", "--new-window", url],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    key = str((Path(profiles) / platform).resolve())
    _active[key] = process
    (profile.parent / "login-browser.json").write_text(json.dumps({"channel": channel}), encoding="utf-8")
    while process.poll() is None:
        if signal.wait(.4):
            raise ValueError(f"已结束登录等待；请手动关闭 {platform} 专用窗口后再查询或获取候选。已输入的登录信息不会被程序读取")
    _active.pop(key, None)
    if process.returncode:
        raise ValueError(f"专用浏览器未正常退出，请确认安装状态并关闭剩余的 {platform} 专用窗口后重试")
