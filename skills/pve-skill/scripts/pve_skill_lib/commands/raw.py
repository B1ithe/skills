"""Generic raw PVE API passthrough command."""

from __future__ import annotations

from typing import Any

from ..client import PveClient
from ..errors import ConfirmationRequiredError, ValidationError
from ..formatting import merge_params
from ..tasks import DEFAULT_POLL_INTERVAL, handle_task_result, is_upid

ALLOWED_METHODS = {"GET", "POST", "PUT", "DELETE"}


def cmd_raw(client: PveClient, args: Any) -> dict[str, Any]:
    method = args.method.strip().upper()
    if method not in ALLOWED_METHODS:
        raise ValidationError(
            f"Unsupported HTTP method '{args.method}'. Choose from GET, POST, PUT, DELETE."
        )
    if method != "GET" and not args.yes:
        raise ConfirmationRequiredError(
            f"raw.{method.lower()}",
            hint="Mutating raw API calls require explicit --yes confirmation.",
        )

    params = merge_params(
        json_str=args.json,
        json_file=args.json_file,
        param_items=args.param,
    )
    clean_path = client.normalize_path(args.path)
    result = client.request(method, clean_path, params)

    payload: dict[str, Any] = {
        "success": True,
        "operation": f"raw.{method.lower()}",
        "profile": client.config.profile_name,
        "method": method,
        "path": f"/{clean_path}",
    }
    if is_upid(result):
        task_info = handle_task_result(
            client,
            result,
            default_wait=False,
            wait_flag=args.wait,
            no_wait_flag=args.no_wait,
            timeout=args.timeout,
            poll_interval=args.poll_interval or DEFAULT_POLL_INTERVAL,
        )
        payload.update(task_info)
    else:
        payload["data"] = result
    return payload
