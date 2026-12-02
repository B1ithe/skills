"""Storage, ISO/template download-url, streaming upload, and volume deletion commands."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..client import PveClient
from ..errors import ConfirmationRequiredError, ValidationError
from ..tasks import DEFAULT_POLL_INTERVAL, handle_task_result


def cmd_storage_list(client: PveClient, args: Any) -> dict[str, Any]:
    if args.node:
        params: dict[str, Any] = {}
        if args.content:
            params["content"] = args.content
        items = client.get(f"nodes/{args.node}/storage", params) or []
    else:
        items = client.get("cluster/resources", {"type": "storage"}) or []
        if args.content:
            want = args.content.strip()
            items = [
                st
                for st in items
                if want in str(st.get("content", "")).split(",")
            ]
    return {
        "success": True,
        "operation": "storage.list",
        "profile": client.config.profile_name,
        "node": args.node,
        "count": len(items),
        "storages": items,
    }


def cmd_storage_content(client: PveClient, args: Any) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if args.content:
        params["content"] = args.content
    if args.vmid is not None:
        params["vmid"] = args.vmid
    items = client.get(f"nodes/{args.node}/storage/{args.storage}/content", params) or []
    return {
        "success": True,
        "operation": "storage.content",
        "profile": client.config.profile_name,
        "node": args.node,
        "storage": args.storage,
        "count": len(items),
        "volumes": items,
    }


def cmd_storage_download_url(client: PveClient, args: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "content": args.content,
        "url": args.url,
        "filename": args.filename,
    }
    if args.checksum:
        params["checksum"] = args.checksum
    if args.checksum_algorithm:
        params["checksum-algorithm"] = args.checksum_algorithm
    if args.verify_certificates is not None:
        params["verify-certificates"] = 1 if args.verify_certificates else 0

    result = client.post(
        f"nodes/{args.node}/storage/{args.storage}/download-url",
        params,
    )
    task_info = handle_task_result(
        client,
        result,
        default_wait=False,
        wait_flag=args.wait,
        no_wait_flag=args.no_wait,
        timeout=args.timeout,
        poll_interval=args.poll_interval or DEFAULT_POLL_INTERVAL,
        node=args.node,
        long_task=True,
    )
    return {
        "success": True,
        "operation": "storage.download_url",
        "profile": client.config.profile_name,
        "node": args.node,
        "storage": args.storage,
        "content": args.content,
        "filename": args.filename,
        **task_info,
    }


def cmd_storage_upload(client: PveClient, args: Any) -> dict[str, Any]:
    file_path = Path(args.file).expanduser()
    if not file_path.is_file():
        raise ValidationError(f"Upload file not found: {file_path}")
    size_bytes = file_path.stat().st_size

    extra_params: dict[str, Any] = {"content": args.content}
    if args.checksum:
        extra_params["checksum"] = args.checksum
    if args.checksum_algorithm:
        extra_params["checksum-algorithm"] = args.checksum_algorithm

    # Pass an open binary file handle so proxmoxer + requests-toolbelt streams it
    # without buffering large ISO/template files into memory.
    with file_path.open("rb") as fh:
        extra_params["filename"] = fh
        result = client.post(
            f"nodes/{args.node}/storage/{args.storage}/upload",
            extra_params,
        )

    task_info = handle_task_result(
        client,
        result,
        default_wait=False,
        wait_flag=args.wait,
        no_wait_flag=args.no_wait,
        timeout=args.timeout,
        poll_interval=args.poll_interval or DEFAULT_POLL_INTERVAL,
        node=args.node,
        long_task=True,
    )
    return {
        "success": True,
        "operation": "storage.upload",
        "profile": client.config.profile_name,
        "node": args.node,
        "storage": args.storage,
        "content": args.content,
        "filename": file_path.name,
        "size_bytes": size_bytes,
        **task_info,
    }


def cmd_storage_delete(client: PveClient, args: Any) -> dict[str, Any]:
    if not args.yes:
        raise ConfirmationRequiredError("storage.delete")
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
        "operation": "storage.delete",
        "profile": client.config.profile_name,
        "node": args.node,
        "storage": args.storage,
        "volid": args.volid,
        **task_info,
    }
