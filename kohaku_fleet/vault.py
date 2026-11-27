from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock

import keyring
from keyring.backends.fail import Keyring as FailedKeyring
from keyring.errors import KeyringError

from .models import (
    Fleet,
    FleetError,
    Scope,
    alias_name,
    credential_record,
    env_name,
    flag,
    node_record,
    secret_value,
    unique_names,
)

LOG = logging.getLogger(__name__)
LOCK = RLock()
_MASK = "••••••••"
_NODE_PREFIX = "__node_ssh_password__:"


def ensure_private_dir(path: Path) -> None:
    if os.name == "nt":
        # Python 3.13's Windows 0700 DACL is not accepted by OpenSSH.
        path.mkdir(parents=True, exist_ok=True)
    else:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)


def restrict_windows_acl(path: Path, inherit: bool) -> None:
    import ctypes
    from ctypes import wintypes

    try:
        whoami = Path(os.environ["SystemRoot"]) / "System32" / "whoami.exe"
        result = subprocess.run(
            [str(whoami), "/user", "/fo", "csv", "/nh"],
            capture_output=True,
            check=True,
            timeout=10,
        )
    except (KeyError, OSError, subprocess.SubprocessError):
        raise FleetError(
            "Could not determine the Windows user for a private Fleet file", 500
        ) from None
    sid = re.search(rb"\bS-1(?:-\d+)+\b", result.stdout)
    if sid is None:
        raise FleetError(
            "Could not determine the Windows user for a private Fleet file", 500
        )
    flags = "OICI" if inherit else ""
    descriptor = "D:P" + "".join(
        f"(A;{flags};FA;;;{principal})"
        for principal in (sid[0].decode("ascii"), "SY", "BA")
    )
    buffer = ctypes.c_void_p()
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    convert = api.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
    ]
    convert.restype = wintypes.BOOL
    set_security = api.SetFileSecurityW
    set_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    set_security.restype = wintypes.BOOL
    free = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    if not convert(descriptor, 1, ctypes.byref(buffer), None):
        raise FleetError("Could not create a private Windows ACL for Fleet", 500)
    try:
        if not set_security(
            str(path), 0x80000004, buffer
        ):  # Protected discretionary ACL only.
            raise FleetError("Could not protect a Fleet file on Windows", 500)
    finally:
        free(buffer)


def atomic_write(path: Path, data: bytes, mode: int) -> None:
    _atomic_write(path, data, mode, False)


