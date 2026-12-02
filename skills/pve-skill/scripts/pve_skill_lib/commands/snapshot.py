"""Snapshot management commands for QEMU VMs and LXC containers."""

from __future__ import annotations

from typing import Any

from ..client import PveClient
from ..errors import ConfirmationRequiredError, ValidationError
from ..resolver import resolve_guest
from ..tasks import DEFAULT_POLL_INTERVAL, handle_task_result


def _task_kwargs(args: Any) -> dict[str, Any]:
    return {
        "default_wait": True,
        "wait_flag": getattr(args, "wait", False),
        "no_wait_flag": getattr(args, "no_wait", False),
        "timeout": getattr(args, "timeout", None),
        "poll_interval": getattr(args, "poll_interval", None) or DEFAULT_POLL_INTERVAL,
    }


def cmd_snapshot_list(client: PveClient, args: Any) -> dict[str, Any]:
    target = resolve_guest(client, args.target, node=args.node, guest_type=args.type)
    snaps = client.get(f"{target.base_path}/snapshot") or []
    return {
        "success": True,
        "operation": "snapshot.list",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        "count": len(snaps),
        "snapshots": snaps,
    }


def cmd_snapshot_create(client: PveClient, args: Any) -> dict[str, Any]:
    target = resolve_guest(client, args.target, node=args.node, guest_type=args.type)
    if args.vmstate and target.guest_type != "qemu":
        raise ValidationError("--vmstate is only supported for QEMU VMs, not LXC containers.")
    params: dict[str, Any] = {"snapname": args.name}
    if args.description is not None:
        params["description"] = args.description
    if args.vmstate:
        params["vmstate"] = 1

    result = client.post(f"{target.base_path}/snapshot", params)
    task_info = handle_task_result(client, result, node=target.node, **_task_kwargs(args))
    return {
        "success": True,
        "operation": "snapshot.create",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        "snapname": args.name,
        **task_info,
    }


def cmd_snapshot_rollback(client: PveClient, args: Any) -> dict[str, Any]:
    if not args.yes:
        raise ConfirmationRequiredError(
            "snapshot.rollback",
            hint="Rolling back discards current guest state after the snapshot; confirm with user before --yes.",
        )
    target = resolve_guest(client, args.target, node=args.node, guest_type=args.type)
    params: dict[str, Any] = {}
    if args.start:
        params["start"] = 1

    result = client.post(f"{target.base_path}/snapshot/{args.name}/rollback", params)
    task_info = handle_task_result(client, result, node=target.node, **_task_kwargs(args))
    return {
        "success": True,
        "operation": "snapshot.rollback",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        "snapname": args.name,
        **task_info,
    }


def cmd_snapshot_delete(client: PveClient, args: Any) -> dict[str, Any]:
    if not args.yes:
        raise ConfirmationRequiredError("snapshot.delete")
    target = resolve_guest(client, args.target, node=args.node, guest_type=args.type)
    params: dict[str, Any] = {}
    if args.force:
        params["force"] = 1

    result = client.delete(f"{target.base_path}/snapshot/{args.name}", params)
    task_info = handle_task_result(client, result, node=target.node, **_task_kwargs(args))
    return {
        "success": True,
        "operation": "snapshot.delete",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        "snapname": args.name,
        **task_info,
    }
