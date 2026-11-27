from __future__ import annotations

import json
import logging
import os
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
    credential_record,
    env_name,
    flag,
    node_record,
    unique_names,
)

LOG = logging.getLogger(__name__)
LOCK = RLock()
_MASK = "••••••••"


def atomic_write(path: Path, data: bytes, mode: int) -> None:
    tmp = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            tmp = Path(stream.name)
            if os.name != "nt":
                tmp.chmod(mode)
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
    atomic_write(
        path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode(), 0o600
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

    def get(self, name: str) -> str:
        name = env_name(name)
        try:
            if self._backend is not None:
                value = self._backend.get_password(self.service, name)
                if value is not None:
                    return value
            value = read_object(self.path).get(name, "")
            if not isinstance(value, str) or "\x00" in value:
                raise FleetError("Stored Fleet credential is invalid", 500)
            return value
        except (KeyringError, OSError, RuntimeError):
            raise FleetError("Could not read the Fleet keychain", 500) from None

    def set(self, name: str, value: str) -> None:
        name = env_name(name)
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
                    if value:
                        fallback[name] = value
                    else:
                        fallback.pop(name, None)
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


def redact(text: str, values: dict[str, str]) -> str:
    for secret in sorted(set(values.values()), key=len, reverse=True):
        if secret:
            text = text.replace(secret, _MASK)
    return text
