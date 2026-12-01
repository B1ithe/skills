from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Any, Callable

from .models import (
    AUTH_AGENT,
    AUTH_IDENTITY_FILE,
    AUTH_PASSWORD,
    AUTH_PASSWORD_ENV,
    GITIGNORE_ENTRIES,
    HOST_KEY_ACCEPT_NEW,
    HOST_KEY_AUTO,
    HOST_KEY_STRICT,
    PROFILES_SCHEMA_VERSION,
    VALID_AUTH_MODES,
    ConnectionConfig,
    ConnectionOptions,
    ProjectProfile,
    SSHSkillError,
    atomic_write_text,
    check_private_file_security,
    daemon_state_dir,
    known_hosts_default_path,
    normalize_identity_file_path,
    outputs_state_dir,
    parse_host_spec,
    profiles_path,
    ssh_skill_state_dir,
    validate_env_var_name,
    validate_host_key_policy,
    validate_port,
    validate_profile_name,
)

_KNOWN_HOSTS_LOCK = threading.Lock()


def ensure_state_directory(root: Path) -> Path:
    directory = ssh_skill_state_dir(root)
    if directory.is_symlink():
        raise SSHSkillError(f"Refusing to use symlinked SSH skill state directory: {directory}")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        directory.chmod(0o700)
    ensure_state_gitignore(directory)
    return directory


def ensure_daemon_directory(root: Path) -> Path:
    ensure_state_directory(root)
    directory = daemon_state_dir(root)
    if directory.is_symlink():
        raise SSHSkillError(f"Refusing to use symlinked SSH skill daemon directory: {directory}")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        directory.chmod(0o700)
    return directory


def ensure_outputs_directory(root: Path) -> Path:
    ensure_state_directory(root)
    directory = outputs_state_dir(root)
    if directory.is_symlink():
        raise SSHSkillError(f"Refusing to use symlinked SSH skill outputs directory: {directory}")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        directory.chmod(0o700)
    return directory


def ensure_state_gitignore(directory: Path) -> None:
    path = directory / ".gitignore"
    if path.is_symlink():
        raise SSHSkillError(f"Refusing to use symlinked SSH skill gitignore: {path}")
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    existing_lines = existing.splitlines()
    missing = [entry for entry in GITIGNORE_ENTRIES if entry not in existing_lines]
    if not missing:
        return
    prefix = existing
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    updated = prefix + "".join(f"{entry}\n" for entry in missing)
    path.write_text(updated, encoding="utf-8")


