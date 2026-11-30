from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from kohakuterrarium.api.auth.config import load_auth_config
from kohakuterrarium.utils.config_dir import config_dir

_ENV = re.compile(r"[A-Z][A-Z0-9_]{1,63}")
_DANGEROUS = frozenset(
    [
        "PATH",
        "PATHEXT",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "HOME",
        "USERPROFILE",
        "COMSPEC",
        "SHELL",
        "SSH_AUTH_SOCK",
        "SSH_ASKPASS",
        "SSH_ASKPASS_REQUIRE",
        "DISPLAY",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "BASH_ENV",
        "ENV",
        "IFS",
        "CDPATH",
        "ZDOTDIR",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "NODE_OPTIONS",
        "RUBYOPT",
        "PERL5OPT",
        "PS4",
        "PROMPT_COMMAND",
        "SHELLOPTS",
        "BASHOPTS",
        "HOSTALIASES",
        "LOCALDOMAIN",
        "RES_OPTIONS",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "SYSTEMROOT",
        "WINDIR",
        "TMP",
        "TEMP",
        "TMPDIR",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_RUNTIME_DIR",
        "KUBECONFIG",
        "PIP_CONFIG_FILE",
    ]
)
_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
_USER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?\.?", re.ASCII)


class FleetError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True, slots=True)
class Scope:
    multi_user: bool
    user_id: int | None
    is_admin: bool
    config_root: Path
    home: Path

    @property
    def key(self) -> str:
        if not self.multi_user:
            return "shared"
        if type(self.user_id) is not int or self.user_id < 1:
            raise FleetError("Sign in to use Fleet & Vault", 403)
        return f"user-{self.user_id}"

    @property
    def root(self) -> Path:
        return self.config_root / "kohaku-fleet" / self.key

    @property
    def ssh_dir(self) -> Path:
        return self.home / ".ssh"

    @property
    def may_use_ssh(self) -> bool:
        return not self.multi_user or (self.user_id is not None and self.is_admin)

    def require_ssh(self) -> None:
        if not self.may_use_ssh:
            raise FleetError(
                "Only administrators may use the host's SSH resources", 403
            )


def scope_for(user_id: int | None, is_admin: bool, multi_user: bool | None) -> Scope:
    enabled = (
        load_auth_config().multi_user_enabled if multi_user is None else multi_user
    )
    return Scope(enabled, user_id, is_admin, config_dir(), Path.home())


@dataclass(frozen=True, slots=True)
class Credential:
    env_name: str
    label: str = ""
    aliases: tuple[str, ...] = ()
    enabled_local: bool = True
    forward_to_ssh: bool = False
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class Node:
    alias: str
    host: str
    port: int = 22
    user: str = "root"
    identity_file: str = ""
    proxy_jump: str = ""
    workdir: str = ""
    gpu_label: str = ""
    note: str = ""
    active: bool = False
    is_primary: bool = False
    last_status: str = ""
    last_gpu_summary: str = ""
    last_checked_at: str = ""
    password_auth: bool = False


@dataclass(frozen=True, slots=True)
class Fleet:
    credentials: tuple[Credential, ...] = ()
    nodes: tuple[Node, ...] = ()
    pin_prompt_per_session: bool = True

    def node(self, alias: str) -> Node:
        alias = alias_name(alias)
        for node in self.nodes:
            if node.alias == alias:
                return node
        raise FleetError("Unknown Fleet node", 404)

    def credential(self, env: str) -> Credential:
        env = env_name(env)
        for credential in self.credentials:
            if credential.env_name == env:
                return credential
        raise FleetError("Unknown credential", 404)


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def env_name(value: object) -> str:
    if not isinstance(value, str) or not _ENV.fullmatch(value):
        raise FleetError("Invalid environment variable name")
    if value in _DANGEROUS or value.startswith(
        ("KT_", "LD_", "DYLD_", "PYTHON", "BASH_FUNC_")
    ):
        raise FleetError("System environment variables cannot be managed by Fleet")
    return value


def alias_name(value: object) -> str:
    if not isinstance(value, str) or not _ALIAS.fullmatch(value):
        raise FleetError("Invalid SSH alias")
    return value.lower()


def hostname(value: object) -> str:
    if isinstance(value, str):
        candidate = (
            value[1:-1] if value.startswith("[") and value.endswith("]") else value
        )
        if _HOST.fullmatch(candidate):
            return candidate.lower()
        if ":" in candidate and "%" not in candidate:
            try:
                return str(ipaddress.IPv6Address(candidate))
            except ValueError:
                raise FleetError("Invalid SSH host") from None
    raise FleetError("Invalid SSH host")


