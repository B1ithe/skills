from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import stat
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


IDLE_TIMEOUT_SECONDS = 1800
HEARTBEAT_SECONDS = 60
MAX_MESSAGE_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_OUTPUT_BYTES = 1024 * 1024
BUFFER_SIZE = 65536
PROFILES_SCHEMA_VERSION = 1
PROFILES_FILE_NAME = "profiles.json"
KNOWN_HOSTS_FILE_NAME = "known_hosts"
GITIGNORE_ENTRIES = (
    f"/{PROFILES_FILE_NAME}",
    "/daemon/",
    f"/{KNOWN_HOSTS_FILE_NAME}",
    "/outputs/",
)

AUTH_PASSWORD = "password"
AUTH_PASSWORD_ENV = "password-env"
AUTH_IDENTITY_FILE = "identity-file"
AUTH_AGENT = "agent"
VALID_AUTH_MODES = (AUTH_PASSWORD, AUTH_PASSWORD_ENV, AUTH_IDENTITY_FILE, AUTH_AGENT)

HOST_KEY_ACCEPT_NEW = "accept-new"
HOST_KEY_STRICT = "strict"
HOST_KEY_AUTO = "auto"
VALID_HOST_KEY_POLICIES = (HOST_KEY_ACCEPT_NEW, HOST_KEY_STRICT, HOST_KEY_AUTO)

_ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class SSHSkillError(Exception):
    pass


class DependencyError(SSHSkillError):
    pass


class DaemonUnavailableError(SSHSkillError):
    """Raised when the local daemon could not be reached before any request was sent."""


class DaemonUncertainError(SSHSkillError):
    """Raised when a request was sent to the daemon but the outcome is uncertain."""


class RemoteChannelOpenError(SSHSkillError):
    """Raised when opening a remote SSH channel fails before a command is sent."""


@dataclass
class ProjectProfile:
    name: str
    hostname: str
    username: str
    auth: str
    password: str | None = field(default=None, repr=False)
    password_env: str | None = None
    identity_file: str | None = None
    passphrase_env: str | None = None
    port: int = 22
    jump: str | None = None
    host_key_policy: str | None = None

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "alias": self.name,
            "hostname": self.hostname,
            "user": self.username,
            "username": self.username,
            "port": self.port,
            "auth": self.auth,
            "source": "project-profile",
        }
        if self.auth == AUTH_PASSWORD_ENV and self.password_env:
            payload["password_env"] = self.password_env
        if self.auth == AUTH_IDENTITY_FILE and self.identity_file:
            payload["identity_file"] = self.identity_file
            if self.passphrase_env:
                payload["passphrase_env"] = self.passphrase_env
        if self.jump:
            payload["jump"] = self.jump
        if self.host_key_policy:
            payload["host_key_policy"] = self.host_key_policy
        return payload

    def to_connection(self) -> "ConnectionConfig":
        return ConnectionConfig(
            target=self.name,
            hostname=self.hostname,
            username=self.username,
            port=self.port,
            password=self.password,
            password_env=self.password_env,
            identity_file=self.identity_file,
            passphrase_env=self.passphrase_env,
            use_agent=(self.auth == AUTH_AGENT),
            source="project-profile",
            host_key_policy=self.host_key_policy or HOST_KEY_ACCEPT_NEW,
            jump_target=self.jump,
        )


@dataclass
class ConnectionConfig:
    target: str
    hostname: str
    username: str | None = None
    port: int = 22
    password: str | None = field(default=None, repr=False)
    password_env: str | None = None
    identity_file: str | None = None
    passphrase: str | None = field(default=None, repr=False)
    passphrase_env: str | None = None
    use_agent: bool = False
    source: str = "direct"
    host_key_policy: str = HOST_KEY_ACCEPT_NEW
    known_hosts_path: str | None = None
    jump: "ConnectionConfig | None" = None
    jump_target: str | None = None
    explicit_auth: bool = False

    def has_auth(self) -> bool:
        return self.password is not None or self.identity_file is not None or self.use_agent


@dataclass
class ConnectionOptions:
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    password_env: str | None = None
    identity_file: str | None = None
    passphrase_env: str | None = None
    use_agent: bool = False
    port: int | None = None
    jump: str | None = None
    jump_username: str | None = None
    jump_port: int | None = None
    jump_password: str | None = field(default=None, repr=False)
    jump_password_env: str | None = None
    jump_identity_file: str | None = None
    jump_passphrase_env: str | None = None
    jump_use_agent: bool = False
    host_key_policy: str | None = None
    known_hosts: str | None = None
    save: bool = False
    save_as: str | None = None


def script_root() -> Path:
    return Path(__file__).resolve().parents[2]


def ssh_skill_state_dir(root: Path | None = None) -> Path:
    return (root or Path.cwd()) / ".ssh-skill"


def profiles_path(root: Path | None = None) -> Path:
    return ssh_skill_state_dir(root) / PROFILES_FILE_NAME


def known_hosts_default_path(root: Path | None = None) -> Path:
    return ssh_skill_state_dir(root) / KNOWN_HOSTS_FILE_NAME


def daemon_state_dir(root: Path | None = None) -> Path:
    return ssh_skill_state_dir(root) / "daemon"


def outputs_state_dir(root: Path | None = None) -> Path:
    return ssh_skill_state_dir(root) / "outputs"


def paramiko_available() -> bool:
    return importlib.util.find_spec("paramiko") is not None


def ensure_paramiko():
    if not paramiko_available():
        skill_dir = script_root()
        launcher_path = skill_dir / "scripts" / "run.sh"
        command = f"bash {shlex.quote(str(launcher_path))} <command> ..."
        raise DependencyError(
            f"Missing required Python package: paramiko in {sys.executable}. "
            f"Run this skill through its launcher: {command} "
            "When uv is unavailable, install Paramiko into the selected Python 3.11+ "
            "environment outside the skill runtime, then retry."
        )
    import paramiko  # type: ignore

    return paramiko


