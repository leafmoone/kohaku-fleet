from __future__ import annotations

import base64
import binascii
import csv
import hashlib
import hmac
import json
import logging
import os
import re
import shlex
import shutil
import socket
import subprocess
import time
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Timer

import paramiko
from paramiko.auth_strategy import AuthResult, AuthStrategy

from .models import (
    Fleet,
    FleetError,
    Node,
    Scope,
    alias_name,
    host_target,
    identity_path,
    node_record,
    port_number,
    text_value,
    username,
)
from .runtime_env import node_ssh_environment
from .vault import Vault, atomic_write, ensure_private_dir, redact, restrict_windows_acl

LOG = logging.getLogger(__name__)
_INCLUDE = "Include ~/.ssh/config.d/kohaku-fleet.conf"
_CONNECT_TIMEOUT = 20
_AUTH_TIMEOUT = 25
_CHANNEL_TIMEOUT = 25
_STDERR_LIMIT = 128 * 1024
_PROBE = (
    "echo __KF_OK__; "
    "if command -v nvidia-smi >/dev/null 2>&1; then echo __KF_KIND__=NVIDIA; "
    "nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv,noheader,nounits 2>/dev/null; "
    "elif command -v hy-smi >/dev/null 2>&1; then echo __KF_KIND__=HYGON; "
    "hy-smi --showproductname --showmeminfo vram --json 2>/dev/null || hy-smi --showproductname 2>/dev/null || hy-smi 2>/dev/null; "
    "elif command -v rocm-smi >/dev/null 2>&1; then echo __KF_KIND__=ROCM; "
    "rocm-smi --showproductname --showmeminfo vram --json 2>/dev/null || rocm-smi --showproductname 2>/dev/null; "
    "else echo __KF_KIND__=NONE; fi; true"
)
_GPU = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()+/-]{0,90}")
_PUBTYPE = re.compile(
    r"(?:ssh-(?:ed25519|rsa|dss)|ecdsa-sha2-nistp(?:256|384|521)|sk-(?:ssh-ed25519|ecdsa-sha2-nistp256)@openssh\.com)"
)


@dataclass(frozen=True, slots=True)
class Probe:
    status: str
    gpu_summary: str = ""
    gpu_label: str = ""
    detail: str = ""


@dataclass(frozen=True, slots=True)
class Bootstrap:
    identity: str
    key_authorized: bool
    synced_vars: tuple[str, ...]
    env_synced: bool
    detail: str


def _tokens(text: str) -> list[str]:
    scanner = shlex.shlex(text, posix=True)
    scanner.whitespace_split = True
    scanner.commenters = ""
    scanner.escape = ""
    try:
        return list(scanner)
    except ValueError:
        raise FleetError("Invalid SSH quoting") from None


def parse_ssh_command(raw: str) -> dict:
    raw = text_value(raw, "SSH command", 4096)
    args = _tokens(raw)
    if args and args[0].lower() in ("ssh", "ssh.exe"):
        args = args[1:]
    dest, selected = "", {}
    while args:
        arg = args.pop(0)
        if arg.startswith("-"):
            opt, value = arg[:2], arg[2:]
            if opt not in ("-p", "-i", "-l") or opt in selected:
                raise FleetError("Only SSH options -p, -i and -l are supported")
            if not value:
                if not args or args[0].startswith("-"):
                    raise FleetError("Missing SSH option value")
                value = args.pop(0)
            selected[opt] = value
        elif dest:
            raise FleetError("Expected one SSH destination without a remote command")
        else:
            dest = arg
    host, port, user = host_target(dest.removeprefix("ssh://"))
    return {
        "host": host,
        "port": port_number(selected.get("-p", port or 22)),
        "user": username(selected.get("-l", user or "root")),
        "identity_file": identity_path(selected.get("-i", "")),
    }


def managed_path(scope: Scope) -> Path:
    return (
        (scope.root / "ssh_config")
        if scope.multi_user
        else scope.ssh_dir / "config.d" / "kohaku-fleet.conf"
    )


def known_hosts_path(scope: Scope) -> Path:
    return (
        (scope.root / "known_hosts")
        if scope.multi_user
        else scope.ssh_dir / "known_hosts"
    )


def fingerprint_alias(scope: Scope, alias: str) -> str:
    prefix = f"{scope.key}-" if scope.multi_user else ""
    return f"{prefix}{alias}-kohaku-fleet"


def _quote_config(path: str) -> str:
    return '"' + path + '"'


def _identity(scope: Scope, value: str) -> Path:
    if value.startswith("~/"):
        return scope.home / value[2:]
    path = Path(value)
    return path if path.is_absolute() else scope.home / path


def render_config(scope: Scope, fleet: Fleet) -> str:
    lines = ["# Managed by Kohaku Fleet; edit nodes in Fleet & Vault."]
    for node in fleet.nodes:
        lines.extend(
            (
                "",
                f"Host {node.alias}",
                f"    HostName {node.host}",
                f"    Port {node.port}",
                f"    User {node.user}",
                f"    HostKeyAlias {fingerprint_alias(scope, node.alias)}",
                f"    StrictHostKeyChecking {'yes' if node.password_auth else 'accept-new'}",
                "    ServerAliveInterval 30",
                "    ServerAliveCountMax 3",
            )
        )
        if node.identity_file:
            lines.extend(
                (
                    f"    IdentityFile {_quote_config(_identity(scope, node.identity_file).as_posix())}",
                )
            )
            if not node.password_auth:
                lines.append("    IdentitiesOnly yes")
        if node.password_auth:
            lines.extend(
                (
                    "    PreferredAuthentications publickey,keyboard-interactive,password",
                    "    NumberOfPasswordPrompts 1",
                    "    GlobalKnownHostsFile none",
                    "    VerifyHostKeyDNS no",
                )
            )
        if node.proxy_jump:
            lines.append(f"    ProxyJump {node.proxy_jump}")
        lines.append(
            f"    UserKnownHostsFile {_quote_config(known_hosts_path(scope).as_posix())}"
        )
    return "\n".join(lines) + "\n"


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""
    except OSError:
        raise FleetError("Could not read an SSH configuration file", 500) from None


def _ensure_include(scope: Scope) -> None:
    path = scope.ssh_dir / "config"
    data = _read_bytes(path)
    newline = b"\r\n" if b"\r\n" in data else b"\n"
    rule = _INCLUDE.encode()
    bom = b"\xef\xbb\xbf"
    prefix = bom if data.startswith(bom) else b""
    content = data[len(prefix) :]
    if content.splitlines()[:1] == [rule]:
        return
    backup = path.with_name("config.bak-kohaku-fleet")
    if path.exists() and not backup.exists():
        atomic_write(backup, data, 0o600)
    remaining = b"".join(
        line for line in content.splitlines(keepends=True) if line.strip() != rule
    )
    atomic_write(path, prefix + rule + newline + remaining, 0o600)


