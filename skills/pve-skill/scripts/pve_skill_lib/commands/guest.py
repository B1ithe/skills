"""Unified guest (VM/LXC) lifecycle, config, and dedicated vm/lxc create commands."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..client import PveClient
from ..errors import ConfigError, ConfirmationRequiredError, ValidationError
from ..formatting import merge_params
from ..resolver import resolve_guest
from ..tasks import DEFAULT_POLL_INTERVAL, handle_task_result


def _task_kwargs(args: Any, *, default_wait: bool, long_task: bool = False) -> dict[str, Any]:
    return {
        "default_wait": default_wait,
        "wait_flag": getattr(args, "wait", False),
        "no_wait_flag": getattr(args, "no_wait", False),
        "timeout": getattr(args, "timeout", None),
        "poll_interval": getattr(args, "poll_interval", None) or DEFAULT_POLL_INTERVAL,
        "long_task": long_task,
    }


def _resolve_new_vmid(client: PveClient, vmid: int | None, auto_id: bool) -> int:
    if vmid is not None and auto_id:
        raise ValidationError("Cannot pass both --vmid/--newid and --auto-id.")
    if vmid is not None:
        return vmid
    if auto_id:
        return int(client.get("cluster/nextid"))
    raise ValidationError("Specify an explicit VMID (--vmid / --newid) or pass --auto-id.")


def cmd_guest_list(client: PveClient, args: Any) -> dict[str, Any]:
    resources = client.get("cluster/resources", {"type": "vm"}) or []
    guests: list[dict[str, Any]] = []
    search_kw = (args.search or "").strip().lower()
    want_type = None
    if args.type:
        want_type = "qemu" if args.type in {"vm", "qemu"} else "lxc"

    for item in resources:
        if item.get("type") not in {"qemu", "lxc"}:
            continue
        if args.node and item.get("node") != args.node:
            continue
        if want_type and item.get("type") != want_type:
            continue
        if args.status and item.get("status") != args.status:
            continue
        if search_kw:
            name_s = str(item.get("name", "")).lower()
            vmid_s = str(item.get("vmid", ""))
            if search_kw not in name_s and search_kw not in vmid_s:
                continue
        guests.append(
            {
                "vmid": item.get("vmid"),
                "name": item.get("name"),
                "node": item.get("node"),
                "type": item.get("type"),
                "status": item.get("status"),
                "template": bool(item.get("template", 0)),
                "cpus": item.get("maxcpu"),
                "cpu_usage": item.get("cpu"),
                "mem_bytes": item.get("mem"),
                "maxmem_bytes": item.get("maxmem"),
                "disk_bytes": item.get("disk"),
                "maxdisk_bytes": item.get("maxdisk"),
                "uptime": item.get("uptime"),
                "tags": item.get("tags"),
            }
        )

    guests.sort(key=lambda g: (int(g["vmid"]) if g.get("vmid") is not None else 0))
    return {
        "success": True,
        "operation": "guest.list",
        "profile": client.config.profile_name,
        "count": len(guests),
        "guests": guests,
    }


def cmd_guest_status(client: PveClient, args: Any) -> dict[str, Any]:
    target = resolve_guest(client, args.target, node=args.node, guest_type=args.type)
    status = client.get(f"{target.base_path}/status/current") or {}
    return {
        "success": True,
        "operation": "guest.status",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        "status": status,
    }


def cmd_guest_config_get(client: PveClient, args: Any) -> dict[str, Any]:
    target = resolve_guest(client, args.target, node=args.node, guest_type=args.type)
    config = client.get(f"{target.base_path}/config") or {}
    return {
        "success": True,
        "operation": "guest.config.get",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        "config": config,
    }


def cmd_guest_config_set(client: PveClient, args: Any) -> dict[str, Any]:
    target = resolve_guest(client, args.target, node=args.node, guest_type=args.type)
    named: dict[str, Any] = {}
    if args.name is not None:
        key = "hostname" if target.guest_type == "lxc" else "name"
        named[key] = args.name
    if args.cores is not None:
        named["cores"] = args.cores
    if args.memory is not None:
        named["memory"] = args.memory
    if args.description is not None:
        named["description"] = args.description
    if args.onboot is not None:
        named["onboot"] = 1 if args.onboot else 0
    if args.tags is not None:
        named["tags"] = args.tags

    params = merge_params(
        json_str=args.json,
        json_file=args.json_file,
        named=named,
        param_items=args.param,
    )
    if not params:
        raise ValidationError("No configuration parameters provided.")

    result = client.put(f"{target.base_path}/config", params)
    task_info = handle_task_result(
        client,
        result,
        node=target.node,
        **_task_kwargs(args, default_wait=True),
    )
    return {
        "success": True,
        "operation": "guest.config.set",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        "updated_keys": sorted(params.keys()),
        **task_info,
    }


def cmd_guest_config_delete(client: PveClient, args: Any) -> dict[str, Any]:
    if not args.yes:
        raise ConfirmationRequiredError("guest.config.delete")
    keys = [k.strip() for k in args.keys.split(",") if k.strip()]
    if not keys:
        raise ValidationError("--keys must specify at least one configuration key.")
    target = resolve_guest(client, args.target, node=args.node, guest_type=args.type)
    result = client.put(f"{target.base_path}/config", {"delete": ",".join(keys)})
    task_info = handle_task_result(
        client,
        result,
        node=target.node,
        **_task_kwargs(args, default_wait=True),
    )
    return {
        "success": True,
        "operation": "guest.config.delete",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        "deleted_keys": keys,
        **task_info,
    }


def cmd_guest_power(client: PveClient, args: Any, action: str) -> dict[str, Any]:
    destructive = action in {"stop", "reset"} or (
        action == "shutdown" and getattr(args, "force_stop", False)
    )
    if destructive and not getattr(args, "yes", False):
        raise ConfirmationRequiredError(
            f"guest.{action}",
            hint="Use --yes after verifying target VMID/name/node with the user.",
        )

    require_type = "qemu" if action in {"reset", "suspend", "resume"} else None
    target = resolve_guest(
        client,
        args.target,
        node=args.node,
        guest_type=args.type,
        require_type=require_type,
    )

    params: dict[str, Any] = {}
    if action in {"shutdown", "reboot"} and getattr(args, "shutdown_timeout", None) is not None:
        params["timeout"] = args.shutdown_timeout
    if action == "shutdown" and getattr(args, "force_stop", False):
        params["forceStop"] = 1
    if action == "suspend" and getattr(args, "to_disk", False):
        params["todisk"] = 1

    result = client.post(f"{target.base_path}/status/{action}", params)
    task_info = handle_task_result(
        client,
        result,
        node=target.node,
        **_task_kwargs(args, default_wait=True),
    )
    return {
        "success": True,
        "operation": f"guest.{action}",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        **task_info,
    }


def cmd_guest_clone(client: PveClient, args: Any) -> dict[str, Any]:
    target = resolve_guest(client, args.target, node=args.node, guest_type=args.type)
    newid = _resolve_new_vmid(client, args.newid, args.auto_id)

    named: dict[str, Any] = {"newid": newid}
    if args.name is not None:
        name_key = "hostname" if target.guest_type == "lxc" else "name"
        named[name_key] = args.name
    if args.target_node is not None:
        named["target"] = args.target_node
    if args.storage is not None:
        named["storage"] = args.storage
    if args.full:
        named["full"] = 1
    if args.description is not None:
        named["description"] = args.description
    if args.pool is not None:
        named["pool"] = args.pool
    if args.snapname is not None:
        named["snapname"] = args.snapname

    params = merge_params(
        json_str=args.json,
        json_file=args.json_file,
        named=named,
        param_items=args.param,
    )
    result = client.post(f"{target.base_path}/clone", params)
    task_info = handle_task_result(
        client,
        result,
        node=target.node,
        **_task_kwargs(args, default_wait=False, long_task=True),
    )
    return {
        "success": True,
        "operation": "guest.clone",
        "profile": client.config.profile_name,
        "source": target.to_dict(),
        "newid": newid,
        **task_info,
    }


def cmd_guest_delete(client: PveClient, args: Any) -> dict[str, Any]:
    if not args.yes:
        raise ConfirmationRequiredError(
            "guest.delete",
            hint="Verify VMID, name, node, and disk purge flags with the user before passing --yes.",
        )
    target = resolve_guest(client, args.target, node=args.node, guest_type=args.type)
    params: dict[str, Any] = {}
    if args.purge:
        params["purge"] = 1
    if args.destroy_unreferenced_disks:
        params["destroy-unreferenced-disks"] = 1
    if args.force:
        params["force"] = 1

    result = client.delete(target.base_path, params)
    task_info = handle_task_result(
        client,
        result,
        node=target.node,
        **_task_kwargs(args, default_wait=True),
    )
    return {
        "success": True,
        "operation": "guest.delete",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        "purge": bool(args.purge),
        **task_info,
    }


def cmd_vm_create(client: PveClient, args: Any) -> dict[str, Any]:
    vmid = _resolve_new_vmid(client, args.vmid, args.auto_id)
    named: dict[str, Any] = {"vmid": vmid}
    if args.name is not None:
        named["name"] = args.name
    if args.cores is not None:
        named["cores"] = args.cores
    if args.sockets is not None:
        named["sockets"] = args.sockets
    if args.memory is not None:
        named["memory"] = args.memory
    if args.ostype is not None:
        named["ostype"] = args.ostype
    if args.scsihw is not None:
        named["scsihw"] = args.scsihw
    if args.net0 is not None:
        named["net0"] = args.net0
    if args.iso is not None:
        named["ide2"] = args.iso if "media=" in args.iso else f"{args.iso},media=cdrom"
    if args.disk is not None:
        named["scsi0"] = args.disk
    if args.boot is not None:
        named["boot"] = args.boot
    if args.agent is not None:
        named["agent"] = args.agent
    if args.onboot is not None:
        named["onboot"] = 1 if args.onboot else 0
    if args.start:
        named["start"] = 1
    if args.pool is not None:
        named["pool"] = args.pool
    if args.description is not None:
        named["description"] = args.description

    params = merge_params(
        json_str=args.json,
        json_file=args.json_file,
        named=named,
        param_items=args.param,
    )
    result = client.post(f"nodes/{args.node}/qemu", params)
    task_info = handle_task_result(
        client,
        result,
        node=args.node,
        **_task_kwargs(args, default_wait=True),
    )
    return {
        "success": True,
        "operation": "vm.create",
        "profile": client.config.profile_name,
        "node": args.node,
        "vmid": vmid,
        "name": params.get("name"),
        **task_info,
    }


def cmd_lxc_create(client: PveClient, args: Any) -> dict[str, Any]:
    vmid = _resolve_new_vmid(client, args.vmid, args.auto_id)
    named: dict[str, Any] = {"vmid": vmid}
    if args.hostname is not None:
        named["hostname"] = args.hostname
    if args.ostemplate is not None:
        named["ostemplate"] = args.ostemplate
    if args.cores is not None:
        named["cores"] = args.cores
    if args.memory is not None:
        named["memory"] = args.memory
    if args.swap is not None:
        named["swap"] = args.swap
    if args.rootfs is not None:
        named["rootfs"] = args.rootfs
    if args.storage is not None:
        named["storage"] = args.storage
    if args.net0 is not None:
        named["net0"] = args.net0
    if args.unprivileged is not None:
        named["unprivileged"] = 1 if args.unprivileged else 0
    if args.features is not None:
        named["features"] = args.features
    if args.onboot is not None:
        named["onboot"] = 1 if args.onboot else 0
    if args.start:
        named["start"] = 1
    if args.pool is not None:
        named["pool"] = args.pool
    if args.description is not None:
        named["description"] = args.description
    if args.password_env is not None:
        pw = os.environ.get(args.password_env)
        if not pw:
            raise ConfigError(
                f"Environment variable '{args.password_env}' (from --password-env) is not set or empty."
            )
        named["password"] = pw
    if args.ssh_public_keys_file is not None:
        key_path = Path(args.ssh_public_keys_file).expanduser()
        if not key_path.is_file():
            raise ValidationError(f"SSH public keys file not found: {key_path}")
        named["ssh-public-keys"] = key_path.read_text(encoding="utf-8")

    params = merge_params(
        json_str=args.json,
        json_file=args.json_file,
        named=named,
        param_items=args.param,
    )
    if "ostemplate" not in params:
        raise ValidationError("LXC creation requires --ostemplate (or ostemplate in --json/--param).")

    result = client.post(f"nodes/{args.node}/lxc", params)
    task_info = handle_task_result(
        client,
        result,
        node=args.node,
        **_task_kwargs(args, default_wait=True),
    )
    return {
        "success": True,
        "operation": "lxc.create",
        "profile": client.config.profile_name,
        "node": args.node,
        "vmid": vmid,
        "hostname": params.get("hostname"),
        **task_info,
    }
