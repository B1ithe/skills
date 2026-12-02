"""Profile storage, API token validation, and connection config resolution."""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import ConfigError, ValidationError

DEFAULT_PORT = 8006
DEFAULT_HTTP_TIMEOUT = 30.0
PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TOKEN_ID_RE = re.compile(r"^([^!\s@]+@[^!\s@]+)!([^!\s]+)$")


@dataclass(frozen=True)
class ConnectionConfig:
    host: str
    port: int
    user: str
    token_name: str
    token_value: str
    verify_ssl: bool | str
    http_timeout: float
    profile_name: str | None
    tls_mode: str  # "insecure" | "verify" | "ca_cert"

    @property
    def token_id(self) -> str:
        return f"{self.user}!{self.token_name}"

    @property
    def secrets(self) -> list[str]:
        return [self.token_value]


def parse_token_id(token_id: str) -> tuple[str, str]:
    """Parse PVE API token ID 'user@realm!tokenname' into (user, token_name)."""
    if not token_id or not isinstance(token_id, str):
        raise ValidationError("API token ID is required (expected 'user@realm!tokenname').")
    match = TOKEN_ID_RE.match(token_id.strip())
    if not match:
        raise ValidationError(
            f"Invalid PVE API token ID '{token_id}'. Expected format 'user@realm!tokenname' (e.g. 'root@pam!agent')."
        )
    return match.group(1), match.group(2)


def validate_profile_name(name: str) -> str:
    if not name or not PROFILE_NAME_RE.match(name):
        raise ValidationError(
            f"Invalid profile name '{name}'. Use 1-64 characters of letters, digits, '.', '_', or '-'."
        )
    return name


def get_config_dir(override: str | None = None) -> Path:
    if override:
        base = Path(override).expanduser()
    elif os.environ.get("PVE_SKILL_CONFIG_DIR"):
        base = Path(os.environ["PVE_SKILL_CONFIG_DIR"]).expanduser()
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        root = Path(xdg).expanduser() if xdg else Path.home() / ".config"
        base = root / "pve-skill"
    return base


def _reject_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ConfigError(f"Refusing to use symlink for {label}: {path}")


def ensure_config_dir(config_dir: Path) -> Path:
    _reject_symlink(config_dir, "config directory")
    if not config_dir.exists():
        config_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    if not config_dir.is_dir():
        raise ConfigError(f"Config path is not a directory: {config_dir}")
    try:
        os.chmod(config_dir, 0o700)
    except OSError:
        pass
    return config_dir


def profiles_path(config_dir: Path) -> Path:
    return config_dir / "profiles.json"


def load_profiles_store(config_dir: Path) -> dict[str, Any]:
    _reject_symlink(config_dir, "config directory")
    path = profiles_path(config_dir)
    _reject_symlink(path, "profiles file")
    if not path.exists():
        return {"default_profile": None, "profiles": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Failed to read profiles store '{path}': {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("profiles", {}), dict):
        raise ConfigError(f"Malformed profiles store '{path}'.")
    return {
        "default_profile": data.get("default_profile"),
        "profiles": dict(data.get("profiles", {})),
    }


def save_profiles_store(config_dir: Path, store: dict[str, Any]) -> Path:
    ensure_config_dir(config_dir)
    target = profiles_path(config_dir)
    _reject_symlink(target, "profiles file")
    payload = json.dumps(store, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".profiles.", suffix=".tmp", dir=str(config_dir))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_path, target)
        os.chmod(target, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def sanitize_profile(name: str, data: dict[str, Any], *, is_default: bool = False) -> dict[str, Any]:
    """Return a public view of a profile without exposing token_secret."""
    if data.get("token_secret_env"):
        secret_source = f"env:{data['token_secret_env']}"
    elif data.get("token_secret"):
        secret_source = "stored"
    else:
        secret_source = "missing"

    tls_mode = "insecure"
    if data.get("ca_cert"):
        tls_mode = "ca_cert"
    elif data.get("verify_ssl"):
        tls_mode = "verify"

    result: dict[str, Any] = {
        "name": name,
        "default": is_default,
        "host": data.get("host"),
        "port": data.get("port", DEFAULT_PORT),
        "token_id": data.get("token_id"),
        "secret_source": secret_source,
        "tls_mode": tls_mode,
        "verify_ssl": bool(data.get("verify_ssl", False)),
    }
    if data.get("ca_cert"):
        result["ca_cert"] = data["ca_cert"]
    if data.get("http_timeout") is not None:
        result["http_timeout"] = data["http_timeout"]
    return result


def _parse_bool_env(val: str | None) -> bool | None:
    if val is None or val == "":
        return None
    low = val.strip().lower()
    if low in {"1", "true", "yes", "on"}:
        return True
    if low in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"Invalid boolean value in PVE_VERIFY_SSL: '{val}'.")


def _clean_host(raw_host: str) -> tuple[str, int | None]:
    """Accept hostname/IP or https://host[:port] and extract host and optional port."""
    host = raw_host.strip()
    for prefix in ("https://", "http://"):
        if host.lower().startswith(prefix):
            host = host[len(prefix) :]
            break
    host = host.split("/", 1)[0].strip()
    if not host:
        raise ConfigError("PVE host cannot be empty.")
    extracted_port: int | None = None
    # Handle IPv6 [::1]:8006 or host:port
    if host.startswith("["):
        if "]:" in host:
            addr, port_s = host.rsplit("]:", 1)
            host = addr[1:]
            try:
                extracted_port = int(port_s)
            except ValueError as exc:
                raise ConfigError(f"Invalid port in host '{raw_host}'.") from exc
        elif host.endswith("]"):
            host = host[1:-1]
    elif host.count(":") == 1:
        addr, port_s = host.rsplit(":", 1)
        host = addr
        try:
            extracted_port = int(port_s)
        except ValueError as exc:
            raise ConfigError(f"Invalid port in host '{raw_host}'.") from exc
    return host, extracted_port