def _windows_acl_command(exe: Path, args: list[str]) -> bytes:
    try:
        return subprocess.run(
            [str(exe), *args], capture_output=True, check=True, timeout=10
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise FleetError(
            "Could not inspect or repair the OpenSSH config ACL on Windows", 500
        ) from None


def _has_owner_rights(icacls: Path, path: Path) -> bool:
    # Use SDDL so detection does not depend on icacls' display language.
    with TemporaryDirectory(prefix="fleet-acl-") as work:
        descriptor = Path(work) / "acl.txt"
        _windows_acl_command(icacls, [str(path), "/save", str(descriptor)])
        lines = descriptor.read_text(encoding="utf-16-le").splitlines()
    return any(
        re.search(r";;;(?:OW|S-1-3-4)\)", line)
        for line in lines
        if line.startswith("D:")
    )


def _repair_windows_acl(path: Path) -> None:
    windows = os.environ.get("SystemRoot")
    if not windows:
        raise FleetError(
            "Windows system directory is unavailable for OpenSSH config ACL repair", 500
        )
    system = Path(windows) / "System32"
    icacls = system / "icacls.exe"
    if not _has_owner_rights(icacls, path):
        return
    if path.resolve() != path.absolute():
        raise FleetError("Refusing to repair a redirected OpenSSH config path", 500)
    # Do not reset to inheritance: the parent may still grant broad or polluted access.
    restrict_windows_acl(path, path.is_dir())
    if _has_owner_rights(icacls, path):
        raise FleetError(
            "OpenSSH config still inherits OWNER RIGHTS; verify the parent folder ACL",
            500,
        )


def sync_config(scope: Scope, fleet: Fleet) -> None:
    scope.require_ssh()
    path = managed_path(scope)
    data = render_config(scope, fleet).encode()
    if not fleet.nodes and not path.exists():
        return
    if _read_bytes(path) != data:
        atomic_write(path, data, 0o600)
    if not scope.multi_user:
        if os.name == "nt":
            _repair_windows_acl(path.parent)
            _repair_windows_acl(path)
        _ensure_include(scope)
        if os.name == "nt":
            _repair_windows_acl(scope.ssh_dir / "config")


def _matches_host(entry: bytes, names: set[bytes]) -> bool:
    if entry.lower() in names:
        return True
    if not entry.startswith(b"|1|"):
        return False
    try:
        _, _, salt, digest = entry.split(b"|")
        salt_bytes = base64.b64decode(salt, validate=True)
        digest_bytes = base64.b64decode(digest, validate=True)
    except (ValueError, binascii.Error):
        return False
    return any(
        hmac.compare_digest(digest_bytes, hmac.digest(salt_bytes, name, hashlib.sha1))
        for name in names
    )


def clear_managed_fingerprint(scope: Scope, node: Node) -> None:
    scope.require_ssh()
    alias = fingerprint_alias(scope, node.alias)
    names = {alias.encode(), f"[{alias}]:{node.port}".encode()}
    path = known_hosts_path(scope)
    data = _read_bytes(path)
    result = []
    for line in data.splitlines(keepends=True):
        match = re.match(rb"^(\s*)([^#@\s][^\s]*)([ \t].+)$", line.rstrip(b"\r\n"))
        if not match:
            result.append(line)
            continue
        original = match[2].split(b",")
        hosts = [item for item in original if not _matches_host(item, names)]
        if original == hosts:
            result.append(line)
        elif hosts:
            result.append(
                match[1] + b",".join(hosts) + line[len(match[1]) + len(match[2]) :]
            )
    replacement = b"".join(result)
    if replacement != data:
        atomic_write(path, replacement, 0o600)


def list_ssh_pubkeys(scope: Scope) -> list[dict[str, str]]:
    scope.require_ssh()
    return [
        {"name": path.name, "path": str(path), "key_path": str(path.with_suffix(""))}
        for path in sorted(scope.ssh_dir.glob("*.pub"))
        if path.is_file() and not path.is_symlink()
    ]


def _directive(line: str) -> tuple[str, list[str]] | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    match = re.match(r"^([A-Za-z][A-Za-z0-9]*)\s*(?:=\s*|\s+)(.*)$", line)
    if not match:
        return None
    lexer = shlex.shlex(match[2], posix=True)
    lexer.whitespace_split = True
    lexer.escape = ""
    try:
        return match[1].lower(), list(lexer)
    except ValueError:
        LOG.warning("Ignoring an invalid directive in an SSH import")
        return None


def _config_entries(scope: Scope, path: Path, seen: set[Path]):
    path = path.resolve()
    if path in seen or path == managed_path(scope).resolve() or len(seen) >= 64:
        return
    seen.add(path)
    hosts = None
    for line in _read_bytes(path).decode("utf-8-sig", errors="replace").splitlines():
        directive = _directive(line)
        if directive is None:
            continue
        key, values = directive
        if key in ("host", "match"):
            hosts = values if key == "host" else []
            yield key, values
        elif key == "include" and hosts is None:
            for pattern in values:
                target = Path(pattern)
                if pattern.startswith("~/"):
                    target = scope.home / pattern[2:]
                elif not target.is_absolute():
                    target = scope.ssh_dir / target
                try:
                    from glob import glob

                    for included in sorted(glob(str(target))):
                        candidate = Path(included)
                        if candidate.is_file():
                            yield from _config_entries(scope, candidate, seen)
                except OSError:
                    LOG.warning("Could not expand an SSH include")
                yield "match", []
        elif (
            key in ("hostname", "user", "port", "identityfile", "proxyjump") and values
        ):
            yield key, values


def import_ssh_config(scope: Scope, fleet: Fleet) -> tuple[Node, ...]:
    scope.require_ssh()
    records: dict[str, dict] = {}
    current: list[str] = []
    mapping = {
        "hostname": "host",
        "user": "user",
        "port": "port",
        "identityfile": "identity_file",
        "proxyjump": "proxy_jump",
    }
    existing = {node.alias for node in fleet.nodes}
    for key, values in _config_entries(scope, scope.ssh_dir / "config", set()):
        if key in ("host", "match"):
            current = []
            for pattern in values if key == "host" else ():
                try:
                    alias = alias_name(pattern)
                except FleetError:
                    continue
                if alias not in existing:
                    current.append(alias)
                    records.setdefault(alias, {"alias": alias})
        elif key in mapping:
            for alias in current:
                records[alias].setdefault(
                    mapping[key], values[0] if values[0].lower() != "none" else ""
                )
    nodes = []
    for alias, record in records.items():
        try:
            nodes.append(
                node_record(
                    {
                        "host": alias,
                        "user": os.environ.get("USERNAME")
                        or os.environ.get("USER")
                        or "root",
                    }
                    | record
                )
            )
        except FleetError:
            LOG.warning(
                "Ignoring an SSH config entry that Fleet cannot safely represent"
            )
    return tuple(nodes)


def _executable(name: str) -> str:
    file = name + (".exe" if os.name == "nt" else "")
    for raw in os.environ.get("PATH", os.defpath).split(os.pathsep):
        directory = Path(raw.strip('"'))
        if directory.is_absolute() and (path := shutil.which(str(directory / file))):
            return path
    raise FileNotFoundError(name)


def ssh_args(scope: Scope, node: Node) -> list[str]:
    scope.require_ssh()
    path = (
        scope.ssh_dir / "config"
        if node.proxy_jump and not scope.multi_user
        else managed_path(scope)
    )
    if not path.is_file():
        raise FleetError(
            "Fleet SSH config is missing; re-save the node before connecting", 409
        )
    return [_executable("ssh"), "-F", str(path)]


def _gpu_summary(output: str) -> tuple[str, str]:
    seen = Counter()
    used = total = 0
    for row in csv.reader(output.splitlines()):
        if len(row) != 4 or not _GPU.fullmatch(gpu := row[0].strip()):
            continue
        try:
            gpu_used, gpu_total = int(row[1]), int(row[2])
        except ValueError:
            continue
        if 0 <= gpu_used <= gpu_total <= 100_000_000 and gpu_total:
            seen[gpu] += 1
            used += gpu_used
            total += gpu_total
    if not seen:
        return "", ""
    names = ", ".join(f"{count}x {name}" for name, count in seen.items())
    short = ", ".join(
        f"{count}x {name.removeprefix('NVIDIA ').removeprefix('GeForce ')}"
        for name, count in seen.items()
    )
    return (
        f"{names} · {used / (1024 * sum(seen.values())):.1f}/{total / (1024 * sum(seen.values())):.1f} GB"[
            :256
        ],
        short[:120],
    )


def _accelerator_summary(kind: str, output: str) -> tuple[str, str]:
    if kind == "NVIDIA":
        return _gpu_summary(output)
    if kind not in ("HYGON", "ROCM"):
        return "", ""

    def model(value: object) -> str:
        value = str(value).strip()
        dcu = re.search(
            r"\b(?:DCU[ -]+)?((?:K|Z)\d{3}[A-Z0-9_\-]*)\b", value, re.IGNORECASE
        )
        if kind == "HYGON" and dcu:
            return f"Hygon DCU {dcu[1].upper()}"
        if (
            not value
            or not _GPU.fullmatch(value)
            or value.lower() in ("n/a", "unknown")
        ):
            return ""
        return value

    try:
        rows = json.loads(output)
    except ValueError:
        rows = {}
    cards = (
        rows.items()
        if isinstance(rows, dict)
        else enumerate(rows)
        if isinstance(rows, list)
        else ()
    )
    names: Counter[str] = Counter()
    memory = []
    for card, row in cards:
        if not isinstance(row, dict) or (
            isinstance(card, str)
            and not re.fullmatch(
                r"(?:card|gpu|dcu|device)[ _-]*\d+|\d+", card, re.IGNORECASE
            )
        ):
            continue
        fields = {str(k).lower(): v for k, v in row.items()}
        name = next(
            (
                name
                for k in (
                    "card model",
                    "card series",
                    "product name",
                    "device name",
                    "name",
                )
                if (name := model(fields.get(k, "")))
            ),
            "",
        )
        if not name:
            continue
        names[name] += 1
        try:
            used = int(fields["vram total used memory (b)"])
            total = int(fields["vram total memory (b)"])
        except (KeyError, ValueError, TypeError):
            continue
        if 0 <= used <= total and total > 0:
            memory.append((used, total))
    if not names:
        detected = {}
        for line in output.splitlines():
            card = re.search(
                r"(?:card|gpu|dcu|device)\s*\[?(\d+)\]?", line, re.IGNORECASE
            )
            match = re.search(
                r"\b(?:(?:Hygon\s+)?DCU\s+)?(?:K|Z)\d{3}[A-Z0-9_-]*\b",
                line,
                re.IGNORECASE,
            )
            if match and (name := model(match[0])):
                detected[card[1] if card else f"line-{len(detected)}"] = name
            elif (
                card
                and (
                    match := re.search(
                        r"(?:Card series|Card model|Product Name)\s*:\s*(.+)$",
                        line,
                        re.IGNORECASE,
                    )
                )
                and (name := model(match[1]))
            ):
                detected[card[1]] = name
        names.update(detected.values())
    summary = ", ".join(f"{count}x {name}" for name, count in names.items())
    label = summary.replace("Hygon ", "")[:120]
    if memory and len(memory) == names.total():
        used_gb, total_gb = (
            sum(bytes_) / 1024**3 for bytes_ in zip(*memory, strict=True)
        )
        summary += f" · {used_gb:.1f}/{total_gb:.1f} GB"
    return summary[:256], label


def probe_node(
    scope: Scope, fleet: Fleet, node: Node, allow_password: bool = True
) -> Probe:
    scope.require_ssh()
    use_password = (
        allow_password
        and not scope.multi_user
        and node.password_auth
        and Vault(scope).has_node_password(node.alias)
    )
    try:
        options = (
            [
                "-o",
                "BatchMode=no",
                "-o",
                "NumberOfPasswordPrompts=1",
                "-o",
                "ConnectTimeout=18",
            ]
            if use_password
            else [
                "-o",
                "BatchMode=yes",
                "-o",
                "PreferredAuthentications=publickey",
                "-o",
                "ConnectTimeout=8",
                "-o",
                "StrictHostKeyChecking=accept-new",
            ]
        )
        if not use_password and node.identity_file:
            options += ["-o", "IdentitiesOnly=yes"]
        args = ssh_args(scope, node) + ["-T", *options, node.alias, _PROBE]
        result = subprocess.run(
            args,
            env=node_ssh_environment(scope, fleet, node, use_password),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=25 if use_password else 12,
            check=False,
        )
    except FileNotFoundError:
        return Probe("offline", detail="OpenSSH is not installed")
    except (OSError, subprocess.TimeoutExpired):
        return Probe(
            "offline", detail="SSH connection timed out or could not be started"
        )
    _, sep, output = result.stdout.partition("__KF_OK__\n")
    if result.returncode == 0 and sep:
        marker = re.search(
            r"^__KF_KIND__=(NVIDIA|HYGON|ROCM|NONE)\s*$", output, re.MULTILINE
        )
        summary, label = (
            _accelerator_summary(marker[1], output[marker.end() :].lstrip())
            if marker
            else _gpu_summary(output)
        )
        return Probe("online", summary, label, "SSH connection succeeded")
    notice = result.stderr.casefold()
    if (
        "permission denied" in notice
        or "authentication failed" in notice
        or "no supported authentication" in notice
    ):
        return Probe("auth_needed", detail="SSH authentication is required")
    if (
        "host key verification failed" in notice
        or "identification has changed" in notice
    ):
        return Probe("offline", detail="SSH host key could not be verified")
    return Probe("offline", detail="SSH connection failed")


def _public_key(scope: Scope, chosen: str) -> tuple[Path, str]:
    if chosen:
        path = _identity(scope, identity_path(chosen))
    else:
        path = scope.ssh_dir / "id_ed25519.pub"
        if not path.is_file():
            key = scope.ssh_dir / "id_ed25519_kohaku_fleet"
            path = key.with_suffix(".pub")
            if not path.is_file():
                if key.exists():
                    raise FleetError(
                        "Fleet key pair is incomplete; choose an existing public key",
                        409,
                    )
                ensure_private_dir(scope.ssh_dir)
                try:
                    subprocess.run(
                        [
                            _executable("ssh-keygen"),
                            "-q",
                            "-t",
                            "ed25519",
                            "-N",
                            "",
                            "-f",
                            str(key),
                        ],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        check=True,
                        timeout=15,
                    )
                except (OSError, subprocess.SubprocessError):
                    raise FleetError(
                        "Could not generate an SSH key pair", 502
                    ) from None
    if (
        path.suffix.lower() != ".pub"
        or not path.is_file()
        or path.is_symlink()
        or not path.resolve().is_relative_to(scope.ssh_dir.resolve())
    ):
        raise FleetError("Choose a public .pub key from the host SSH directory")
    fields = _read_bytes(path).decode("utf-8", errors="replace").split()
    if len(fields) < 2 or not _PUBTYPE.fullmatch(fields[0]) or len(fields[1]) > 32768:
        raise FleetError("Invalid SSH public key")
    try:
        paramiko.PKey.from_type_string(
            fields[0], base64.b64decode(fields[1], validate=True)
        )
    except (ValueError, binascii.Error, paramiko.SSHException):
        raise FleetError("Invalid SSH public key") from None
    return path.with_suffix(""), f"{fields[0]} {fields[1]}"


def export_script(values: dict[str, str]) -> str:
    return "".join(
        f"export {name}={shlex.quote(value)}\n"
        for name, value in sorted(values.items())
    )


def _append_shell_line(path: str, line: str) -> str:
    q = shlex.quote(line)
    return f"touch {path}\ngrep -Fxq -- {q} {path} || printf '\\n%s\\n' {q} >> {path}\n"


def _env_script(values: dict[str, str]) -> str:
    payload = shlex.quote(export_script(values))
    source = '[ ! -r "$HOME/.config/kohaku_env.sh" ] || . "$HOME/.config/kohaku_env.sh"'
    return (
        'mkdir -p "$HOME/.config"\n'
        'env_tmp=$(mktemp "$HOME/.config/.kohaku_env.XXXXXXXX")\n'
        "trap 'rm -f -- \"$env_tmp\"' EXIT HUP INT TERM\n"
        'chmod 600 "$env_tmp"\n'
        f"printf '%s' {payload} > \"$env_tmp\"\n"
        'mv -f -- "$env_tmp" "$HOME/.config/kohaku_env.sh"\n'
        + _append_shell_line('"$HOME/.bashrc"', source)
    )


class _RememberNewKey(paramiko.AutoAddPolicy):
    def __init__(self, path: Path, alias: str) -> None:
        self.path = path
        self.alias = alias

    def missing_host_key(self, client, hostname, key) -> None:
        current = _read_bytes(self.path)
        line = f"{self.alias} {key.get_name()} {key.get_base64()}\n".encode()
        atomic_write(
            self.path,
            current.rstrip(b"\r\n") + (b"\n" if current else b"") + line,
            0o600,
        )
        super().missing_host_key(client, hostname, key)


def _timed_out(exc: BaseException) -> bool:
    cause: BaseException | None = exc
    seen = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, TimeoutError):
            return True
        if isinstance(cause, paramiko.SSHException) and str(cause).lower().rstrip(
            "."
        ) in {
            "authentication timeout",
            "timeout opening channel",
        }:
            return True
        cause = cause.__cause__ or (
            None if cause.__suppress_context__ else cause.__context__
        )
    return False


