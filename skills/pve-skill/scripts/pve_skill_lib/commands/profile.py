"""Profile management commands."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from ..client import PveClient
from ..config import (
    DEFAULT_PORT,
    load_profiles_store,
    parse_token_id,
    resolve_connection,
    sanitize_profile,
    save_profiles_store,
    validate_profile_name,
)
from ..errors import ConfigError, ConfirmationRequiredError, ValidationError


def cmd_profile_list(args: Any, config_dir: Path) -> dict[str, Any]:
    store = load_profiles_store(config_dir)
    default_name = store.get("default_profile")
    items = [
        sanitize_profile(name, data, is_default=(name == default_name))
        for name, data in sorted(store["profiles"].items())
    ]
    return {
        "success": True,
        "operation": "profile.list",
        "config_dir": str(config_dir),
        "default_profile": default_name,
        "profiles": items,
    }


def cmd_profile_show(args: Any, config_dir: Path) -> dict[str, Any]:
    store = load_profiles_store(config_dir)
    name = args.name
    if name not in store["profiles"]:
        raise ConfigError(f"Profile '{name}' not found.")
    return {
        "success": True,
        "operation": "profile.show",
        "profile": sanitize_profile(
            name,
            store["profiles"][name],
            is_default=(name == store.get("default_profile")),
        ),
    }


def cmd_profile_upsert(args: Any, config_dir: Path) -> dict[str, Any]:
    name = validate_profile_name(args.name)
    if args.token_secret_env and args.token_secret_stdin:
        raise ValidationError("Cannot pass both --token-secret-env and --token-secret-stdin.")
    if args.verify and args.insecure:
        raise ValidationError("Cannot pass both --verify and --insecure.")
    if args.ca_cert and args.insecure:
        raise ValidationError("Cannot pass both --ca-cert and --insecure.")

    store = load_profiles_store(config_dir)
    existing = dict(store["profiles"].get(name, {}))
    is_new = name not in store["profiles"]

    if args.host is not None:
        existing["host"] = args.host.strip()
    if args.port is not None:
        if not (1 <= args.port <= 65535):
            raise ValidationError(f"Invalid port: {args.port}")
        existing["port"] = args.port
    elif "port" not in existing:
        existing["port"] = DEFAULT_PORT

    if args.token_id is not None:
        parse_token_id(args.token_id)
        existing["token_id"] = args.token_id.strip()

    if args.token_secret_env is not None:
        existing["token_secret_env"] = args.token_secret_env.strip()
        existing.pop("token_secret", None)
    elif args.token_secret_stdin:
        secret = sys.stdin.read().strip()
        if not secret:
            raise ValidationError("No token secret received on stdin.")
        existing["token_secret"] = secret
        existing.pop("token_secret_env", None)

    if args.insecure:
        existing["verify_ssl"] = False
        existing.pop("ca_cert", None)
    elif args.ca_cert is not None:
        cert_path = Path(args.ca_cert).expanduser()
        if not cert_path.is_file():
            raise ValidationError(f"CA certificate file not found: {cert_path}")
        existing["ca_cert"] = str(cert_path)
        existing["verify_ssl"] = True
    elif args.verify:
        existing["verify_ssl"] = True
        existing.pop("ca_cert", None)
    elif "verify_ssl" not in existing:
        existing["verify_ssl"] = False

    if args.http_timeout is not None:
        if args.http_timeout <= 0:
            raise ValidationError("--http-timeout must be greater than 0.")
        existing["http_timeout"] = args.http_timeout

    # Validate required fields on complete profile
    if not existing.get("host"):
        raise ValidationError("--host is required when creating a profile.")
    if not existing.get("token_id"):
        raise ValidationError("--token-id is required when creating a profile.")
    if not existing.get("token_secret_env") and not existing.get("token_secret"):
        raise ValidationError(
            "Provide --token-secret-env <ENV_VAR> or --token-secret-stdin when creating a profile."
        )

    store["profiles"][name] = existing
    if args.default or store.get("default_profile") is None:
        store["default_profile"] = name

    save_profiles_store(config_dir, store)
    return {
        "success": True,
        "operation": "profile.add" if is_new else "profile.set",
        "created": is_new,
        "profile": sanitize_profile(
            name,
            existing,
            is_default=(store.get("default_profile") == name),
        ),
    }


def cmd_profile_use(args: Any, config_dir: Path) -> dict[str, Any]:
    store = load_profiles_store(config_dir)
    if args.name not in store["profiles"]:
        raise ConfigError(f"Profile '{args.name}' not found.")
    store["default_profile"] = args.name
    save_profiles_store(config_dir, store)
    return {
        "success": True,
        "operation": "profile.use",
        "default_profile": args.name,
    }


def cmd_profile_remove(args: Any, config_dir: Path) -> dict[str, Any]:
    if not args.yes:
        raise ConfirmationRequiredError("profile.remove")
    store = load_profiles_store(config_dir)
    if args.name not in store["profiles"]:
        raise ConfigError(f"Profile '{args.name}' not found.")
    del store["profiles"][args.name]
    if store.get("default_profile") == args.name:
        store["default_profile"] = None
    save_profiles_store(config_dir, store)
    return {
        "success": True,
        "operation": "profile.remove",
        "removed": args.name,
        "default_profile": store.get("default_profile"),
    }


def cmd_profile_test(
    args: Any,
    config_dir: Path,
    *,
    client_factory=PveClient,
) -> dict[str, Any]:
    target_profile = getattr(args, "name", None) or getattr(args, "profile", None)
    conn = resolve_connection(
        config_dir=config_dir,
        profile_name=target_profile,
        host=getattr(args, "host", None),
        port=getattr(args, "port", None),
        token_id=getattr(args, "token_id", None),
        token_secret_env=getattr(args, "token_secret_env", None),
        verify=getattr(args, "verify", False),
        insecure=getattr(args, "insecure", False),
        ca_cert=getattr(args, "ca_cert", None),
        http_timeout=getattr(args, "http_timeout", None),
    )
    client = client_factory(conn)
    version = client.get("version")
    return {
        "success": True,
        "operation": "profile.test",
        "profile": conn.profile_name,
        "connection": {
            "host": conn.host,
            "port": conn.port,
            "token_id": conn.token_id,
            "tls_mode": conn.tls_mode,
        },
        "version": version,
    }