def json_print(payload: dict[str, Any], *, stderr: bool = False) -> None:
    stream = sys.stderr if stderr else sys.stdout
    print(json.dumps(payload, ensure_ascii=False, indent=2), file=stream)


def json_error(message: str, *, exit_code: int = 1, detail: str | None = None) -> int:
    payload: dict[str, Any] = {"success": False, "error": message}
    if detail:
        payload["detail"] = detail
    json_print(payload)
    return exit_code


def format_timestamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def redact_secrets(message: str, secrets: set[str]) -> str:
    redacted = message
    for secret in sorted((value for value in secrets if value), key=len, reverse=True):
        redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def collect_connection_secrets(connection: ConnectionConfig | None) -> set[str]:
    secrets: set[str] = set()
    current = connection
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if current.password:
            secrets.add(current.password)
        if current.passphrase:
            secrets.add(current.passphrase)
        current = current.jump
    return secrets


def validate_port(port: int) -> int:
    if not 1 <= port <= 65535:
        raise SSHSkillError("SSH port must be between 1 and 65535")
    return port


def validate_positive_int(value: int | None, option: str) -> int | None:
    if value is None:
        return None
    if value <= 0:
        raise SSHSkillError(f"{option} must be greater than zero")
    return value


def validate_non_negative_int(value: int | None, option: str) -> int | None:
    if value is None:
        return None
    if value < 0:
        raise SSHSkillError(f"{option} must be zero or greater")
    return value


def validate_profile_name(name: str) -> str:
    normalized = name.strip()
    if not normalized:
        raise SSHSkillError("Profile name must not be empty")
    if any(ord(character) < 32 for character in normalized):
        raise SSHSkillError("Profile name must not contain control characters")
    return normalized


def validate_env_var_name(name: str, option: str) -> str:
    normalized = name.strip()
    if not normalized or not _ENV_VAR_RE.match(normalized):
        raise SSHSkillError(f"{option} must be a valid environment variable name")
    return normalized


def validate_host_key_policy(policy: str) -> str:
    normalized = policy.strip().lower()
    if normalized not in VALID_HOST_KEY_POLICIES:
        allowed = ", ".join(VALID_HOST_KEY_POLICIES)
        raise SSHSkillError(f"Invalid --host-key-policy {policy!r}; expected one of: {allowed}")
    return normalized


def normalize_identity_file_path(path: str) -> str:
    normalized = path.strip()
    if not normalized:
        raise SSHSkillError("--identity-file requires a non-empty path")
    return str(Path(normalized).expanduser().resolve(strict=False))


def validate_identity_file(path: str) -> str:
    normalized = normalize_identity_file_path(path)
    identity_path = Path(normalized)
    if not identity_path.exists():
        raise SSHSkillError(f"Identity file not found: {normalized}")
    if not identity_path.is_file():
        raise SSHSkillError(f"Identity file is not a file: {normalized}")
    return normalized


def validate_connection_auth_files(connection: ConnectionConfig) -> None:
    current: ConnectionConfig | None = connection
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if current.identity_file is not None:
            current.identity_file = validate_identity_file(current.identity_file)
        current = current.jump


def parse_host_spec(spec: str) -> tuple[str | None, str, int | None]:
    """Parse [user@]host[:port] or [user@][ipv6]:port into (username, hostname, port)."""
    raw = spec.strip()
    if not raw:
        raise SSHSkillError("SSH host specification must not be empty")
    username: str | None = None
    host_port = raw
    if "@" in raw:
        user_part, host_port = raw.rsplit("@", 1)
        username = user_part.strip()
        if not username:
            raise SSHSkillError(f"Invalid SSH host specification (empty username): {spec!r}")
    port: int | None = None
    hostname = host_port.strip()
    if hostname.startswith("["):
        closing = hostname.find("]")
        if closing == -1:
            raise SSHSkillError(f"Invalid IPv6 host specification: {spec!r}")
        ipv6_host = hostname[1:closing].strip()
        remainder = hostname[closing + 1 :]
        if remainder:
            if not remainder.startswith(":"):
                raise SSHSkillError(f"Invalid host specification: {spec!r}")
            port_str = remainder[1:]
            try:
                port = validate_port(int(port_str))
            except ValueError as exc:
                raise SSHSkillError(f"Invalid port in host specification: {spec!r}") from exc
        hostname = ipv6_host
    elif hostname.count(":") == 1:
        host_part, port_str = hostname.rsplit(":", 1)
        try:
            port = validate_port(int(port_str))
        except ValueError as exc:
            raise SSHSkillError(f"Invalid port in host specification: {spec!r}") from exc
        hostname = host_part.strip()
    if not hostname:
        raise SSHSkillError(f"Invalid SSH host specification (empty host): {spec!r}")
    return username, hostname, port


def check_private_file_security(path: Path, label: str = "file") -> None:
    if path.is_symlink():
        raise SSHSkillError(f"Refusing to use symlinked {label}: {path}")
    if not path.exists() or os.name == "nt":
        return
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise SSHSkillError(
            f"{label.capitalize()} permissions are too broad: {path} has mode {mode:04o}; expected 0600"
        )


def atomic_write_text(path: Path, content: str, *, mode: int = 0o600, label: str = "file") -> None:
    if path.is_symlink():
        raise SSHSkillError(f"Refusing to overwrite symlinked {label}: {path}")
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f"{path.name}.",
        suffix=".tmp",
        dir=directory,
    )
    temporary_path = Path(temporary_name)
    try:
        if os.name != "nt":
            os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        if os.name != "nt":
            path.chmod(mode)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise
