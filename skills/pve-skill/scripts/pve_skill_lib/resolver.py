"""Auto-resolution of VM/LXC targets via /cluster/resources."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .client import PveClient
from .errors import (
    AmbiguousTargetError,
    InvalidTargetTypeError,
    TargetNotFoundError,
    ValidationError,
)


@dataclass(frozen=True)
class GuestTarget:
    node: str
    guest_type: str  # "qemu" | "lxc"
    vmid: int
    name: str | None = None
    status: str | None = None

    @property
    def base_path(self) -> str:
        return f"nodes/{self.node}/{self.guest_type}/{self.vmid}"

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "node": self.node,
            "type": self.guest_type,
            "vmid": self.vmid,
        }
        if self.name is not None:
            out["name"] = self.name
        if self.status is not None:
            out["status"] = self.status
        return out


def _normalize_guest_type(guest_type: str | None) -> str | None:
    if guest_type is None:
        return None
    low = guest_type.strip().lower()
    if low in {"vm", "qemu"}:
        return "qemu"
    if low in {"ct", "lxc"}:
        return "lxc"
    raise ValidationError(f"Invalid guest type '{guest_type}'. Expected 'qemu' or 'lxc'.")


def _candidate_dict(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "vmid": item.get("vmid"),
        "name": item.get("name"),
        "node": item.get("node"),
        "type": item.get("type"),
        "status": item.get("status"),
    }


def resolve_guest(
    client: PveClient,
    target: str | int,
    *,
    node: str | None = None,
    guest_type: str | None = None,
    require_type: str | None = None,
) -> GuestTarget:
    """Resolve VMID or guest name to (node, guest_type, vmid)."""
    norm_type = _normalize_guest_type(guest_type)
    norm_req = _normalize_guest_type(require_type)

    if norm_type and norm_req and norm_type != norm_req:
        raise InvalidTargetTypeError(
            f"Operation requires guest type '{norm_req}', but '--type {norm_type}' was specified."
        )

    effective_type = norm_type or norm_req
    target_str = str(target).strip()
    is_numeric = target_str.isdigit()

    # Fast path: numeric VMID + explicit node + explicit type -> skip extra lookup.
    if is_numeric and node and norm_type:
        return GuestTarget(
            node=node,
            guest_type=norm_type,
            vmid=int(target_str),
        )

    resources = client.get("cluster/resources", {"type": "vm"}) or []
    filtered: list[dict[str, Any]] = []
    for item in resources:
        item_type = item.get("type")
        if item_type not in {"qemu", "lxc"}:
            continue
        if node and item.get("node") != node:
            continue
        if norm_type and item_type != norm_type:
            continue
        filtered.append(item)

    matches: list[dict[str, Any]] = []
    if is_numeric:
        want_id = int(target_str)
        matches = [item for item in filtered if int(item.get("vmid", -1)) == want_id]
    else:
        # Exact case-sensitive name match first, then case-insensitive fallback.
        matches = [item for item in filtered if item.get("name") == target_str]
        if not matches:
            low_target = target_str.lower()
            matches = [
                item
                for item in filtered
                if isinstance(item.get("name"), str)
                and item["name"].lower() == low_target
            ]

        # PVE's /cluster/resources cache (pvestatd) can lag a few seconds before
        # populating 'name' on freshly created or cloned guests. Fall back to live
        # per-node /qemu and /lxc listings when a name lookup misses.
        if not matches:
            candidate_nodes: list[str] = []
            if node:
                candidate_nodes = [node]
            else:
                seen_nodes: set[str] = set()
                for item in resources:
                    n = item.get("node")
                    if n and n not in seen_nodes:
                        seen_nodes.add(str(n))
                        candidate_nodes.append(str(n))
                if not candidate_nodes:
                    for n_item in client.get("nodes") or []:
                        n = n_item.get("node")
                        if n and n not in seen_nodes:
                            seen_nodes.add(str(n))
                            candidate_nodes.append(str(n))

            query_types = [norm_type] if norm_type else ["qemu", "lxc"]
            live_items: list[dict[str, Any]] = []
            for n in candidate_nodes:
                for gtype in query_types:
                    try:
                        rows = client.get(f"nodes/{n}/{gtype}") or []
                    except Exception:
                        continue
                    for row in rows:
                        live_items.append(
                            {
                                "vmid": row.get("vmid"),
                                "name": row.get("name"),
                                "node": n,
                                "type": gtype,
                                "status": row.get("status"),
                            }
                        )

            matches = [item for item in live_items if item.get("name") == target_str]
            if not matches:
                low_target = target_str.lower()
                matches = [
                    item
                    for item in live_items
                    if isinstance(item.get("name"), str)
                    and item["name"].lower() == low_target
                ]

    if not matches:
        hint_parts = []
        if node:
            hint_parts.append(f"node={node}")
        if effective_type:
            hint_parts.append(f"type={effective_type}")
        scope = f" ({', '.join(hint_parts)})" if hint_parts else ""
        raise TargetNotFoundError(
            f"Guest '{target_str}' not found in cluster resources{scope}."
        )

    if len(matches) > 1:
        raise AmbiguousTargetError(
            f"Target '{target_str}' matched multiple guests. Specify VMID or --node/--type.",
            detail={"candidates": [_candidate_dict(m) for m in matches]},
        )

    hit = matches[0]
    hit_type = str(hit["type"])
    if norm_req and hit_type != norm_req:
        raise InvalidTargetTypeError(
            f"Guest '{hit.get('name') or hit.get('vmid')}' (vmid={hit.get('vmid')}, node={hit.get('node')}) "
            f"is of type '{hit_type}', but this command only supports '{norm_req}'."
        )

    return GuestTarget(
        node=str(hit["node"]),
        guest_type=hit_type,
        vmid=int(hit["vmid"]),
        name=hit.get("name"),
        status=hit.get("status"),
    )