def load_project_profiles(root: Path | None = None) -> dict[str, ProjectProfile]:
    project_root = root or Path.cwd()
    path = profiles_path(project_root)
    if not path.exists() and not path.is_symlink():
        return {}
    check_private_file_security(path, "profiles file")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SSHSkillError(f"Unable to read SSH profiles: {path}") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != PROFILES_SCHEMA_VERSION:
        raise SSHSkillError(
            f"Unsupported SSH profiles schema in {path}; expected schema_version "
            f"{PROFILES_SCHEMA_VERSION}"
        )
    raw_profiles = payload.get("profiles")
    if not isinstance(raw_profiles, dict):
        raise SSHSkillError(f"Invalid SSH profiles in {path}")

    profiles: dict[str, ProjectProfile] = {}
    for raw_name, raw_profile in raw_profiles.items():
        if not isinstance(raw_name, str) or not isinstance(raw_profile, dict):
            raise SSHSkillError(f"Invalid SSH profile in {path}")
        name = validate_profile_name(raw_name)
        hostname = raw_profile.get("hostname")
        username = raw_profile.get("username")
        auth = raw_profile.get("auth")
        password = raw_profile.get("password")
        password_env = raw_profile.get("password_env")
        identity_file = raw_profile.get("identity_file")
        passphrase_env = raw_profile.get("passphrase_env")
        port = raw_profile.get("port", 22)
        jump = raw_profile.get("jump")
        host_key_policy = raw_profile.get("host_key_policy")

        if not isinstance(hostname, str) or not hostname.strip():
            raise SSHSkillError(f"Profile {name!r} has an invalid hostname")
        if not isinstance(username, str) or not username.strip():
            raise SSHSkillError(f"Profile {name!r} has an invalid username")
        if auth not in VALID_AUTH_MODES:
            allowed = ", ".join(repr(mode) for mode in VALID_AUTH_MODES)
            raise SSHSkillError(f"Profile {name!r} has an invalid auth; expected one of {allowed}")

        if auth == AUTH_PASSWORD:
            if not isinstance(password, str) or not password:
                raise SSHSkillError(f"Profile {name!r} has an invalid password")
            password_env = None
            identity_file = None
            passphrase_env = None
        elif auth == AUTH_PASSWORD_ENV:
            if not isinstance(password_env, str):
                raise SSHSkillError(f"Profile {name!r} has an invalid password_env")
            password_env = validate_env_var_name(password_env, "password_env")
            password = None
            identity_file = None
            passphrase_env = None
        elif auth == AUTH_IDENTITY_FILE:
            if not isinstance(identity_file, str) or not identity_file.strip():
                raise SSHSkillError(f"Profile {name!r} has an invalid identity_file")
            identity_file = normalize_identity_file_path(identity_file)
            if passphrase_env is not None:
                if not isinstance(passphrase_env, str):
                    raise SSHSkillError(f"Profile {name!r} has an invalid passphrase_env")
                passphrase_env = validate_env_var_name(passphrase_env, "passphrase_env")
            password = None
            password_env = None
        else:  # AUTH_AGENT
            password = None
            password_env = None
            identity_file = None
            passphrase_env = None

        if not isinstance(port, int) or isinstance(port, bool):
            raise SSHSkillError(f"Profile {name!r} has an invalid port")
        if jump is not None:
            if not isinstance(jump, str) or not jump.strip():
                raise SSHSkillError(f"Profile {name!r} has an invalid jump")
            jump = validate_profile_name(jump)
        if host_key_policy is not None:
            if not isinstance(host_key_policy, str):
                raise SSHSkillError(f"Profile {name!r} has an invalid host_key_policy")
            host_key_policy = validate_host_key_policy(host_key_policy)

        profiles[name] = ProjectProfile(
            name=name,
            hostname=hostname.strip(),
            username=username.strip(),
            auth=auth,
            password=password,
            password_env=password_env,
            identity_file=identity_file,
            passphrase_env=passphrase_env,
            port=validate_port(port),
            jump=jump,
            host_key_policy=host_key_policy,
        )
    return profiles


def _serialize_profile(profile: ProjectProfile) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "hostname": profile.hostname,
        "port": profile.port,
        "username": profile.username,
        "auth": profile.auth,
    }
    if profile.auth == AUTH_PASSWORD:
        entry["password"] = profile.password
    elif profile.auth == AUTH_PASSWORD_ENV:
        entry["password_env"] = profile.password_env
    elif profile.auth == AUTH_IDENTITY_FILE:
        entry["identity_file"] = profile.identity_file
        if profile.passphrase_env:
            entry["passphrase_env"] = profile.passphrase_env
    if profile.jump:
        entry["jump"] = profile.jump
    if profile.host_key_policy:
        entry["host_key_policy"] = profile.host_key_policy
    return entry


def write_project_profiles(profiles: dict[str, ProjectProfile], root: Path | None = None) -> None:
    project_root = root or Path.cwd()
    ensure_state_directory(project_root)
    path = profiles_path(project_root)
    if path.exists() or path.is_symlink():
        check_private_file_security(path, "profiles file")
    payload = {
        "schema_version": PROFILES_SCHEMA_VERSION,
        "profiles": {
            name: _serialize_profile(profile)
            for name, profile in sorted(profiles.items())
        },
    }
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, content, mode=0o600, label="profiles file")


