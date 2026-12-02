"""Cluster, node, and task inspection commands."""

from __future__ import annotations

from typing import Any

from ..client import PveClient
from ..errors import ConfirmationRequiredError
from ..formatting import DEFAULT_MAX_OUTPUT_BYTES, truncate_text
from ..tasks import (
    DEFAULT_LONG_TASK_TIMEOUT,
    DEFAULT_POLL_INTERVAL,
    fetch_task_log_lines,
    parse_upid_node,
    wait_for_task,
)


def cmd_cluster_status(client: PveClient, args: Any) -> dict[str, Any]:
    data = client.get("cluster/status") or []
    return {
        "success": True,
        "operation": "cluster.status",
        "profile": client.config.profile_name,
        "items": data,
    }


def cmd_cluster_resources(client: PveClient, args: Any) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if getattr(args, "type", None):
        params["type"] = args.type
    data = client.get("cluster/resources", params) or []
    return {
        "success": True,
        "operation": "cluster.resources",
        "profile": client.config.profile_name,
        "count": len(data),
        "resources": data,
    }


def cmd_cluster_nextid(client: PveClient, args: Any) -> dict[str, Any]:
    next_id = client.get("cluster/nextid")
    return {
        "success": True,
        "operation": "cluster.nextid",
        "profile": client.config.profile_name,
        "nextid": int(next_id),
    }


def cmd_node_list(client: PveClient, args: Any) -> dict[str, Any]:
    nodes = client.get("nodes") or []
    return {
        "success": True,
        "operation": "node.list",
        "profile": client.config.profile_name,
        "count": len(nodes),
        "nodes": nodes,
    }


def cmd_node_status(client: PveClient, args: Any) -> dict[str, Any]:
    data = client.get(f"nodes/{args.node}/status") or {}
    return {
        "success": True,
        "operation": "node.status",
        "profile": client.config.profile_name,
        "node": args.node,
        "status": data,
    }


def cmd_node_services(client: PveClient, args: Any) -> dict[str, Any]:
    services = client.get(f"nodes/{args.node}/services") or []
    return {
        "success": True,
        "operation": "node.services",
        "profile": client.config.profile_name,
        "node": args.node,
        "count": len(services),
        "services": services,
    }


def cmd_task_list(client: PveClient, args: Any) -> dict[str, Any]:
    if args.node:
        params: dict[str, Any] = {"limit": args.limit}
        if args.vmid is not None:
            params["vmid"] = args.vmid
        if args.errors_only:
            params["errors"] = 1
        tasks = client.get(f"nodes/{args.node}/tasks", params) or []
    else:
        tasks = client.get("cluster/tasks") or []
        if args.vmid is not None:
            tasks = [t for t in tasks if str(t.get("id", "")) == str(args.vmid)]
        if args.errors_only:
            tasks = [
                t
                for t in tasks
                if t.get("status") not in (None, "", "OK", "running")
            ]
        tasks = sorted(tasks, key=lambda t: t.get("starttime", 0), reverse=True)
        if args.limit and args.limit > 0:
            tasks = tasks[: args.limit]
    return {
        "success": True,
        "operation": "task.list",
        "profile": client.config.profile_name,
        "node": args.node,
        "count": len(tasks),
        "tasks": tasks,
    }


def cmd_task_status(client: PveClient, args: Any) -> dict[str, Any]:
    node = args.node or parse_upid_node(args.upid)
    status = client.get(f"nodes/{node}/tasks/{args.upid}/status") or {}
    return {
        "success": True,
        "operation": "task.status",
        "profile": client.config.profile_name,
        "node": node,
        "upid": args.upid,
        "status": status,
    }


def cmd_task_log(client: PveClient, args: Any) -> dict[str, Any]:
    node = args.node or parse_upid_node(args.upid)
    entries = fetch_task_log_lines(
        client,
        args.upid,
        node=node,
        start=args.start,
        limit=args.limit,
    )
    raw_text = "\n".join(str(item.get("t", "")) for item in entries)
    max_bytes = getattr(args, "max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES)
    text, truncated, total_bytes = truncate_text(raw_text, max_bytes=max_bytes)
    payload: dict[str, Any] = {
        "success": True,
        "operation": "task.log",
        "profile": client.config.profile_name,
        "node": node,
        "upid": args.upid,
        "line_count": len(entries),
        "log": text,
    }
    if truncated:
        payload["truncated"] = True
        payload["original_bytes"] = total_bytes
    return payload


def cmd_task_wait(client: PveClient, args: Any) -> dict[str, Any]:
    node = args.node or parse_upid_node(args.upid)
    timeout = args.timeout if args.timeout is not None else DEFAULT_LONG_TASK_TIMEOUT
    poll_interval = (
        args.poll_interval if args.poll_interval is not None else DEFAULT_POLL_INTERVAL
    )
    info = wait_for_task(
        client,
        args.upid,
        node=node,
        timeout=timeout,
        poll_interval=poll_interval,
    )
    return {
        "success": True,
        "operation": "task.wait",
        "profile": client.config.profile_name,
        **info,
    }


def cmd_task_stop(client: PveClient, args: Any) -> dict[str, Any]:
    if not args.yes:
        raise ConfirmationRequiredError("task.stop")
    node = args.node or parse_upid_node(args.upid)
    result = client.delete(f"nodes/{node}/tasks/{args.upid}")
    return {
        "success": True,
        "operation": "task.stop",
        "profile": client.config.profile_name,
        "node": node,
        "upid": args.upid,
        "result": result,
    }