def username(value: object) -> str:
    if not isinstance(value, str) or not _USER.fullmatch(value):
        raise FleetError("Invalid SSH username")
    return value


def port_number(value: object) -> int:
    if (
        isinstance(value, str)
        and value.isascii()
        and value.isdecimal()
        and len(value) <= 5
    ):
        value = int(value)
    if type(value) is not int or not 1 <= value <= 65535:
        raise FleetError("SSH port must be between 1 and 65535")
    return value


def text_value(value: object, name: str, limit: int) -> str:
    if (
        not isinstance(value, str)
        or len(value) > limit
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise FleetError(f"Invalid {name}")
    return value.strip()


def secret_value(value: object, name: str) -> str:
    if not isinstance(value, str) or len(value) > 16384 or "\x00" in value:
        raise FleetError(f"Invalid {name}")
    return value


def flag(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise FleetError(f"{name} must be a boolean")
    return value


def identity_path(value: object) -> str:
    value = text_value(value, "SSH identity path", 4096)
    if any(c in value for c in ('"', "%", "$", "`")) or value.startswith("-"):
        raise FleetError("Invalid SSH identity path")
    return value.replace("\\", "/")


def host_target(value: str) -> tuple[str, int | None, str | None]:
    if not value or value.count("@") > 1:
        raise FleetError("Invalid SSH destination")
    user, sep, host = value.rpartition("@")
    login = username(user) if sep else None
    port = None
    if host.startswith("["):
        domain, end, remainder = host[1:].partition("]")
        if not end or remainder and not remainder.startswith(":"):
            raise FleetError("Invalid SSH destination")
        if remainder:
            port = port_number(remainder[1:])
    elif host.count(":") == 1:
        domain, port_text = host.split(":")
        port = port_number(port_text)
    else:
        domain = host
    return hostname(domain), port, login


def proxy_target(value: object) -> str:
    value = text_value(value, "SSH jump host", 512)
    if not value:
        return ""
    host, port, user = host_target(value)
    if ":" in host:
        host = f"[{host}]"
    return (f"{user}@" if user else "") + host + (f":{port}" if port else "")


def credential_record(values: dict) -> Credential:
    env = env_name(values.get("env_name"))
    raw = values.get("aliases", ())
    if not isinstance(raw, (tuple, list)) or len(raw) > 32:
        raise FleetError("Aliases must be a list of environment variable names")
    variants = tuple(dict.fromkeys(env_name(item) for item in raw))
    if env in variants:
        raise FleetError(
            "An alias must differ from the primary environment variable name"
        )
    return Credential(
        env,
        text_value(values.get("label", ""), "credential label", 120),
        variants,
        flag(values.get("enabled_local", True), "enabled_local"),
        flag(values.get("forward_to_ssh", False), "forward_to_ssh"),
        text_value(values.get("updated_at", ""), "update timestamp", 40),
    )


def node_record(values: dict) -> Node:
    alias = alias_name(values.get("alias"))
    proxy = proxy_target(values.get("proxy_jump", ""))
    if proxy and host_target(proxy)[0] == alias:
        raise FleetError("An SSH node cannot be its own jump host")
    status = values.get("last_status", "")
    if status not in ("", "online", "offline", "auth_needed"):
        raise FleetError("Invalid SSH status")
    return Node(
        alias,
        hostname(values.get("host")),
        port_number(values.get("port", 22)),
        username(values.get("user", "root")),
        identity_path(values.get("identity_file", "")),
        proxy,
        text_value(values.get("workdir", ""), "remote working directory", 1024),
        text_value(values.get("gpu_label", ""), "GPU label", 120),
        text_value(values.get("note", ""), "node note", 512),
        flag(values.get("active", False), "active"),
        flag(values.get("is_primary", False), "is_primary"),
        str(status),
        text_value(values.get("last_gpu_summary", ""), "GPU summary", 256),
        text_value(values.get("last_checked_at", ""), "check timestamp", 40),
        flag(values.get("password_auth", False), "password_auth"),
    )


def unique_names(credentials: tuple[Credential, ...]) -> None:
    names = set()
    for entry in credentials:
        for name in (entry.env_name, *entry.aliases):
            if name in names:
                raise FleetError(
                    "Environment variable names and aliases must be unique"
                )
            names.add(name)