def save_project_profile(
    name: str,
    connection: ConnectionConfig,
    *,
    root: Path,
    stop_daemons: bool = True,
    stop_daemon_fn: Callable[[ConnectionConfig, Path], Any] | None = None,
) -> ProjectProfile:
    profile_name = validate_profile_name(name)
    if not connection.username:
        raise SSHSkillError("Saving an SSH profile requires a username")

    profiles = load_project_profiles(root)
    if connection.jump is not None:
        if not connection.jump_target or connection.jump_target not in profiles:
            raise SSHSkillError(
                "Saving a profile with --jump requires --jump to reference a saved profile name"
            )
        if connection.jump_target == profile_name:
            raise SSHSkillError(f"Profile {profile_name!r} cannot use itself as a jump host")

    auth_modes = sum(
        bool(item)
        for item in (
            connection.password_env is not None,
            connection.password is not None and connection.password_env is None,
            connection.identity_file is not None,
            connection.use_agent,
        )
    )
    if auth_modes == 0:
        raise SSHSkillError(
            "Saving an SSH profile requires --password, --password-env, --identity-file, or --use-agent"
        )
    if auth_modes > 1:
        raise SSHSkillError(
            "Saving an SSH profile requires exactly one authentication method"
        )

    if connection.password_env is not None:
        auth = AUTH_PASSWORD_ENV
        password = None
        password_env = validate_env_var_name(connection.password_env, "--password-env")
        identity_file = None
        passphrase_env = None
    elif connection.password is not None:
        auth = AUTH_PASSWORD
        password = connection.password
        password_env = None
        identity_file = None
        passphrase_env = None
    elif connection.identity_file is not None:
        auth = AUTH_IDENTITY_FILE
        password = None
        password_env = None
        identity_file = normalize_identity_file_path(connection.identity_file)
        passphrase_env = (
            validate_env_var_name(connection.passphrase_env, "--passphrase-env")
            if connection.passphrase_env
            else None
        )
    else:
        auth = AUTH_AGENT
        password = None
        password_env = None
        identity_file = None
        passphrase_env = None

    profile = ProjectProfile(
        name=profile_name,
        hostname=connection.hostname,
        username=connection.username,
        auth=auth,
        password=password,
        password_env=password_env,
        identity_file=identity_file,
        passphrase_env=passphrase_env,
        port=connection.port,
        jump=connection.jump_target if connection.jump is not None else None,
        host_key_policy=connection.host_key_policy,
    )

    old_profile = profiles.get(profile_name)
    if stop_daemons and stop_daemon_fn is not None:
        if old_profile is not None:
            try:
                old_conn = resolve_connection(profile_name, root=root, require_auth=False)
                stop_daemon_fn(old_conn, root)
            except SSHSkillError:
                stop_daemon_fn(old_profile.to_connection(), root)
        stop_daemon_fn(connection, root)

    profiles[profile_name] = profile
    write_project_profiles(profiles, root)
    return profile


def remove_project_profile(
    name: str,
    *,
    root: Path,
    stop_daemon_fn: Callable[[ConnectionConfig, Path], Any] | None = None,
) -> dict[str, Any]:
    profile_name = validate_profile_name(name)
    profiles = load_project_profiles(root)
    if profile_name not in profiles:
        return {"success": False, "removed": False, "name": profile_name}
    if stop_daemon_fn is not None:
        try:
            conn = resolve_connection(profile_name, root=root, require_auth=False)
            stop_daemon_fn(conn, root)
        except SSHSkillError:
            stop_daemon_fn(profiles[profile_name].to_connection(), root)
    del profiles[profile_name]
    write_project_profiles(profiles, root)
    return {"success": True, "removed": True, "name": profile_name}


def list_targets(*, root: Path) -> list[dict[str, Any]]:
    profiles = load_project_profiles(root)
    return sorted(
        (profile.as_dict() for profile in profiles.values()),
        key=lambda item: str(item["alias"]).lower(),
    )


def find_targets(keyword: str, *, root: Path) -> list[dict[str, Any]]:
    needle = keyword.lower()
    matches: list[dict[str, Any]] = []
    for target in list_targets(root=root):
        haystack = [
            target.get("alias", ""),
            target.get("hostname", ""),
            target.get("user", ""),
            target.get("username", ""),
            target.get("auth", ""),
            target.get("password_env", ""),
            target.get("identity_file", ""),
            target.get("jump", ""),
        ]
        if any(needle in str(value).lower() for value in haystack):
            matches.append(target)
    return matches


def _validate_auth_exclusivity(
    *,
    password: str | None,
    password_env: str | None,
    identity_file: str | None,
    use_agent: bool,
    passphrase_env: str | None,
    prefix: str = "--",
) -> None:
    selected = sum(
        bool(item)
        for item in (
            password is not None,
            password_env is not None,
            identity_file is not None,
            use_agent,
        )
    )
    if selected > 1:
        raise SSHSkillError(
            f"{prefix}password, {prefix}password-env, {prefix}identity-file, and "
            f"{prefix}use-agent are mutually exclusive"
        )
    if passphrase_env is not None and (password is not None or password_env is not None or use_agent):
        raise SSHSkillError(f"{prefix}passphrase-env can only be used with {prefix}identity-file")


