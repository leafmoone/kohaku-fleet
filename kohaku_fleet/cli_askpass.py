from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import psutil

from .models import FleetError, Node, Scope, host_target, scope_for
from .ssh_manager import (
    fingerprint_alias,
    known_hosts_path,
    managed_path,
    trusted_node_key,
)
from .vault import Vault, load_fleet

_REFUSE = re.compile(
    r"yes/no|fingerprint|authenticity|passphrase|verification code|one[- ]time|otp|totp|2fa|token",
    re.IGNORECASE,
)
_TARGET = re.compile(r"([A-Za-z0-9_.-]+)@([^\s()'\"]+)")


def _ssh_peer() -> tuple[float, dict[str, str]]:
    # A server can forge keyboard-interactive prompt text. Bind it to the calling OpenSSH process too.
    for parent in psutil.Process().parents()[:7]:
        try:
            executable = Path(parent.exe())
            if executable.stem.casefold() != "ssh":
                continue
            started = parent.create_time()
            argv = parent.cmdline()[1:]
            result = subprocess.run(
                [str(executable), "-G", "-T", *argv],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=4,
                check=False,
            )
        except (psutil.Error, OSError, subprocess.SubprocessError):
            return 0, {}
        if result.returncode:
            return 0, {}
        return started, dict(
            line.split(" ", 1)
            for line in result.stdout.decode("utf-8", errors="replace").splitlines()
            if " " in line
        )
    return 0, {}


def _unchanged_since_connect(scope: Scope, started: float) -> bool:
    for path in (managed_path(scope), scope.ssh_dir / "config"):
        try:
            if path.stat().st_mtime >= started:
                return False
        except FileNotFoundError:
            continue
    return True


def matches(
    scope: Scope, node: Node, target: tuple[str, int | None, str | None]
) -> bool:
    host, port, user = target
    return (
        user == node.user
        and host.casefold()
        in (node.host.casefold(), fingerprint_alias(scope, node.alias).casefold())
        and port in (None, node.port)
    )


def password_for_prompt(
    scope: Scope, prompt: str, context: dict[str, str], peer: dict[str, str]
) -> str:
    if scope.multi_user or context.get("SSH_ASKPASS_PROMPT") == "confirm":
        return ""
    if _REFUSE.search(prompt) or (
        prompt.strip() and not re.search(r"\bpassword\b", prompt, re.IGNORECASE)
    ):
        return ""
    matches_in_prompt = _TARGET.findall(prompt)
    if len(matches_in_prompt) > 1 or ("@" in prompt and not matches_in_prompt):
        return ""
    target = host_target("@".join(matches_in_prompt[0])) if matches_in_prompt else None
    fleet = load_fleet(scope)
    vault = Vault(scope)
    alias = context.get("_KF_SSH_ALIAS", "")
    if alias:
        node = fleet.node(alias)
        expected = context.get("_KF_SSH_TARGET")
        if expected and json.loads(expected) != [node.user, node.host, node.port]:
            return ""
        if (target is not None and not matches(scope, node, target)) or (
            target is None and node.proxy_jump
        ):
            return ""
        choices = [node]
    elif target is not None or prompt.strip():
        # PAM can say only "Password:". Without a target in the prompt the peer must identify it.
        choices = [
            node
            for node in fleet.nodes
            if node.password_auth and (target is None or matches(scope, node, target))
        ]
    else:
        return ""
    for node in choices:
        if not node.password_auth or not trusted_node_key(scope, node):
            continue
        if (
            peer.get("hostname", "").casefold(),
            peer.get("port"),
            peer.get("user"),
            peer.get("hostkeyalias"),
        ) != (
            node.host.casefold(),
            str(node.port),
            node.user,
            fingerprint_alias(scope, node.alias),
        ) or peer.get("stricthostkeychecking") not in ("yes", "true"):
            continue
        if (
            peer.get("userknownhostsfile") != known_hosts_path(scope).as_posix()
            or peer.get("globalknownhostsfile", "none") != "none"
            or peer.get("verifyhostkeydns", "no") not in ("no", "false")
            or peer.get("knownhostscommand", "none") != "none"
        ):
            continue
        password = vault.get_node_password(node.alias)
        if password and not any(char in password for char in "\r\n\x00"):
            return password
    return ""


def main() -> int:
    try:
        scope = scope_for(None, False, None)
        if scope.multi_user:
            return 1
        prompt = sys.argv[1] if len(sys.argv) > 1 else ""
        if _REFUSE.search(prompt):
            return 1
        started, peer = _ssh_peer()
        if not started or not _unchanged_since_connect(scope, started):
            return 1
        password = password_for_prompt(scope, prompt, os.environ.copy(), peer)
        if password and _unchanged_since_connect(scope, started):
            sys.stdout.buffer.write(password.encode("utf-8") + b"\n")
            return 0
    except (FleetError, ValueError, OSError) as exc:
        print(
            f"Fleet SSH password bridge declined ({type(exc).__name__})",
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