def _auth_budget(transport: paramiko.Transport, deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    transport.auth_timeout = remaining


def _password_answers(password: str, prompts: list[tuple[str, bool]]) -> list[str]:
    for prompt, echo in prompts:
        label = prompt.casefold()
        if echo or re.search(
            r"\b(?:otp|mfa|2fa|totp|token|(?:security|verification) code|one[- ]time|passcode)\b|验证码|驗證碼",
            label,
        ):
            raise paramiko.AuthenticationException(
                "SSH requested a non-password authentication factor"
            )
    return [password for _ in prompts]


class _PasswordAuth(AuthStrategy):
    def __init__(self, user: str, password: str) -> None:
        super().__init__(ssh_config=paramiko.SSHConfig())
        self._user = user
        self._password = password

    def authenticate(self, transport: paramiko.Transport) -> AuthResult:
        password = self._password
        self._password = ""
        deadline = time.monotonic() + _AUTH_TIMEOUT
        try:
            _auth_budget(transport, deadline)
            methods = transport.auth_password(self._user, password, fallback=False)
        except paramiko.BadAuthenticationType as exc:
            methods = exc.allowed_types
            if "keyboard-interactive" not in methods:
                raise
        except paramiko.AuthenticationException as exc:
            if _timed_out(exc) or not transport.is_active():
                raise
            # A normal password rejection does not retain the allowed methods in Paramiko.
            try:
                _auth_budget(transport, deadline)
                methods = transport.auth_none(self._user)
            except paramiko.BadAuthenticationType as advertised:
                methods = advertised.allowed_types
            except paramiko.AuthenticationException as discovery:
                if _timed_out(discovery):
                    raise
                raise exc from None
            if "keyboard-interactive" not in methods:
                raise
        if transport.is_authenticated():
            return AuthResult(strategy=self)
        if "keyboard-interactive" in methods:
            _auth_budget(transport, deadline)
            transport.auth_interactive(
                self._user,
                lambda _title, _instructions, prompts: _password_answers(
                    password, prompts
                ),
            )
        if not transport.is_authenticated():
            raise paramiko.AuthenticationException("Incomplete password authentication")
        return AuthResult(strategy=self)


def _connect_failure(exc: Exception) -> FleetError:
    if isinstance(exc, paramiko.BadHostKeyException):
        return FleetError(
            "SSH host key mismatch in known_hosts; verify the server fingerprint", 409
        )
    if _timed_out(exc):
        return FleetError(
            "SSH connection or container gateway timed out (20s); check host, port, and container status",
            504,
        )
    if isinstance(exc, paramiko.AuthenticationException) or (
        isinstance(exc, paramiko.SSHException)
        and str(exc) == "No authentication methods available"
    ):
        return FleetError(
            "SSH authentication rejected by remote host (check username/password or container state)",
            401,
        )
    return FleetError(
        f"SSH transport failed ({type(exc).__name__}); check host, port, and network",
        502,
    )


def _node_host_keys(scope: Scope, node: Node) -> Mapping[str, paramiko.PKey]:
    path = known_hosts_path(scope)
    keys = paramiko.HostKeys(str(path)) if path.is_file() else paramiko.HostKeys()
    alias = fingerprint_alias(scope, node.alias)
    pinned = keys.lookup(alias) or keys.lookup(f"[{alias}]:{node.port}")
    return dict(pinned.items()) if pinned else {}


def trusted_node_key(scope: Scope, node: Node) -> bool:
    return bool(_node_host_keys(scope, node))


def _connect(
    scope: Scope,
    fleet: Fleet,
    node: Node,
    password: str,
    identity: Path | None,
    strict: bool,
):
    client = paramiko.SSHClient()
    proxy = None
    handshake_started = None
    known = known_hosts_path(scope)
    alias = fingerprint_alias(scope, node.alias)
    lookup = alias if node.port == 22 else f"[{alias}]:{node.port}"
    try:
        # Copy only matching trust entries; keep the user's known_hosts file intact.
        established = _node_host_keys(scope, node)
        if established:
            for kind, key in established.items():
                client.get_host_keys().add(lookup, kind, key)
        elif strict:
            raise FleetError(
                "Verify the SSH host key with OpenSSH before sending a password or credentials",
                409,
            )
        else:
            client.set_missing_host_key_policy(_RememberNewKey(known, alias))
        if node.proxy_jump:
            host, port, user = host_target(node.proxy_jump)
            endpoint = f"[{node.host}]" if ":" in node.host else node.host
            args = ssh_args(scope, node) + [
                "-o",
                "BatchMode=yes",
                "-o",
                f"ConnectTimeout={_CONNECT_TIMEOUT}",
            ]
            if port:
                args.extend(("-p", str(port)))
            args.extend(
                ("-W", f"{endpoint}:{node.port}", (f"{user}@" if user else "") + host)
            )
            # Paramiko's shell-free ProxyCommand uses shlex to recover this argument list.
            proxy = paramiko.ProxyCommand(shlex.join(args))
        else:
            proxy = socket.create_connection(
                (node.host, node.port), timeout=_CONNECT_TIMEOUT
            )
        connection = {
            "port": node.port,
            "username": node.user,
            "sock": proxy,
            "timeout": _CONNECT_TIMEOUT,
            "banner_timeout": _CONNECT_TIMEOUT,
            "auth_timeout": _AUTH_TIMEOUT,
            "channel_timeout": _CHANNEL_TIMEOUT,
        }
        handshake_started = time.monotonic()
        if password:
            client.connect(
                alias, **connection, auth_strategy=_PasswordAuth(node.user, password)
            )
        else:
            key_filename = (
                str(identity) if identity is not None and identity.is_file() else None
            )
            client.connect(
                alias,
                **connection,
                key_filename=key_filename,
                allow_agent=True,
                look_for_keys=key_filename is None,
            )
        return client
    except (FleetError, OSError, ValueError, EOFError, paramiko.SSHException) as exc:
        client.close()
        if proxy is not None:
            proxy.close()
        if isinstance(exc, FleetError):
            raise
        if (
            handshake_started is not None
            and isinstance(exc, paramiko.SSHException)
            and str(exc) == "No existing session"
            and time.monotonic() - handshake_started >= _CONNECT_TIMEOUT
        ):
            # Paramiko can return from key exchange at its deadline without setting a key.
            raise _connect_failure(TimeoutError()) from None
        raise _connect_failure(exc) from None


def _stderr_summary(stderr: bytearray, secrets: dict[str, str]) -> str:
    data = bytes(stderr)
    if len(data) == _STDERR_LIMIT:
        data = data.rpartition(b"\n")[0]
    output = data.decode("utf-8", errors="replace")
    patterns = {value for value in secrets.values() if value}
    patterns.update(shlex.quote(value) for value in tuple(patterns))
    summary = redact(output, {str(i): value for i, value in enumerate(patterns)})
    summary = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", summary)
    summary = "".join(char for char in summary if char.isprintable() or char.isspace())
    summary = " ".join(summary.split())
    normalized = {str(i): " ".join(value.split()) for i, value in enumerate(patterns)}
    return redact(summary, normalized)[:160]


def _drain_stderr(channel: paramiko.Channel, stderr: bytearray) -> None:
    # Preserve a bounded prefix, but still drain the channel to unblock the server.
    for _ in range(32):
        if not channel.recv_stderr_ready():
            break
        chunk = channel.recv_stderr(8192)
        stderr.extend(chunk[: _STDERR_LIMIT - len(stderr)])


def _remote_script(
    client: paramiko.SSHClient, lines: str, secrets: dict[str, str]
) -> None:
    stderr = bytearray()
    expired = Event()
    try:
        transport = client.get_transport()
        if transport is None:
            raise OSError
        with transport.open_session(timeout=_CHANNEL_TIMEOUT) as channel:
            channel.settimeout(_CHANNEL_TIMEOUT)
            deadline = time.monotonic() + _CHANNEL_TIMEOUT

            def close_on_timeout() -> None:
                expired.set()
                channel.close()

            watchdog = Timer(_CHANNEL_TIMEOUT, close_on_timeout)
            watchdog.daemon = True
            watchdog.start()
            try:
                channel.exec_command("sh -s")
                channel.sendall(("set +x\nset -eu\numask 077\n" + lines).encode())
                channel.shutdown_write()
                while not channel.exit_status_ready() and time.monotonic() < deadline:
                    if channel.recv_ready():
                        channel.recv(8192)
                    _drain_stderr(channel, stderr)
                    time.sleep(0.02)
                if expired.is_set() or not channel.exit_status_ready():
                    raise TimeoutError
                if channel.recv_exit_status() != 0:
                    raise OSError
            except (OSError, EOFError, paramiko.SSHException):
                _drain_stderr(channel, stderr)
                raise
            finally:
                watchdog.cancel()
    except (OSError, EOFError, paramiko.SSHException) as exc:
        if expired.is_set() or _timed_out(exc):
            raise FleetError(
                "SSH remote channel or setup command timed out (25s); check container status",
                504,
            ) from None
        summary = _stderr_summary(stderr, secrets)
        detail = "Could not update the remote SSH configuration"
        raise FleetError(
            f"{detail}: {summary}" if summary else f"{detail} ({type(exc).__name__})",
            502,
        ) from None


def bootstrap_node(
    scope: Scope,
    fleet: Fleet,
    node: Node,
    password: str,
    pubkey_path: str,
    sync_env_file: bool,
    values: dict[str, str],
) -> Bootstrap:
    scope.require_ssh()
    identity, public_key = _public_key(scope, pubkey_path)
    auth_key = _identity(scope, node.identity_file) if node.identity_file else None
    content = (
        'mkdir -p "$HOME/.ssh"\nchmod 700 "$HOME/.ssh"\n'
        'touch "$HOME/.ssh/authorized_keys"\nchmod 600 "$HOME/.ssh/authorized_keys"\n'
        + _append_shell_line('"$HOME/.ssh/authorized_keys"', public_key)
    )
    secrets = (
        Vault(scope).redaction_secrets(fleet) | values | {"SSH password": password}
    )
    key_written, env_synced = False, False
    notices = []
    with _connect(scope, fleet, node, password, auth_key, False) as client:
        try:
            _remote_script(client, content, secrets)
            key_written = True
        except FleetError as exc:
            if not password or exc.status != 502:
                raise
            notices.append(str(exc))
        if sync_env_file:
            try:
                _remote_script(client, _env_script(values), secrets)
                env_synced = True
            except FleetError as exc:
                notices.append(str(exc))
    return Bootstrap(
        str(identity),
        key_written,
        tuple(sorted(values)) if env_synced else (),
        env_synced,
        "; ".join(notices),
    )


def sync_remote_env(
    scope: Scope,
    fleet: Fleet,
    node: Node,
    values: dict[str, str],
    *,
    password: str | None = None,
    secrets: dict[str, str] | None = None,
) -> tuple[str, ...]:
    scope.require_ssh()
    identity = _identity(scope, node.identity_file) if node.identity_file else None
    if identity is not None and not identity.is_file():
        identity = None
    if password is None:
        password = (
            Vault(scope).get_node_password(node.alias) if node.password_auth else ""
        )
    if secrets is None:
        secrets = Vault(scope).redaction_secrets(fleet)
    try:
        client = _connect(
            scope, fleet, node, password if identity is None else "", identity, True
        )
    except FleetError as exc:
        if not password or identity is None or exc.status != 401:
            raise
        client = _connect(scope, fleet, node, password, None, True)
    with client:
        _remote_script(
            client, _env_script(values), secrets | values | {"SSH password": password}
        )
    return tuple(sorted(values))