def prepare_connection_options(options: ConnectionOptions) -> ConnectionOptions:
    if options.save_as is not None and not options.save:
        raise SSHSkillError("--save-as requires --save")

    password = options.password
    if password == "":
        raise SSHSkillError("--password requires a non-empty password")
    password_env = (
        validate_env_var_name(options.password_env, "--password-env")
        if options.password_env is not None
        else None
    )
    identity_file = options.identity_file
    if identity_file == "":
        raise SSHSkillError("--identity-file requires a non-empty path")
    passphrase_env = (
        validate_env_var_name(options.passphrase_env, "--passphrase-env")
        if options.passphrase_env is not None
        else None
    )
    _validate_auth_exclusivity(
        password=password,
        password_env=password_env,
        identity_file=identity_file,
        use_agent=options.use_agent,
        passphrase_env=passphrase_env,
        prefix="--",
    )

    jump_password = options.jump_password
    if jump_password == "":
        raise SSHSkillError("--jump-password requires a non-empty password")
    jump_password_env = (
        validate_env_var_name(options.jump_password_env, "--jump-password-env")
        if options.jump_password_env is not None
        else None
    )
    jump_identity_file = options.jump_identity_file
    if jump_identity_file == "":
        raise SSHSkillError("--jump-identity-file requires a non-empty path")
    jump_passphrase_env = (
        validate_env_var_name(options.jump_passphrase_env, "--jump-passphrase-env")
        if options.jump_passphrase_env is not None
        else None
    )
    _validate_auth_exclusivity(
        password=jump_password,
        password_env=jump_password_env,
        identity_file=jump_identity_file,
        use_agent=options.jump_use_agent,
        passphrase_env=jump_passphrase_env,
        prefix="--jump-",
    )

    has_jump_overrides = any(
        value is not None and value is not False
        for value in (
            options.jump_username,
            options.jump_port,
            jump_password,
            jump_password_env,
            jump_identity_file,
            jump_passphrase_env,
            options.jump_use_agent,
        )
    )
    if has_jump_overrides and not options.jump:
        raise SSHSkillError("--jump-* options require --jump")

    if options.port is not None:
        validate_port(options.port)
    if options.jump_port is not None:
        validate_port(options.jump_port)

    host_key_policy = (
        validate_host_key_policy(options.host_key_policy)
        if options.host_key_policy is not None
        else None
    )
    known_hosts = (
        str(Path(options.known_hosts.strip()).expanduser().resolve(strict=False))
        if options.known_hosts is not None and options.known_hosts.strip()
        else None
    )
    if options.known_hosts is not None and not options.known_hosts.strip():
        raise SSHSkillError("--known-hosts requires a non-empty path")

    return ConnectionOptions(
        username=options.username,
        password=password,
        password_env=password_env,
        identity_file=normalize_identity_file_path(identity_file) if identity_file is not None else None,
        passphrase_env=passphrase_env,
        use_agent=bool(options.use_agent),
        port=options.port,
        jump=options.jump.strip() if options.jump is not None else None,
        jump_username=options.jump_username,
        jump_port=options.jump_port,
        jump_password=jump_password,
        jump_password_env=jump_password_env,
        jump_identity_file=(
            normalize_identity_file_path(jump_identity_file) if jump_identity_file is not None else None
        ),
        jump_passphrase_env=jump_passphrase_env,
        jump_use_agent=bool(options.jump_use_agent),
        host_key_policy=host_key_policy,
        known_hosts=known_hosts,
        save=options.save,
        save_as=options.save_as,
    )


def _resolve_env_secrets(connection: ConnectionConfig, *, require_auth: bool) -> None:
    if connection.password_env is not None and connection.password is None:
        env_value = os.environ.get(connection.password_env)
        if env_value:
            connection.password = env_value
        elif require_auth:
            raise SSHSkillError(
                f"Environment variable {connection.password_env} for SSH password is not set or empty"
            )
    if connection.passphrase_env is not None and connection.passphrase is None:
        env_value = os.environ.get(connection.passphrase_env)
        if env_value:
            connection.passphrase = env_value
        elif require_auth:
            raise SSHSkillError(
                f"Environment variable {connection.passphrase_env} for key passphrase is not set or empty"
            )