def _atomic_write(path: Path, data: bytes, mode: int, protect_windows: bool) -> None:
    tmp = None
    try:
        ensure_private_dir(path.parent)
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            tmp = Path(stream.name)
            if os.name != "nt":
                tmp.chmod(mode)
            elif protect_windows:
                restrict_windows_acl(tmp, False)
            stream.write(data)
        tmp.replace(path)
    except OSError:
        raise FleetError("Could not write Fleet data", 500) from None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def read_object(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as stream:
            value = json.load(stream)
        if not isinstance(value, dict):
            raise TypeError
        return value
    except FileNotFoundError:
        return {}
    except (OSError, TypeError, ValueError):
        raise FleetError("Could not read Fleet data", 500) from None


def _write_json(path: Path, value: dict) -> None:
    _atomic_write(
        path,
        (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode(),
        0o600,
        path.name == "secrets.json",
    )


def load_fleet(scope: Scope) -> Fleet:
    raw = read_object(scope.root / "fleet.json")
    try:
        records = tuple(
            credential_record(entry) for entry in raw.get("credentials", ())
        )
        nodes = tuple(node_record(entry) for entry in raw.get("nodes", ()))
        unique_names(records)
        if len({node.alias for node in nodes}) != len(nodes):
            raise ValueError
        return Fleet(
            records,
            nodes,
            flag(raw.get("pin_prompt_per_session", True), "pin_prompt_per_session"),
        )
    except (AttributeError, TypeError, ValueError, FleetError):
        raise FleetError("Fleet metadata is invalid", 500) from None


def save_fleet(scope: Scope, fleet: Fleet) -> None:
    _write_json(scope.root / "fleet.json", asdict(fleet))


def keychain():
    try:
        backend = keyring.get_keyring()
        if not isinstance(backend, FailedKeyring) and backend.priority > 0:
            return backend
    except (KeyringError, RuntimeError, OSError) as exc:
        LOG.warning("No Fleet keychain available (%s)", type(exc).__name__)
    return None


class Vault:
    def __init__(self, scope: Scope) -> None:
        self.path = scope.root / "secrets.json"
        self.service = f"kohaku-fleet:{scope.key}"
        self._backend = keychain()

    @property
    def backend(self) -> str:
        return "keychain" if self._backend is not None else "file"

    def values(self, fleet: Fleet) -> dict[str, str]:
        return {
            entry.env_name: value
            for entry in fleet.credentials
            if (value := self.get(entry.env_name))
        }

    def node_passwords(self, fleet: Fleet) -> dict[str, str]:
        return {
            node.alias: password
            for node in fleet.nodes
            if (password := self.get_node_password(node.alias))
        }

    def redaction_secrets(self, fleet: Fleet) -> dict[str, str]:
        return self.values(fleet) | {
            _NODE_PREFIX + alias: value
            for alias, value in self.node_passwords(fleet).items()
        }

    def get_node_password(self, alias: str) -> str:
        return self._get(_NODE_PREFIX + alias_name(alias))

    def has_node_password(self, alias: str) -> bool:
        return bool(self.get_node_password(alias))

    def set_node_password(self, alias: str, value: str) -> None:
        value = secret_value(value, "SSH password")
        if "\r" in value or "\n" in value:
            raise FleetError(
                "SSH passwords stored for non-interactive use must be single-line"
            )
        self._set(_NODE_PREFIX + alias_name(alias), value)

    def get(self, name: str) -> str:
        return self._get(env_name(name))

    def _get(self, name: str) -> str:
        try:
            fallback = read_object(self.path) if name.startswith(_NODE_PREFIX) else None
            # A fallback override (including a cleared value) must supersede an older keychain entry.
            if self._backend is not None and (fallback is None or name not in fallback):
                value = self._backend.get_password(self.service, name)
                if value is not None:
                    return value
            value = (fallback if fallback is not None else read_object(self.path)).get(
                name, ""
            )
            if not isinstance(value, str) or "\x00" in value:
                raise FleetError("Stored Fleet credential is invalid", 500)
            return value
        except (KeyringError, OSError, RuntimeError):
            raise FleetError("Could not read the Fleet keychain", 500) from None

    def set(self, name: str, value: str) -> None:
        self._set(env_name(name), value)

    def _set(self, name: str, value: str) -> None:
        with LOCK:
            fallback = read_object(self.path)
            try:
                if self._backend is not None:
                    if value:
                        self._backend.set_password(self.service, name, value)
                    elif self._backend.get_password(self.service, name) is not None:
                        self._backend.delete_password(self.service, name)
                    if name in fallback:
                        del fallback[name]
                        _write_json(self.path, fallback)
                else:
                    if value or name.startswith(_NODE_PREFIX):
                        fallback[name] = value
                    elif name in fallback:
                        del fallback[name]
                    else:
                        return
                    _write_json(self.path, fallback)
            except (KeyringError, OSError, RuntimeError):
                raise FleetError("Could not update the Fleet keychain", 500) from None


def environment(fleet: Fleet, values: dict[str, str], forward: bool) -> dict[str, str]:
    return {
        name: values[entry.env_name]
        for entry in fleet.credentials
        if (entry.forward_to_ssh if forward else entry.enabled_local)
        and values.get(entry.env_name)
        for name in (entry.env_name, *entry.aliases)
    }


def credential_state(fleet: Fleet, values: dict[str, str]) -> list[dict]:
    return [
        asdict(entry)
        | {
            "aliases": list(entry.aliases),
            "has_secret": bool(values.get(entry.env_name)),
            "masked_value": _MASK if values.get(entry.env_name) else "",
        }
        for entry in fleet.credentials
    ]


def redact(text: str, values: Mapping[str, str]) -> str:
    for secret in sorted(set(values.values()), key=len, reverse=True):
        if secret:
            text = text.replace(secret, _MASK)
    return text
