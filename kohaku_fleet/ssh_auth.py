"""Paramiko-specific host key and password strategies, loaded only for setup."""

from __future__ import annotations

import re
import time
from pathlib import Path

import paramiko
from paramiko.auth_strategy import AuthResult, AuthStrategy

from .models import FleetError
from .vault import atomic_write

__all__ = ["PasswordAuth", "RememberNewKey", "paramiko", "timed_out"]


class RememberNewKey(paramiko.AutoAddPolicy):
    def __init__(self, path: Path, alias: str) -> None:
        self.path = path
        self.alias = alias

    def missing_host_key(self, client, hostname, key) -> None:
        try:
            current = self.path.read_bytes()
        except FileNotFoundError:
            current = b""
        except OSError:
            raise FleetError("Could not read Fleet SSH host keys", 500) from None
        line = f"{self.alias} {key.get_name()} {key.get_base64()}\n".encode()
        atomic_write(
            self.path,
            current.rstrip(b"\r\n") + (b"\n" if current else b"") + line,
            0o600,
        )
        super().missing_host_key(client, hostname, key)


def timed_out(exc: BaseException) -> bool:
    cause: BaseException | None = exc
    seen = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, TimeoutError) or (
            isinstance(cause, paramiko.SSHException)
            and str(cause).lower().rstrip(".")
            in {"authentication timeout", "timeout opening channel"}
        ):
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
        if echo or re.search(
            r"\b(?:otp|mfa|2fa|totp|token|(?:security|verification) code|one[- ]time|passcode)\b|验证码|驗證碼",
            prompt.casefold(),
        ):
            raise paramiko.AuthenticationException(
                "SSH requested a non-password authentication factor"
            )
    return [password for _ in prompts]


class PasswordAuth(AuthStrategy):
    def __init__(self, user: str, password: str, timeout: int) -> None:
        super().__init__(ssh_config=paramiko.SSHConfig())
        self._user = user
        self._password = password
        self._timeout = timeout

    def authenticate(self, transport: paramiko.Transport) -> AuthResult:
        password = self._password
        self._password = ""
        deadline = time.monotonic() + self._timeout
        try:
            _auth_budget(transport, deadline)
            methods = transport.auth_password(self._user, password, fallback=False)
        except paramiko.BadAuthenticationType as exc:
            methods = exc.allowed_types
            if "keyboard-interactive" not in methods:
                raise
        except paramiko.AuthenticationException as exc:
            if timed_out(exc) or not transport.is_active():
                raise
            try:
                _auth_budget(transport, deadline)
                methods = transport.auth_none(self._user)
            except paramiko.BadAuthenticationType as advertised:
                methods = advertised.allowed_types
            except paramiko.AuthenticationException as discovery:
                if timed_out(discovery):
                    raise
                raise exc from None
            if "keyboard-interactive" not in methods:
                raise
        if not transport.is_authenticated() and "keyboard-interactive" in methods:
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