def resolve_connection(
    target: str,
    *,
    root: Path,
    options: ConnectionOptions | None = None,
    require_auth: bool = False,
    _seen_profiles: set[str] | None = None,
    _profiles: dict[str, ProjectProfile] | None = None,
) -> ConnectionConfig:
    if not target.strip():
        raise SSHSkillError("SSH target must not be empty")
    overrides = options or ConnectionOptions()
    profiles = _profiles if _profiles is not None else load_project_profiles(root)
    seen = set(_seen_profiles or ())

    normalized_target = target.strip()
    if normalized_target in profiles:
        if normalized_target in seen:
            raise SSHSkillError(f"Circular SSH jump profile reference detected: {normalized_target!r}")
        seen.add(normalized_target)
        connection = profiles[normalized_target].to_connection()
    else:
        parsed_user, parsed_host, parsed_port = parse_host_spec(normalized_target)
        connection = ConnectionConfig(
            target=normalized_target,
            hostname=parsed_host,
            username=parsed_user,
            port=parsed_port or 22,
            source="direct",
        )

    if overrides.username is not None:
        username = overrides.username.strip()
        if not username:
            raise SSHSkillError("--username requires a non-empty value")
        connection.username = username

    if overrides.password is not None:
        connection.password = overrides.password
        connection.password_env = None
        connection.identity_file = None
        connection.passphrase = None
        connection.passphrase_env = None
        connection.use_agent = False
        connection.explicit_auth = True
    elif overrides.password_env is not None:
        connection.password = None
        connection.password_env = overrides.password_env
        connection.identity_file = None
        connection.passphrase = None
        connection.passphrase_env = None
        connection.use_agent = False
        connection.explicit_auth = True
    elif overrides.identity_file is not None:
        connection.identity_file = overrides.identity_file
        connection.password = None
        connection.password_env = None
        connection.passphrase = None
        connection.passphrase_env = overrides.passphrase_env
        connection.use_agent = False
        connection.explicit_auth = True
    elif overrides.use_agent:
        connection.use_agent = True
        connection.password = None
        connection.password_env = None
        connection.identity_file = None
        connection.passphrase = None
        connection.passphrase_env = None
        connection.explicit_auth = True
    elif overrides.passphrase_env is not None:
        if connection.identity_file is None:
            raise SSHSkillError("--passphrase-env requires --identity-file or an identity-file profile")
        connection.passphrase = None
        connection.passphrase_env = overrides.passphrase_env
        connection.explicit_auth = True

    if overrides.port is not None:
        connection.port = validate_port(overrides.port)

    if overrides.host_key_policy is not None:
        connection.host_key_policy = validate_host_key_policy(overrides.host_key_policy)
    if overrides.known_hosts is not None:
        connection.known_hosts_path = overrides.known_hosts

    # Resolve jump host if specified via CLI or inherited from saved profile
    effective_jump_spec = overrides.jump if overrides.jump is not None else connection.jump_target
    if effective_jump_spec:
        jump_options = ConnectionOptions(
            username=overrides.jump_username,
            port=overrides.jump_port,
            password=overrides.jump_password,
            password_env=overrides.jump_password_env,
            identity_file=overrides.jump_identity_file,
            passphrase_env=overrides.jump_passphrase_env,
            use_agent=overrides.jump_use_agent,
            host_key_policy=overrides.host_key_policy,
            known_hosts=overrides.known_hosts,
        )
        connection.jump = resolve_connection(
            effective_jump_spec,
            root=root,
            options=jump_options,
            require_auth=require_auth,
            _seen_profiles=seen,
            _profiles=profiles,
        )
        connection.jump_target = effective_jump_spec if effective_jump_spec in profiles else None
        if connection.jump.explicit_auth:
            connection.explicit_auth = True

    _resolve_env_secrets(connection, require_auth=require_auth)

    if not connection.username:
        raise SSHSkillError(
            "Direct SSH targets require --username (or user@host) unless the target is a saved profile"
        )
    if require_auth and not connection.has_auth():
        raise SSHSkillError(
            "No authentication available; provide --password, --password-env, "
            "--identity-file, --use-agent, or use a saved profile"
        )
    if overrides.save:
        if not connection.username:
            raise SSHSkillError("Saving an SSH profile requires a username")
        if not connection.has_auth():
            raise SSHSkillError(
                "Saving an SSH profile requires --password, --password-env, --identity-file, or --use-agent"
            )
        if connection.jump is not None and not connection.jump_target:
            raise SSHSkillError(
                "Saving a profile with --jump requires --jump to reference a saved profile name"
            )
        validate_profile_name(overrides.save_as or normalized_target)
    return connection


