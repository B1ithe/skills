"""Formatting, parameter parsing, truncation, and redaction helpers."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .errors import ValidationError

DEFAULT_MAX_OUTPUT_BYTES = 65536


def redact_value(obj: Any, secrets: list[str]) -> Any:
    """Recursively replace any secret occurrences with '***'."""
    active = [s for s in secrets if s and len(s) >= 4]
    if not active:
        return obj
    if isinstance(obj, str):
        out = obj
        for secret in active:
            if secret in out:
                out = out.replace(secret, "***")
        return out
    if isinstance(obj, list):
        return [redact_value(item, active) for item in obj]
    if isinstance(obj, tuple):
        return [redact_value(item, active) for item in obj]
    if isinstance(obj, dict):
        return {k: redact_value(v, active) for k, v in obj.items()}
    return obj


def emit_json(payload: dict[str, Any], *, secrets: list[str] | None = None) -> None:
    """Write a single JSON object to stdout."""
    clean = redact_value(payload, secrets or [])
    sys.stdout.write(json.dumps(clean, ensure_ascii=False, indent=2, default=str) + "\n")
    sys.stdout.flush()


def truncate_text(text: str, max_bytes: int = DEFAULT_MAX_OUTPUT_BYTES) -> tuple[str, bool, int]:
    """Truncate text cleanly at a UTF-8 boundary when exceeding max_bytes (0 disables)."""
    raw = text.encode("utf-8", errors="replace")
    total_bytes = len(raw)
    if max_bytes <= 0 or total_bytes <= max_bytes:
        return text, False, total_bytes
    truncated_str = raw[:max_bytes].decode("utf-8", errors="ignore")
    return truncated_str, True, total_bytes


def normalize_pve_param_value(value: Any) -> Any:
    """Convert Python booleans to PVE's 1/0 convention while preserving other scalars."""
    if isinstance(value, bool):
        return 1 if value else 0
    return value


def parse_param_items(items: list[str] | None) -> dict[str, Any]:
    """Parse repeatable --param key=value arguments."""
    result: dict[str, Any] = {}
    for item in items or []:
        if "=" not in item:
            raise ValidationError(
                f"Invalid --param '{item}': expected key=value format."
            )
        key, val = item.split("=", 1)
        key = key.strip()
        if not key:
            raise ValidationError(f"Invalid --param '{item}': empty key.")
        result[key] = val
    return result


def load_json_params(json_str: str | None = None, json_file: str | None = None) -> dict[str, Any]:
    """Load and validate a JSON object from inline string and/or file."""
    merged: dict[str, Any] = {}
    if json_file:
        path = Path(json_file).expanduser()
        if not path.is_file():
            raise ValidationError(f"JSON parameter file not found: {path}")
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValidationError(f"Failed to parse JSON file '{path}': {exc}") from exc
        if not isinstance(loaded, dict):
            raise ValidationError(f"JSON file '{path}' must contain a top-level JSON object.")
        merged.update(loaded)
    if json_str:
        try:
            loaded = json.loads(json_str)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"Failed to parse --json value: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ValidationError("--json must be a JSON object.")
        merged.update(loaded)
    return {k: normalize_pve_param_value(v) for k, v in merged.items()}


def merge_params(
    *,
    json_str: str | None = None,
    json_file: str | None = None,
    named: dict[str, Any] | None = None,
    param_items: list[str] | None = None,
) -> dict[str, Any]:
    """Merge PVE parameters with precedence: json_file/json < named < --param."""
    merged = load_json_params(json_str=json_str, json_file=json_file)
    for k, v in (named or {}).items():
        if v is not None:
            merged[k] = normalize_pve_param_value(v)
    merged.update(parse_param_items(param_items))
    return merged
