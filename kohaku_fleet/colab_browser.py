"""System browser discovery and read-only Chromium profile occupancy checks."""

from __future__ import annotations

import os
import shutil
import socket
import sys
from collections.abc import Iterator
from pathlib import Path

from pydantic import BaseModel, ConfigDict, PositiveInt

from .models import FleetError


def _process_api():
    try:
        import psutil
    except ImportError as exc:
        raise FleetError(
            "Install psutil in the KT runtime to manage the Colab browser profile.", 503
        ) from exc
    return psutil


class NativeLauncher(BaseModel):
    """Identify a still-starting launcher across workers without relying on PID alone."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    pid: PositiveInt
    born: float | None

    @classmethod
    def capture(cls, pid: int) -> NativeLauncher | None:
        psutil = _process_api()
        try:
            born = psutil.Process(pid).create_time()
        except psutil.NoSuchProcess:
            return None
        except psutil.AccessDenied:
            born = None
        return cls(pid=pid, born=born)

    def running(self) -> bool:
        psutil = _process_api()
        try:
            proc = psutil.Process(self.pid)
            return (
                self.born is None or self.born == proc.create_time()
            ) and proc.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False
        except psutil.AccessDenied:
            return True


def _windows_candidates(exe: str, subdir: str) -> Iterator[Path]:
    import winreg

    key = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, key, 0, winreg.KEY_READ | view) as handle:
                    raw, kind = winreg.QueryValueEx(handle, "")
            except OSError:
                continue
            if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) and isinstance(raw, str):
                path = Path(os.path.expandvars(raw.strip().strip('"')))
                if path.is_absolute() and path.name.lower() == exe:
                    yield path
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData"):
        if base := os.environ.get(variable):
            yield Path(base) / subdir / exe


def _candidates() -> Iterator[Path]:
    if sys.platform == "win32":
        yield from _windows_candidates("chrome.exe", "Google/Chrome/Application")
        yield from _windows_candidates("msedge.exe", "Microsoft/Edge/Application")
        return
    if sys.platform == "darwin":
        for name in ("Google Chrome", "Microsoft Edge", "Chromium"):
            for base in (Path("/Applications"), Path.home() / "Applications"):
                yield base / f"{name}.app" / "Contents" / "MacOS" / name
    for name in (
        "google-chrome",
        "google-chrome-stable",
        "microsoft-edge",
        "microsoft-edge-stable",
        "chromium",
        "chromium-browser",
    ):
        if exe := shutil.which(name):
            yield Path(exe)
        yield Path("/usr/bin") / name
    if sys.platform.startswith("linux"):
        yield Path("/opt/google/chrome/google-chrome")
        yield Path("/opt/microsoft/msedge/msedge")
        yield Path("/snap/bin/chromium")


def installed_browsers() -> Iterator[Path]:
    for p in _candidates():
        if p.is_absolute() and p.is_file() and os.access(p, os.X_OK):
            # Preserve the launcher name: alternatives and snap wrappers can use argv[0].
            yield p


def validate_pinned_browser(recorded: str) -> str:
    path = Path(recorded)
    if path.is_absolute() and any(path == p for p in installed_browsers()):
        return recorded
    raise FleetError(
        "The system browser used for this Colab profile is no longer available. Restore it before continuing.",
        503,
    )


def _windows_lock_busy(path: Path) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    open_file.restype = wintypes.HANDLE
    handle = open_file(str(path), 0x80000000, 0, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        # Only FILE_NOT_FOUND and PATH_NOT_FOUND mean no lock file exists.
        return ctypes.get_last_error() not in (2, 3)
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    return not close(handle)


def _singleton_busy(path: Path) -> bool:
    try:
        target = os.readlink(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    host, _, pid = target.rpartition("-")
    if host != socket.gethostname() or not pid.isdecimal():
        return True
    return _process_api().pid_exists(int(pid))


def profile_in_use(profile: Path) -> bool:
    locked = (
        _windows_lock_busy(profile / "lockfile")
        if sys.platform == "win32"
        else _singleton_busy(profile / "SingletonLock")
    )
    if locked:
        return True
    # A launcher can hand the profile to a new PID, including a background process.
    wanted = {
        os.path.normcase(os.path.normpath(str(path)))
        for path in (profile, profile.resolve())
    }
    psutil = _process_api()
    for proc in psutil.process_iter(["name"]):
        name = (proc.info.get("name") or "").lower()
        if not name.startswith(
            (
                "chrome",
                "chromium",
                "google chrome",
                "msedge",
                "microsoft edge",
                "google-chrome",
                "microsoft-edge",
            )
        ):
            continue
        try:
            args = proc.cmdline()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            # Other users' browser processes may be unreadable; never log their arguments.
            continue
        for i, arg in enumerate(args):
            if arg.startswith("--user-data-dir="):
                value = arg.partition("=")[2]
            elif arg == "--user-data-dir" and i + 1 < len(args):
                value = args[i + 1]
            else:
                continue
            if os.path.normcase(os.path.normpath(value.strip('"'))) in wanted:
                return True
    return False
