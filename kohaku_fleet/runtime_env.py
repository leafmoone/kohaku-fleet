from __future__ import annotations

import os
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from threading import RLock

import kohakuterrarium

from .models import Fleet, Scope
from .vault import atomic_write, environment


@dataclass(frozen=True, slots=True)
class Injected:
    before: str | None
    value: str


_LOCK = RLock()
_INJECTED_ENV: dict[str, Injected] = {}
_BIN_PREFIX: str | None = None


def _apply(values: dict[str, str]) -> None:
    for name, previous in tuple(_INJECTED_ENV.items()):
        current = os.environ.get(name)
        if current != previous.value:
            del _INJECTED_ENV[name]
        elif name not in values:
            if previous.before is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous.before
            del _INJECTED_ENV[name]
    for name, value in values.items():
        tracked = _INJECTED_ENV.get(name)
        _INJECTED_ENV[name] = Injected(
            tracked.before if tracked else os.environ.get(name), value
        )
        os.environ[name] = value


def _replace_if_needed(path: Path, content: str, mode: int) -> None:
    data = content.encode()
    if not path.is_file() or path.read_bytes() != data:
        atomic_write(path, data, mode)
    elif os.name != "nt" and path.stat().st_mode & 0o777 != mode:
        path.chmod(mode)


def install_wrappers(directory: Path) -> None:
    executable = Path(sys.executable).resolve().as_posix()
    package = Path(__file__).resolve().parent.parent.as_posix()
    runtime = Path(kohakuterrarium.__file__).resolve().parent.parent.as_posix()
    sep = os.pathsep
    search = sep.join((package, runtime))
    posix = (
        "#!/usr/bin/env sh\n"
        f'PYTHONPATH={shlex.quote(search)}${{PYTHONPATH:+{sep}"$PYTHONPATH"}}; export PYTHONPATH\n'
        f'exec {shlex.quote(executable)} -P -m kohaku_fleet.cli_ssh "$@"\n'
    )
    exe_win = str(Path(executable)).replace("%", "%%")
    pkg_win = ";".join(
        str(Path(path)).replace("%", "%%") for path in (package, runtime)
    )
    cmd = (
        "@echo off\r\nsetlocal DisableDelayedExpansion\r\n"
        f'if defined PYTHONPATH (set "PYTHONPATH={pkg_win};%PYTHONPATH%") else set "PYTHONPATH={pkg_win}"\r\n'
        f'"{exe_win}" -P -m kohaku_fleet.cli_ssh %*\r\nexit /b %ERRORLEVEL%\r\n'
    )
    _replace_if_needed(directory / "kt-ssh", posix, 0o700)
    _replace_if_needed(directory / "kt-ssh.cmd", cmd, 0o600)


def _path_prefix(directory: Path | None) -> None:
    global _BIN_PREFIX
    current = os.environ.get("PATH", "")
    if _BIN_PREFIX is not None:
        if current == _BIN_PREFIX:
            current = ""
        elif current.startswith(_BIN_PREFIX + os.pathsep):
            current = current[len(_BIN_PREFIX) + 1 :]
        _BIN_PREFIX = None
        os.environ["PATH"] = current
    if directory is not None:
        wanted = str(directory)
        if not any(
            os.path.normcase(entry) == os.path.normcase(wanted)
            for entry in current.split(os.pathsep)
        ):
            os.environ["PATH"] = wanted + (os.pathsep + current if current else "")
            _BIN_PREFIX = wanted


def refresh_environment(scope: Scope, fleet: Fleet, values: dict[str, str]) -> None:
    with _LOCK:
        if scope.multi_user:
            _apply({})
            _path_prefix(None)
            return
        directory = scope.config_root / "kohaku-fleet" / "bin"
        install_wrappers(directory)
        _path_prefix(directory)
        _apply(environment(fleet, values, False))


def ssh_environment(fleet: Fleet) -> dict[str, str]:
    result = os.environ.copy()
    for entry in fleet.credentials:
        for name in (entry.env_name, *entry.aliases):
            result.pop(name, None)
    return result