def resolve_connection(
    *,
    config_dir: Path,
    profile_name: str | None = None,
    host: str | None = None,
    port: int | None = None,
    token_id: str | None = None,
    token_secret_env: str | None = None,
    verify: bool = False,
    insecure: bool = False,
    ca_cert: str | None = None,
    http_timeout: float | None = None,
) -> ConnectionConfig:
    """Resolve PVE connection settings: CLI flags > env vars > profile > default_profile."""
    if verify and insecure:
        raise ValidationError("Cannot pass both --verify and --insecure.")
    if ca_cert and insecure:
        raise ValidationError("Cannot pass both --ca-cert and --insecure.")

    store = load_profiles_store(config_dir)
    profiles = store["profiles"]

    chosen_profile_name = profile_name or os.environ.get("PVE_PROFILE")
    profile_data: dict[str, Any] = {}
    if chosen_profile_name:
        if chosen_profile_name not in profiles:
            raise ConfigError(
                f"Profile '{chosen_profile_name}' not found. Run 'profile list' to inspect saved profiles."
            )
        profile_data = profiles[chosen_profile_name]
    elif store.get("default_profile") and store["default_profile"] in profiles:
        # Only fall back to default profile if caller isn't overriding all direct env/CLI targets
        chosen_profile_name = store["default_profile"]
        profile_data = profiles[chosen_profile_name]

    # Host & port
    raw_host = host or os.environ.get("PVE_HOST") or profile_data.get("host")
    if not raw_host:
        raise ConfigError(
            "No PVE host configured. Create a profile with 'profile add' or set PVE_HOST / --host."
        )
    clean_host, host_port = _clean_host(str(raw_host))

    env_port: int | None = None
    if os.environ.get("PVE_PORT"):
        try:
            env_port = int(os.environ["PVE_PORT"])
        except ValueError as exc:
            raise ConfigError(f"Invalid PVE_PORT: '{os.environ['PVE_PORT']}'.") from exc

    resolved_port = (
        port
        if port is not None
        else (
            host_port
            if host_port is not None
            else (
                env_port
                if env_port is not None
                else int(profile_data.get("port", DEFAULT_PORT))
            )
        )
    )
    if not (1 <= resolved_port <= 65535):
        raise ConfigError(f"Invalid PVE port: {resolved_port}.")

    # Token ID
    resolved_token_id = (
        token_id or os.environ.get("PVE_TOKEN_ID") or profile_data.get("token_id")
    )
    if not resolved_token_id:
        raise ConfigError(
            "No PVE API token ID configured. Provide --token-id, PVE_TOKEN_ID, or save it in a profile."
        )
    user, token_name = parse_token_id(str(resolved_token_id))

    # Token Secret
    resolved_secret: str | None = None
    if token_secret_env:
        resolved_secret = os.environ.get(token_secret_env)
        if not resolved_secret:
            raise ConfigError(
                f"Environment variable '{token_secret_env}' (from --token-secret-env) is not set or empty."
            )
    elif os.environ.get("PVE_TOKEN_SECRET"):
        resolved_secret = os.environ["PVE_TOKEN_SECRET"]
    elif profile_data.get("token_secret_env"):
        env_name = str(profile_data["token_secret_env"])
        resolved_secret = os.environ.get(env_name)
        if not resolved_secret:
            raise ConfigError(
                f"Profile '{chosen_profile_name}' references env var '{env_name}', which is not set or empty."
            )
    elif profile_data.get("token_secret"):
        resolved_secret = str(profile_data["token_secret"])

    if not resolved_secret:
        raise ConfigError(
            "No PVE API token secret configured. Set PVE_TOKEN_SECRET, pass --token-secret-env, or store it in a profile."
        )

    # TLS resolution (default: insecure / verify_ssl=False)
    resolved_verify: bool | str = False
    tls_mode = "insecure"

    # Base from profile
    if profile_data.get("ca_cert"):
        resolved_verify = str(profile_data["ca_cert"])
        tls_mode = "ca_cert"
    elif profile_data.get("verify_ssl"):
        resolved_verify = True
        tls_mode = "verify"

    # Env overrides
    env_ca = os.environ.get("PVE_CA_CERT")
    env_verify = _parse_bool_env(os.environ.get("PVE_VERIFY_SSL"))
    if env_ca:
        resolved_verify = env_ca
        tls_mode = "ca_cert"
    elif env_verify is not None:
        resolved_verify = env_verify
        tls_mode = "verify" if env_verify else "insecure"

    # CLI overrides
    if insecure:
        resolved_verify = False
        tls_mode = "insecure"
    elif ca_cert:
        resolved_verify = ca_cert
        tls_mode = "ca_cert"
    elif verify:
        resolved_verify = True
        tls_mode = "verify"

    if isinstance(resolved_verify, str):
        cert_path = Path(resolved_verify).expanduser()
        if not cert_path.is_file():
            raise ConfigError(f"CA certificate file not found: {cert_path}")
        resolved_verify = str(cert_path)

    # Timeout
    resolved_timeout = (
        http_timeout
        if http_timeout is not None
        else float(profile_data.get("http_timeout", DEFAULT_HTTP_TIMEOUT))
    )
    if resolved_timeout <= 0:
        raise ValidationError("--http-timeout must be greater than 0.")

    return ConnectionConfig(
        host=clean_host,
        port=resolved_port,
        user=user,
        token_name=token_name,
        token_value=resolved_secret,
        verify_ssl=resolved_verify,
        http_timeout=resolved_timeout,
        profile_name=chosen_profile_name,
        tls_mode=tls_mode,
    )
