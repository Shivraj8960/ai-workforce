"""The programs that open_app may start, and how to find them on each system."""

import os
import platform
import shutil
import subprocess
import time
from pathlib import Path

APP_ALLOWLIST = {
    "firefox", "firefox-esr", "chromium", "chromium-browser", "google-chrome",
    "libreoffice", "gnome-calculator", "nautilus", "mousepad", "thunar",
}
# Windows and macOS have some of these programs, under names of their own.
_WINDOWS = {"firefox": "firefox.exe", "google-chrome": "chrome.exe", "libreoffice": "soffice.exe"}
_MACOS = {"firefox": "Firefox.app", "google-chrome": "Google Chrome.app", "libreoffice": "LibreOffice.app"}

_MACOS_FOLDER = Path("/Applications")


def find_app(app):
    """The installed program, or None. Never a program that merely lies in the current folder."""
    if app not in APP_ALLOWLIST:
        return None
    system = platform.system()
    if system == "Linux":
        return shutil.which(app)
    if system == "Windows":
        return _registered(_WINDOWS[app]) if app in _WINDOWS else None
    if system == "Darwin" and app in _MACOS:
        for folder in (_MACOS_FOLDER, Path.home() / "Applications"):
            if (folder / _MACOS[app]).is_dir():
                return str(folder / _MACOS[app])
    return None


def _registered(program):
    """Installers write down here where their program is."""
    import winreg

    for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            path = winreg.QueryValue(root, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{program}")
        except OSError:
            continue
        path = path.strip('"')
        if os.path.isabs(path) and os.path.basename(path).lower() == program and os.path.isfile(path):
            return path
    return None


def any_app_installed():
    return any(find_app(app) for app in APP_ALLOWLIST)


def start_app(app):
    found = find_app(app)
    if not found:
        raise RuntimeError(f"Allowlisted application is not installed: {app}")
    system = platform.system()
    quiet = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    try:
        if system == "Darwin":
            # Says whether macOS could open the program, but not its process number.
            done = subprocess.run(["/usr/bin/open", "-a", found], timeout=15, check=False, **quiet)
            process, ended_well = None, done.returncode == 0
        else:
            own = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
                   } if system == "Windows" else {"start_new_session": True}
            process = subprocess.Popen([found], close_fds=True, **quiet, **own)
            time.sleep(0.1)
            # On Windows a program that runs already gets the request, and the new process ends at once.
            ended_well = process.poll() is None or system == "Windows" and process.returncode == 0
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("Allowlisted application launch failed.") from None
    if not ended_well:
        raise RuntimeError("Allowlisted application exited before process-start verification.")
    return {
        "app": app,
        "pid": process.pid if process else None,
        "verified": "process_started",
        "visible_window_verified": False,
    }
