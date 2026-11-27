from __future__ import annotations

import base64
import binascii
import csv
import hashlib
import hmac
import logging
import os
import re
import shlex
import shutil
import subprocess
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from threading import Timer

import paramiko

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
from .runtime_env import ssh_environment
from .vault import atomic_write

LOG = logging.getLogger(__name__)
_INCLUDE = "Include ~/.ssh/config.d/kohaku-fleet.conf"
_PROBE = (
    "echo __KF_OK__ && (nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu "
    "--format=csv,noheader,nounits 2>/dev/null || true)"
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
                "    StrictHostKeyChecking accept-new",
                "    ServerAliveInterval 30",
                "    ServerAliveCountMax 3",
            )
        )
        if node.identity_file:
            lines.extend(
                (
                    f"    IdentityFile {_quote_config(_identity(scope, node.identity_file).as_posix())}",
                    "    IdentitiesOnly yes",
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


def sync_config(scope: Scope, fleet: Fleet) -> None:
    scope.require_ssh()
    path = managed_path(scope)
    data = render_config(scope, fleet).encode()
    if not fleet.nodes and not path.exists():
        return
    if _read_bytes(path) != data:
        atomic_write(path, data, 0o600)
    if not scope.multi_user:
        _ensure_include(scope)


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


def probe_node(scope: Scope, fleet: Fleet, node: Node) -> Probe:
    scope.require_ssh()
    try:
        args = ssh_args(scope, node) + [
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=6",
            node.alias,
            _PROBE,
        ]
        result = subprocess.run(
            args,
            env=ssh_environment(fleet),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=12,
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
        summary, label = _gpu_summary(output)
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
                scope.ssh_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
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
    known = known_hosts_path(scope)
    alias = fingerprint_alias(scope, node.alias)
    lookup = alias if node.port == 22 else f"[{alias}]:{node.port}"
    try:
        # Copy only matching trust entries; keep the user's known_hosts file intact.
        keys = paramiko.HostKeys(str(known)) if known.is_file() else paramiko.HostKeys()
        established = keys.lookup(alias)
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
                "ConnectTimeout=6",
            ]
            if port:
                args.extend(("-p", str(port)))
            args.extend(
                ("-W", f"{endpoint}:{node.port}", (f"{user}@" if user else "") + host)
            )
            # Paramiko's shell-free ProxyCommand uses shlex to recover this argument list.
            proxy = paramiko.ProxyCommand(shlex.join(args))
        else:
            import socket

            proxy = socket.create_connection((node.host, node.port), timeout=8)
        key_filename = (
            str(identity) if identity is not None and identity.is_file() else None
        )
        client.connect(
            alias,
            port=node.port,
            username=node.user,
            password=password or None,
            key_filename=key_filename,
            allow_agent=not password,
            look_for_keys=not password and key_filename is None,
            sock=proxy,
            timeout=8,
            banner_timeout=8,
            auth_timeout=8,
        )
        return client
    except FleetError:
        client.close()
        if proxy is not None:
            proxy.close()
        raise
    except (OSError, ValueError, paramiko.SSHException):
        client.close()
        if proxy is not None:
            proxy.close()
        raise FleetError(
            "SSH could not authenticate or verify the host; check the connection and credentials",
            502,
        ) from None


def _remote_script(client, lines: str) -> None:
    try:
        transport = client.get_transport()
        if transport is None:
            raise OSError
        with transport.open_session(timeout=8) as channel:
            channel.settimeout(8)
            deadline = time.monotonic() + 15
            watchdog = Timer(15, channel.close)
            watchdog.daemon = True
            watchdog.start()
            try:
                channel.exec_command("sh -s")
                channel.sendall(("set +x\nset -eu\numask 077\n" + lines).encode())
                channel.shutdown_write()
                while not channel.exit_status_ready() and time.monotonic() < deadline:
                    if channel.recv_ready():
                        channel.recv(8192)
                    if channel.recv_stderr_ready():
                        channel.recv_stderr(8192)
                    time.sleep(0.02)
                if not channel.exit_status_ready() or channel.recv_exit_status() != 0:
                    raise OSError
            finally:
                watchdog.cancel()
    except (OSError, paramiko.SSHException):
        raise FleetError("Could not update the remote SSH configuration", 502) from None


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
    if sync_env_file:
        content += _env_script(values)
    try:
        with _connect(scope, fleet, node, password, auth_key, False) as client:
            _remote_script(client, content)
    finally:
        del password
    return Bootstrap(
        str(identity), True, tuple(sorted(values)) if sync_env_file else ()
    )


def sync_remote_env(
    scope: Scope, fleet: Fleet, node: Node, values: dict[str, str]
) -> tuple[str, ...]:
    scope.require_ssh()
    identity = _identity(scope, node.identity_file) if node.identity_file else None
    with _connect(scope, fleet, node, "", identity, True) as client:
        _remote_script(client, _env_script(values))
    return tuple(sorted(values))
