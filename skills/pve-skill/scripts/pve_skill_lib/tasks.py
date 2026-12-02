"""Proxmox VE async task (UPID) parsing, polling, and log retrieval."""

from __future__ import annotations

import time
from typing import Any

from .client import PveClient
from .errors import TaskFailedError, TaskTimeoutError, ValidationError

DEFAULT_SHORT_TASK_TIMEOUT = 180.0
DEFAULT_LONG_TASK_TIMEOUT = 1800.0
DEFAULT_POLL_INTERVAL = 1.5
DEFAULT_LOG_TAIL_LINES = 50


def is_upid(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("UPID:")


def parse_upid_node(upid: str) -> str:
    """Extract the PVE node name from a UPID string: UPID:<node>:<pid>:..."""
    if not is_upid(upid):
        raise ValidationError(f"Invalid UPID format: '{upid}'. Expected string starting with 'UPID:'.")
    parts = upid.split(":")
    if len(parts) < 8 or not parts[1]:
        raise ValidationError(f"Malformed UPID '{upid}': could not extract node name.")
    return parts[1]


def fetch_task_log_lines(
    client: PveClient,
    upid: str,
    *,
    node: str | None = None,
    start: int = 0,
    limit: int = 200,
) -> list[dict[str, Any]]:
    resolved_node = node or parse_upid_node(upid)
    entries = client.get(
        f"nodes/{resolved_node}/tasks/{upid}/log",
        {"start": start, "limit": limit},
    )
    return list(entries or [])


def fetch_task_log_tail(
    client: PveClient,
    upid: str,
    *,
    node: str | None = None,
    tail: int = DEFAULT_LOG_TAIL_LINES,
) -> list[str]:
    """Fetch up to the last `tail` text lines of a PVE task log."""
    try:
        entries = fetch_task_log_lines(client, upid, node=node, start=0, limit=500)
    except Exception:
        return []
    lines = [str(item.get("t", "")) for item in entries]
    if tail > 0 and len(lines) > tail:
        return lines[-tail:]
    return lines


def wait_for_task(
    client: PveClient,
    upid: str,
    *,
    node: str | None = None,
    timeout: float = DEFAULT_SHORT_TASK_TIMEOUT,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    sleep_fn=time.sleep,
    monotonic_fn=time.monotonic,
) -> dict[str, Any]:
    """Poll a PVE UPID until stopped, raising TaskFailedError or TaskTimeoutError on failure."""
    resolved_node = node or parse_upid_node(upid)
    started = monotonic_fn()
    deadline = started + timeout

    while True:
        status = client.get(f"nodes/{resolved_node}/tasks/{upid}/status") or {}
        state = status.get("status")
        if state == "stopped":
            duration = round(monotonic_fn() - started, 3)
            exitstatus = str(status.get("exitstatus", ""))
            if exitstatus == "OK":
                return {
                    "upid": upid,
                    "node": resolved_node,
                    "waited": True,
                    "task_status": "OK",
                    "duration_seconds": duration,
                }
            if exitstatus.startswith("WARNINGS:"):
                return {
                    "upid": upid,
                    "node": resolved_node,
                    "waited": True,
                    "task_status": exitstatus,
                    "warning": True,
                    "duration_seconds": duration,
                    "task_log_tail": fetch_task_log_tail(client, upid, node=resolved_node),
                }
            log_tail = fetch_task_log_tail(client, upid, node=resolved_node)
            raise TaskFailedError(
                f"PVE task '{upid}' on node '{resolved_node}' failed with status: {exitstatus or 'unknown'}",
                detail={
                    "upid": upid,
                    "node": resolved_node,
                    "exitstatus": exitstatus,
                    "duration_seconds": duration,
                    "task_log_tail": log_tail,
                },
            )

        now = monotonic_fn()
        if now >= deadline:
            raise TaskTimeoutError(
                f"Timed out after {timeout}s waiting for PVE task '{upid}' on node '{resolved_node}'. "
                "The task may still be running on PVE; check with 'task status' or 'task wait' instead of blindly retrying.",
                detail={
                    "upid": upid,
                    "node": resolved_node,
                    "last_status": state,
                    "timeout_seconds": timeout,
                },
            )

        sleep_time = min(poll_interval, max(0.05, deadline - now))
        sleep_fn(sleep_time)


def resolve_wait_decision(
    *,
    default_wait: bool,
    wait_flag: bool = False,
    no_wait_flag: bool = False,
) -> bool:
    if wait_flag and no_wait_flag:
        raise ValidationError("Cannot pass both --wait and --no-wait.")
    if wait_flag:
        return True
    if no_wait_flag:
        return False
    return default_wait


def handle_task_result(
    client: PveClient,
    result: Any,
    *,
    default_wait: bool,
    wait_flag: bool = False,
    no_wait_flag: bool = False,
    timeout: float | None = None,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    node: str | None = None,
    long_task: bool = False,
) -> dict[str, Any]:
    """Handle an API return value that may be a UPID string or immediate result."""
    should_wait = resolve_wait_decision(
        default_wait=default_wait,
        wait_flag=wait_flag,
        no_wait_flag=no_wait_flag,
    )
    if is_upid(result):
        if should_wait:
            effective_timeout = (
                timeout
                if timeout is not None
                else (DEFAULT_LONG_TASK_TIMEOUT if long_task else DEFAULT_SHORT_TASK_TIMEOUT)
            )
            return wait_for_task(
                client,
                result,
                node=node,
                timeout=effective_timeout,
                poll_interval=poll_interval,
            )
        return {
            "upid": result,
            "node": node or parse_upid_node(result),
            "waited": False,
        }
    return {
        "waited": False,
        "result": result,
    }