def resolve_control_connection(
    target: str,
    *,
    root: Path,
    username: str | None,
    port: int | None,
    jump: str | None = None,
    jump_username: str | None = None,
    jump_port: int | None = None,
) -> ConnectionConfig:
    options = ConnectionOptions(
        username=username,
        port=port,
        jump=jump,
        jump_username=jump_username,
        jump_port=jump_port,
    )
    return resolve_connection(
        target,
        root=root,
        options=prepare_connection_options(options),
        require_auth=False,
    )


def known_hosts_path_for_connection(connection: ConnectionConfig, root: Path) -> Path:
    if connection.known_hosts_path:
        return Path(connection.known_hosts_path)
    return known_hosts_default_path(root)


def format_host_key_entry(hostname: str, port: int) -> str:
    clean_host = hostname.strip().lower()
    if port == 22:
        return clean_host
    return f"[{clean_host}]:{port}"


def key_sha256_fingerprint(key: Any) -> str:
    digest = hashlib.sha256(key.asbytes()).digest()
    encoded = base64.b64encode(digest).decode("ascii").rstrip("=")
    return f"SHA256:{encoded}"


def _persist_known_host_entry(path: Path, hostname: str, key: Any, paramiko: Any, *, root: Path) -> None:
    with _KNOWN_HOSTS_LOCK:
        if path == known_hosts_default_path(root):
            ensure_state_directory(root)
        if path.is_symlink():
            raise SSHSkillError(f"Refusing to use symlinked known_hosts file: {path}")
        host_keys = paramiko.HostKeys()
        if path.exists():
            check_private_file_security(path, "known_hosts file")
            try:
                host_keys.load(str(path))
            except Exception as exc:
                raise SSHSkillError(f"Unable to read known_hosts file {path}: {exc}") from exc
        existing = host_keys.lookup(hostname)
        if existing:
            key_type = key.get_name()
            if key_type in existing:
                if existing[key_type] == key:
                    return
                raise SSHSkillError(
                    f"Host key verification failed for {hostname}: expected "
                    f"{key_sha256_fingerprint(existing[key_type])}, got {key_sha256_fingerprint(key)} "
                    f"(known_hosts: {path})"
                )
            existing_fps = ", ".join(
                f"{kt} {key_sha256_fingerprint(k)}" for kt, k in existing.items()
            )
            raise SSHSkillError(
                f"Host key type changed for {hostname}: known [{existing_fps}], "
                f"received {key_type} {key_sha256_fingerprint(key)} (known_hosts: {path})"
            )
        host_keys.add(hostname, key.get_name(), key)
        lines: list[str] = []
        for entry in host_keys._entries:  # type: ignore[attr-defined]
            line = entry.to_line()
            if line:
                lines.append(line)
        atomic_write_text(path, "".join(lines), mode=0o600, label="known_hosts file")


def configure_client_host_keys(client: Any, connection: ConnectionConfig, *, root: Path, paramiko: Any) -> Path:
    policy = validate_host_key_policy(connection.host_key_policy)
    kh_path = known_hosts_path_for_connection(connection, root)

    if policy == HOST_KEY_AUTO:
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        return kh_path

    if kh_path.is_symlink():
        raise SSHSkillError(f"Refusing to use symlinked known_hosts file: {kh_path}")
    if kh_path.exists():
        check_private_file_security(kh_path, "known_hosts file")
        try:
            client.load_host_keys(str(kh_path))
        except Exception as exc:
            raise SSHSkillError(f"Unable to read known_hosts file {kh_path}: {exc}") from exc

    if policy == HOST_KEY_STRICT:
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        return kh_path

    # HOST_KEY_ACCEPT_NEW (Trust On First Use)
    class AcceptNewHostKeyPolicy(paramiko.MissingHostKeyPolicy):
        def missing_host_key(self, ssh_client: Any, hostname: str, key: Any) -> None:
            _persist_known_host_entry(kh_path, hostname, key, paramiko, root=root)
            ssh_client.get_host_keys().add(hostname, key.get_name(), key)

    client.set_missing_host_key_policy(AcceptNewHostKeyPolicy())
    return kh_path
