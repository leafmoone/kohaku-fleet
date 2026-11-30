from __future__ import annotations

import argparse
import base64
import logging
import shlex
import subprocess
import sys
from threading import Thread
from typing import BinaryIO

from .models import Fleet, FleetError, Node, Scope, scope_for
from .runtime_env import node_ssh_environment
from .ssh_manager import export_script, ssh_args
from .vault import Vault, environment, load_fleet

LOG = logging.getLogger(__name__)
_PRELUDE = 'set +x; IFS= read -r _kf_b64 && _kf_env=$(printf \'%s\' "$_kf_b64" | base64 -d) && eval "$_kf_env" && unset _kf_b64 _kf_env'


def remote_command(node: Node, command: list[str], no_cd: bool, forward: bool) -> str:
    task = command[0] if len(command) == 1 else shlex.join(command)
    clauses = []
    if forward:
        clauses.append(_PRELUDE)
    if node.workdir and not no_cd:
        if node.workdir == "~" or node.workdir.startswith("~/"):
            suffix = node.workdir[2:]
            directory = '"$HOME"/' + shlex.quote(suffix) if suffix else '"$HOME"'
        else:
            directory = shlex.quote(node.workdir)
        clauses.append(f"cd -- {directory}")
    clauses.append("{\n" + task + "\n}")
    return " && ".join(clauses)


def _copy_input(source: BinaryIO, target: BinaryIO) -> None:
    try:
        with target:
            read_chunk = getattr(source, "read1", source.read)
            while chunk := read_chunk(65536):
                target.write(chunk)
                target.flush()
    except BrokenPipeError:
        # The remote command is allowed to stop reading before it exits.
        return
    except OSError as exc:
        LOG.warning("SSH stdin transfer stopped (%s)", type(exc).__name__)


def execute(
    scope: Scope,
    fleet: Fleet,
    node: Node,
    command: list[str],
    no_cd: bool,
    values: dict[str, str],
) -> int:
    argv = ssh_args(scope, node) + [
        "-T",
        node.alias,
        remote_command(node, command, no_cd, bool(values)),
    ]
    env = node_ssh_environment(scope, fleet, node, node.password_auth)
    if not values:
        return subprocess.run(argv, env=env, check=False).returncode
    header = base64.b64encode(export_script(values).encode()) + b"\n"
    if len(header) > 65536:
        raise FleetError("Too many credentials to forward in one SSH session")
    process = subprocess.Popen(argv, stdin=subprocess.PIPE, env=env)
    try:
        pipe = process.stdin
        if pipe is None:
            raise OSError("SSH stdin was not created")
        pipe.write(header)
        pipe.flush()
        Thread(target=_copy_input, args=(sys.stdin.buffer, pipe), daemon=True).start()
        return process.wait()
    except BrokenPipeError:
        return process.wait()
    except (OSError, KeyboardInterrupt):
        process.kill()
        process.wait()
        raise


def main() -> int:
    parser = argparse.ArgumentParser(prog="kt-ssh")
    parser.add_argument("--no-cd", action="store_true")
    parser.add_argument("alias")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = list(args.command)
    if command[:1] == ["--no-cd"]:
        args.no_cd = True
        command.pop(0)
    if command[:1] == ["--"]:
        command.pop(0)
    if not command or not any(command):
        parser.error("a remote command is required")
    try:
        scope = scope_for(None, False, None)
        scope.require_ssh()
        fleet = load_fleet(scope)
        node = fleet.node(args.alias)
        return execute(
            scope,
            fleet,
            node,
            command,
            args.no_cd,
            environment(fleet, Vault(scope).values(fleet), True),
        )
    except FleetError as exc:
        print(f"kt-ssh: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except OSError:
        print("kt-ssh: could not run OpenSSH", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
