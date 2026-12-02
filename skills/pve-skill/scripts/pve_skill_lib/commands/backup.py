"""Backup (vzdump) listing, creation, and deletion commands."""

from __future__ import annotations

from typing import Any

from ..client import PveClient
from ..errors import ConfirmationRequiredError
from ..formatting import merge_params
from ..resolver import resolve_guest
from ..tasks import DEFAULT_POLL_INTERVAL, handle_task_result


def cmd_backup_list(client: PveClient, args: Any) -> dict[str, Any]:
    backups: list[dict[str, Any]] = []
    if args.node and args.storage:
        params: dict[str, Any] = {"content": "backup"}
        if args.vmid is not None:
            params["vmid"] = args.vmid
        items = client.get(
            f"nodes/{args.node}/storage/{args.storage}/content",
            params,
        ) or []
        for item in items:
            entry = dict(item)
            entry.setdefault("node", args.node)
            entry.setdefault("storage", args.storage)
            backups.append(entry)
    else:
        # Discover storages capable of holding backups.
        storages = client.get("cluster/resources", {"type": "storage"}) or []
        seen_pairs: set[tuple[str, str]] = set()
        for st in storages:
            st_node = st.get("node")
            st_name = st.get("storage")
            if not st_node or not st_name:
                continue
            if args.node and st_node != args.node:
                continue
            if args.storage and st_name != args.storage:
                continue
            content_str = str(st.get("content", ""))
            if content_str and "backup" not in content_str.split(","):
                continue
            pair = (st_node, st_name)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            params = {"content": "backup"}
            if args.vmid is not None:
                params["vmid"] = args.vmid
            try:
                items = client.get(
                    f"nodes/{st_node}/storage/{st_name}/content",
                    params,
                ) or []
            except Exception:
                continue
            for item in items:
                entry = dict(item)
                entry.setdefault("node", st_node)
                entry.setdefault("storage", st_name)
                backups.append(entry)

    backups.sort(key=lambda b: b.get("ctime", 0), reverse=True)
    return {
        "success": True,
        "operation": "backup.list",
        "profile": client.config.profile_name,
        "count": len(backups),
        "backups": backups,
    }


def cmd_backup_create(client: PveClient, args: Any) -> dict[str, Any]:
    target = resolve_guest(client, args.target, node=args.node, guest_type=args.type)
    named: dict[str, Any] = {
        "vmid": target.vmid,
        "storage": args.storage,
    }
    if args.mode is not None:
        named["mode"] = args.mode
    if args.compress is not None:
        named["compress"] = args.compress
    if args.notes_template is not None:
        named["notes-template"] = args.notes_template
    if args.protected:
        named["protected"] = 1

    params = merge_params(
        json_str=args.json,
        json_file=args.json_file,
        named=named,
        param_items=args.param,
    )
    result = client.post(f"nodes/{target.node}/vzdump", params)
    task_info = handle_task_result(
        client,
        result,
        default_wait=False,
        wait_flag=args.wait,
        no_wait_flag=args.no_wait,
        timeout=args.timeout,
        poll_interval=args.poll_interval or DEFAULT_POLL_INTERVAL,
        node=target.node,
        long_task=True,
    )
    return {
        "success": True,
        "operation": "backup.create",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        "storage": args.storage,
        **task_info,
    }


def cmd_backup_delete(client: PveClient, args: Any) -> dict[str, Any]:
    if not args.yes:
        raise ConfirmationRequiredError("backup.delete")
    result = client.delete(f"nodes/{args.node}/storage/{args.storage}/content/{args.volid}")
    task_info = handle_task_result(
        client,
        result,
        default_wait=True,
        wait_flag=args.wait,
        no_wait_flag=args.no_wait,
        timeout=args.timeout,
        poll_interval=args.poll_interval or DEFAULT_POLL_INTERVAL,
        node=args.node,
    )
    return {
        "success": True,
        "operation": "backup.delete",
        "profile": client.config.profile_name,
        "node": args.node,
        "storage": args.storage,
        "volid": args.volid,
        **task_info,
    }
