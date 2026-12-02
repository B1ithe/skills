"""QEMU VM console screenshot (VNC) and keystroke injection commands."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from ..client import PveClient
from ..errors import ValidationError
from ..resolver import resolve_guest
from ..vnc import capture_pve_vnc_screenshot

# Mapping from printable ASCII characters to QEMU QKeyCode names accepted by PVE /sendkey.
_CHAR_TO_QKEY: dict[str, str] = {
    " ": "spc",
    "\n": "ret",
    "\t": "tab",
    "-": "minus",
    "=": "equal",
    "[": "bracket_left",
    "]": "bracket_right",
    ";": "semicolon",
    "'": "apostrophe",
    "`": "grave_accent",
    "\\": "backslash",
    ",": "comma",
    ".": "dot",
    "/": "slash",
    "!": "shift-1",
    "@": "shift-2",
    "#": "shift-3",
    "$": "shift-4",
    "%": "shift-5",
    "^": "shift-6",
    "&": "shift-7",
    "*": "shift-8",
    "(": "shift-9",
    ")": "shift-0",
    "_": "shift-minus",
    "+": "shift-equal",
    "{": "shift-bracket_left",
    "}": "shift-bracket_right",
    ":": "shift-semicolon",
    '"': "shift-apostrophe",
    "~": "shift-grave_accent",
    "|": "shift-backslash",
    "<": "shift-comma",
    ">": "shift-dot",
    "?": "shift-slash",
}


def text_to_qemu_keys(text: str) -> list[str]:
    """Convert an ASCII string into a sequence of QEMU sendkey names."""
    keys: list[str] = []
    for ch in text:
        if "a" <= ch <= "z" or "0" <= ch <= "9":
            keys.append(ch)
        elif "A" <= ch <= "Z":
            keys.append(f"shift-{ch.lower()}")
        elif ch in _CHAR_TO_QKEY:
            keys.append(_CHAR_TO_QKEY[ch])
        else:
            raise ValidationError(
                f"Character {ch!r} cannot be mapped to a QEMU sendkey code; use 'console sendkey' for special keys."
            )
    return keys


def cmd_console_screenshot(
    client: PveClient,
    args: Any,
    *,
    capture_fn=capture_pve_vnc_screenshot,
) -> dict[str, Any]:
    target = resolve_guest(
        client, args.target, node=args.node, guest_type=args.type, require_type="qemu"
    )
    out_path = Path(args.output).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    proxy = client.post(f"{target.base_path}/vncproxy", {"websocket": 1}) or {}
    vnc_port = proxy.get("port")
    vnc_ticket = proxy.get("ticket")
    if not vnc_port or not vnc_ticket:
        raise ValidationError(
            "PVE vncproxy did not return port/ticket; ensure the VM is running and token has VM.Console."
        )

    result = capture_fn(
        client.config,
        node=target.node,
        vmid=target.vmid,
        vnc_port=vnc_port,
        vnc_ticket=str(vnc_ticket),
        timeout=args.timeout,
    )
    out_path.write_bytes(result.png_bytes)

    return {
        "success": True,
        "operation": "console.screenshot",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        "output_path": str(out_path),
        "width": result.width,
        "height": result.height,
        "size_bytes": len(result.png_bytes),
        "desktop_name": result.desktop_name,
    }


def cmd_console_sendkey(
    client: PveClient,
    args: Any,
    *,
    sleep_fn=time.sleep,
) -> dict[str, Any]:
    keys = [k.strip() for k in (args.keys or []) if k.strip()]
    if not keys:
        raise ValidationError("Provide at least one QEMU key name (e.g. ret, tab, down, ctrl-alt-delete).")
    target = resolve_guest(
        client, args.target, node=args.node, guest_type=args.type, require_type="qemu"
    )
    for idx, key in enumerate(keys):
        client.put(f"{target.base_path}/sendkey", {"key": key})
        if args.delay > 0 and idx < len(keys) - 1:
            sleep_fn(args.delay)

    return {
        "success": True,
        "operation": "console.sendkey",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        "keys_sent": keys,
        "count": len(keys),
    }


def cmd_console_type(
    client: PveClient,
    args: Any,
    *,
    sleep_fn=time.sleep,
) -> dict[str, Any]:
    keys = text_to_qemu_keys(args.text)
    if args.enter:
        keys.append("ret")
    if not keys:
        raise ValidationError("Nothing to type: --text is empty and --enter was not set.")
    target = resolve_guest(
        client, args.target, node=args.node, guest_type=args.type, require_type="qemu"
    )
    for idx, key in enumerate(keys):
        client.put(f"{target.base_path}/sendkey", {"key": key})
        if args.delay > 0 and idx < len(keys) - 1:
            sleep_fn(args.delay)

    return {
        "success": True,
        "operation": "console.type",
        "profile": client.config.profile_name,
        "target": target.to_dict(),
        "key_count": len(keys),
        "pressed_enter": bool(args.enter),
    }
