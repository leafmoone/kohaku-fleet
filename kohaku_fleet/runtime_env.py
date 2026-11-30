from __future__ import annotations

import io
import json
import os
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from zipfile import ZipFile, ZipInfo

import kohakuterrarium

from .models import Fleet, FleetError, Node, Scope
from .vault import Vault, atomic_write, environment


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


def _replace_if_needed(path: Path, data: bytes, mode: int) -> None:
    if not path.is_file() or path.read_bytes() != data:
        atomic_write(path, data, mode)
    elif os.name != "nt" and path.stat().st_mode & 0o777 != mode:
        path.chmod(mode)


def _clean_path(path: str | Path) -> str:
    text = str(Path(path).resolve())
    for prefix in ("\\\\?\\", "//?/", "\\\\.\\", "//./"):
        if text.startswith(prefix):
            return text[len(prefix) :]
    return text


def install_wrappers(directory: Path) -> None:
    executable = Path(_clean_path(sys.executable)).as_posix()
    package = Path(_clean_path(Path(__file__).resolve().parent.parent)).as_posix()
    runtime = Path(
        _clean_path(Path(kohakuterrarium.__file__).resolve().parent.parent)
    ).as_posix()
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
    for name, module in (("kt-ssh", "cli_ssh"), ("kt-ssh-askpass", "cli_askpass")):
        _replace_if_needed(
            directory / name, posix.replace("cli_ssh", module).encode(), 0o700
        )
        _replace_if_needed(
            directory / (name + ".cmd"), cmd.replace("cli_ssh", module).encode(), 0o600
        )


def _windows_askpass(path: Path) -> None:
    # A remote prompt must reach Python as argv, without cmd.exe interpreting it.
    from importlib import import_module

    try:
        ScriptMaker = import_module("distlib.scripts").ScriptMaker
    except ImportError:
        try:
            from pip._vendor.distlib.scripts import ScriptMaker
        except ImportError:
            raise FleetError(
                "The Windows SSH password bridge requires distlib", 500
            ) from None
    executable = _clean_path(sys.executable)
    roots = [
        _clean_path(Path(__file__).resolve().parent.parent),
        _clean_path(Path(kohakuterrarium.__file__).resolve().parent.parent),
    ]
    request = f"import sys\nsys.path[:0] = {roots!r}\nfrom kohaku_fleet.cli_askpass import main\nraise SystemExit(main())\n"
    source = io.BytesIO()
    with ZipFile(source, "w") as archive:
        archive.writestr(ZipInfo("__main__.py"), request)
    launcher = ScriptMaker(None, None)._get_launcher("t")
    _replace_if_needed(
        path, launcher + f'#!"{executable}" -I\n'.encode() + source.getvalue(), 0o700
    )


def askpass_settings(scope: Scope, display: str | None) -> dict[str, str]:
    directory = scope.config_root / "kohaku-fleet" / "bin"
    if os.name == "nt":
        path = directory / "kt-ssh-askpass.exe"
        _windows_askpass(path)
    else:
        path = directory / "kt-ssh-askpass"
        if not path.is_file():
            install_wrappers(directory)
    settings = {"SSH_ASKPASS": str(path), "SSH_ASKPASS_REQUIRE": "force"}
    if display is None:
        settings["DISPLAY"] = "kohaku-fleet:0"
    return settings


def _original_display() -> str | None:
    current = os.environ.get("DISPLAY")
    tracked = _INJECTED_ENV.get("DISPLAY")
    return tracked.before if tracked and tracked.value == current else current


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


def refresh_environment(
    scope: Scope, fleet: Fleet, values: dict[str, str], has_password_nodes: bool = False
) -> None:
    with _LOCK:
        if scope.multi_user:
            _apply({})
            _path_prefix(None)
            return
        directory = scope.config_root / "kohaku-fleet" / "bin"
        install_wrappers(directory)
        _path_prefix(directory)
        injected = environment(fleet, values, False)
        if has_password_nodes:
            injected.update(askpass_settings(scope, _original_display()))
        _apply(injected)


def refresh_vault_environment(scope: Scope, fleet: Fleet, vault: Vault) -> None:
    if scope.multi_user:
        refresh_environment(scope, fleet, {})
        return
    passwords = any(
        node.password_auth and vault.has_node_password(node.alias)
        for node in fleet.nodes
    )
    refresh_environment(scope, fleet, vault.values(fleet), passwords)


def ssh_environment(fleet: Fleet) -> dict[str, str]:
    result = os.environ.copy()
    for entry in fleet.credentials:
        for name in (entry.env_name, *entry.aliases):
            result.pop(name, None)
    result.pop("_KF_SSH_ALIAS", None)
    result.pop("_KF_SSH_TARGET", None)
    return result


def node_ssh_environment(
    scope: Scope, fleet: Fleet, node: Node, enable: bool
) -> dict[str, str]:
    result = ssh_environment(fleet)
    if enable and not scope.multi_user:
        result.update(askpass_settings(scope, result.get("DISPLAY")))
        result["_KF_SSH_ALIAS"] = node.alias
        result["_KF_SSH_TARGET"] = json.dumps(
            [node.user, node.host, node.port], separators=(",", ":")
        )
    return result
