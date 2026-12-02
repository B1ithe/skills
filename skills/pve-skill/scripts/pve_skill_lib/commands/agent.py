"""QEMU Guest Agent commands."""

from __future__ import annotations

import time
from typing import Any

from ..client import PveClient
from ..errors import PveApiError, TaskTimeoutError, ValidationError
from ..formatting import DEFAULT_MAX_OUTPUT_BYTES, truncate_text
from ..resolver import resolve_guest


def cmd_agent_ping(client: PveClient, args: Any) -> dict[str, Any]:
    target = resolve_guest(
        client, args.target, node=args.node, guest_type=args.type, require_type="qemu"
    )
    result = client.post(f"{target.base_path}/agent/ping")
    return {
        "success": True,
        "operation": "agent.ping",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        "reachable": True,
        "result": result,
    }


def cmd_agent_info(client: PveClient, args: Any) -> dict[str, Any]:
    target = resolve_guest(
        client, args.target, node=args.node, guest_type=args.type, require_type="qemu"
    )
    data: dict[str, Any] = {}
    warnings: list[str] = []
    for key, endpoint in (
        ("osinfo", "agent/get-osinfo"),
        ("hostname", "agent/get-host-name"),
        ("agent_info", "agent/info"),
    ):
        try:
            res = client.get(f"{target.base_path}/{endpoint}")
            data[key] = res.get("result") if isinstance(res, dict) and "result" in res else res
        except PveApiError as exc:
            warnings.append(f"{endpoint}: {exc.message}")
    payload: dict[str, Any] = {
        "success": True,
        "operation": "agent.info",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        **data,
    }
    if warnings:
        payload["warnings"] = warnings
    return payload


def cmd_agent_network(client: PveClient, args: Any) -> dict[str, Any]:
    target = resolve_guest(
        client, args.target, node=args.node, guest_type=args.type, require_type="qemu"
    )
    raw = client.get(f"{target.base_path}/agent/network-get-interfaces") or {}
    interfaces = raw.get("result", raw) if isinstance(raw, dict) else raw
    return {
        "success": True,
        "operation": "agent.network",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        "interfaces": interfaces,
    }


def _format_exec_status(
    raw: dict[str, Any],
    *,
    max_output_bytes: int,
) -> dict[str, Any]:
    out_raw = str(raw.get("out-data", "") or "")
    err_raw = str(raw.get("err-data", "") or "")
    stdout, out_trunc, out_bytes = truncate_text(out_raw, max_bytes=max_output_bytes)
    stderr, err_trunc, err_bytes = truncate_text(err_raw, max_bytes=max_output_bytes)
    formatted: dict[str, Any] = {
        "exited": bool(raw.get("exited", 0)),
        "exitcode": raw.get("exitcode"),
        "signal": raw.get("signal"),
        "stdout": stdout,
        "stderr": stderr,
    }
    if out_trunc or raw.get("out-truncated"):
        formatted["stdout_truncated"] = True
        formatted["stdout_bytes"] = out_bytes
    if err_trunc or raw.get("err-truncated"):
        formatted["stderr_truncated"] = True
        formatted["stderr_bytes"] = err_bytes
    return formatted


def cmd_agent_exec(
    client: PveClient,
    args: Any,
    *,
    sleep_fn=time.sleep,
    monotonic_fn=time.monotonic,
) -> dict[str, Any]:
    command = list(args.command or [])
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise ValidationError("Provide a command to run via QEMU Guest Agent after '--'.")

    target = resolve_guest(
        client, args.target, node=args.node, guest_type=args.type, require_type="qemu"
    )
    params: dict[str, Any] = {"command": command}
    if args.input_data is not None:
        params["input-data"] = args.input_data

    res = client.post(f"{target.base_path}/agent/exec", params) or {}
    pid = res.get("pid")
    if pid is None:
        raise PveApiError("QEMU Guest Agent exec did not return a pid.", detail=res)

    if args.no_wait:
        return {
            "success": True,
            "operation": "agent.exec",
            "profile": client.config.profile_name,
            "target": target.to_dict(),
            "pid": pid,
            "waited": False,
        }

    timeout = args.timeout if args.timeout is not None else 60.0
    poll_interval = args.poll_interval if args.poll_interval is not None else 0.5
    max_bytes = getattr(args, "max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES)

    started = monotonic_fn()
    deadline = started + timeout
    while True:
        status = client.get(f"{target.base_path}/agent/exec-status", {"pid": pid}) or {}
        if status.get("exited"):
            duration = round(monotonic_fn() - started, 3)
            formatted = _format_exec_status(status, max_output_bytes=max_bytes)
            return {
                "success": True,
                "operation": "agent.exec",
                "profile": client.config.profile_name,
                "target": target.to_dict(),
                "pid": pid,
                "waited": True,
                "duration_seconds": duration,
                **formatted,
            }
        now = monotonic_fn()
        if now >= deadline:
            raise TaskTimeoutError(
                f"Timed out after {timeout}s waiting for guest agent exec pid={pid}. "
                "Use 'agent exec-status' to check completion instead of re-running.",
                detail={"pid": pid, "target": target.to_dict(), "timeout_seconds": timeout},
            )
        sleep_fn(min(poll_interval, max(0.05, deadline - now)))


def cmd_agent_exec_status(client: PveClient, args: Any) -> dict[str, Any]:
    target = resolve_guest(
        client, args.target, node=args.node, guest_type=args.type, require_type="qemu"
    )
    status = client.get(f"{target.base_path}/agent/exec-status", {"pid": args.pid}) or {}
    max_bytes = getattr(args, "max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES)
    formatted = _format_exec_status(status, max_output_bytes=max_bytes)
    return {
        "success": True,
        "operation": "agent.exec_status",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        "pid": args.pid,
        **formatted,
    }
