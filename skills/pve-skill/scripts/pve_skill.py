#!/usr/bin/env python3
"""Proxmox VE (PVE) REST API CLI for pve-skill."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Callable

# Ensure sibling pve_skill_lib package is importable regardless of cwd.
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from pve_skill_lib.client import PveClient
from pve_skill_lib.commands.agent import (
    cmd_agent_exec,
    cmd_agent_exec_status,
    cmd_agent_info,
    cmd_agent_network,
    cmd_agent_ping,
)
from pve_skill_lib.commands.backup import (
    cmd_backup_create,
    cmd_backup_delete,
    cmd_backup_list,
)
from pve_skill_lib.commands.console import (
    cmd_console_screenshot,
    cmd_console_sendkey,
    cmd_console_type,
)
from pve_skill_lib.commands.cluster import (
    cmd_cluster_nextid,
    cmd_cluster_resources,
    cmd_cluster_status,
    cmd_node_list,
    cmd_node_services,
    cmd_node_status,
    cmd_task_list,
    cmd_task_log,
    cmd_task_status,
    cmd_task_stop,
    cmd_task_wait,
)
from pve_skill_lib.commands.guest import (
    cmd_guest_clone,
    cmd_guest_config_delete,
    cmd_guest_config_get,
    cmd_guest_config_set,
    cmd_guest_delete,
    cmd_guest_list,
    cmd_guest_power,
    cmd_guest_status,
    cmd_lxc_create,
    cmd_vm_create,
)
from pve_skill_lib.commands.profile import (
    cmd_profile_list,
    cmd_profile_remove,
    cmd_profile_show,
    cmd_profile_test,
    cmd_profile_upsert,
    cmd_profile_use,
)
from pve_skill_lib.commands.raw import cmd_raw
from pve_skill_lib.commands.snapshot import (
    cmd_snapshot_create,
    cmd_snapshot_delete,
    cmd_snapshot_list,
    cmd_snapshot_rollback,
)
from pve_skill_lib.commands.storage import (
    cmd_storage_content,
    cmd_storage_delete,
    cmd_storage_download_url,
    cmd_storage_list,
    cmd_storage_upload,
)
from pve_skill_lib.config import get_config_dir, resolve_connection
from pve_skill_lib.errors import PveSkillError
from pve_skill_lib.formatting import DEFAULT_MAX_OUTPUT_BYTES, emit_json


def _add_connection_flags(parser: argparse.ArgumentParser, *, suppress_defaults: bool) -> None:
    d_none = argparse.SUPPRESS if suppress_defaults else None
    d_false = argparse.SUPPRESS if suppress_defaults else False
    group = parser.add_argument_group("connection options")
    group.add_argument("--config-dir", default=d_none, help="Override profile config directory")
    group.add_argument("--profile", default=d_none, help="Saved PVE profile name")
    group.add_argument("--host", default=d_none, help="PVE host or IP (overrides profile)")
    group.add_argument("--port", type=int, default=d_none, help="PVE API port (default: 8006)")
    group.add_argument(
        "--token-id",
        default=d_none,
        help="PVE API token ID in 'user@realm!tokenname' format",
    )
    group.add_argument(
        "--token-secret-env",
        default=d_none,
        help="Environment variable holding the API token secret",
    )
    group.add_argument(
        "--verify",
        action="store_true",
        default=d_false,
        help="Enable TLS certificate verification using system CAs",
    )
    group.add_argument(
        "--ca-cert",
        default=d_none,
        help="Path to CA certificate bundle (e.g. pve-root-ca.pem) for TLS verification",
    )
    group.add_argument(
        "--insecure",
        action="store_true",
        default=d_false,
        help="Skip TLS certificate verification (default unless enabled in profile/env)",
    )
    group.add_argument(
        "--http-timeout",
        type=float,
        default=d_none,
        help="HTTP request timeout in seconds (default: 30)",
    )


def _add_wait_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--wait", action="store_true", help="Wait for UPID task completion")
    parser.add_argument("--no-wait", action="store_true", help="Return UPID immediately without waiting")
    parser.add_argument("--timeout", type=float, default=None, help="Task wait timeout in seconds")
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=None,
        help="Task polling interval in seconds (default: 1.5)",
    )


def _add_target_flags(parser: argparse.ArgumentParser, *, include_type: bool = True) -> None:
    parser.add_argument("target", help="Numeric VMID or unique guest name")
    parser.add_argument("--node", default=None, help="Explicit PVE node name (skips lookup with --type)")
    if include_type:
        parser.add_argument(
            "--type",
            choices=["qemu", "lxc", "vm", "ct"],
            default=None,
            help="Explicit guest type (qemu/lxc)",
        )


def _add_param_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--param",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Extra PVE API parameter (repeatable)",
    )
    parser.add_argument("--json", default=None, help="JSON object of PVE API parameters")
    parser.add_argument("--json-file", default=None, help="Path to JSON file of PVE API parameters")


def build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="pve-skill",
        description="Operate Proxmox VE via REST API with structured JSON output.",
    )
    _add_connection_flags(root, suppress_defaults=False)

    conn_parent = argparse.ArgumentParser(add_help=False)
    _add_connection_flags(conn_parent, suppress_defaults=True)

    cfg_parent = argparse.ArgumentParser(add_help=False)
    cfg_parent.add_argument(
        "--config-dir", default=argparse.SUPPRESS, help="Override profile config directory"
    )

    top = root.add_subparsers(dest="domain", required=True)

    # --- profile ---
    p_profile = top.add_parser("profile", help="Manage named PVE cluster profiles")
    sp_profile = p_profile.add_subparsers(dest="action", required=True)

    p_plist = sp_profile.add_parser("list", parents=[cfg_parent], help="List saved profiles")
    p_plist.set_defaults(handler=cmd_profile_list, mode="profile", operation="profile.list")

    p_pshow = sp_profile.add_parser("show", parents=[cfg_parent], help="Show a saved profile")
    p_pshow.add_argument("name", help="Profile name")
    p_pshow.set_defaults(handler=cmd_profile_show, mode="profile", operation="profile.show")

    for sub_name in ("add", "set"):
        p_pup = sp_profile.add_parser(
            sub_name,
            parents=[cfg_parent],
            help="Add or update a saved PVE profile",
        )
        p_pup.add_argument("name", help="Profile name (e.g. homelab, prod)")
        p_pup.add_argument("--host", default=None, help="PVE host or IP")
        p_pup.add_argument("--port", type=int, default=None, help="PVE API port (default: 8006)")
        p_pup.add_argument("--token-id", default=None, help="API token ID (user@realm!tokenname)")
        p_pup.add_argument(
            "--token-secret-env",
            default=None,
            help="Store environment variable name holding the token secret",
        )
        p_pup.add_argument(
            "--token-secret-stdin",
            action="store_true",
            help="Read token secret from stdin and store in 0600 profiles.json",
        )
        p_pup.add_argument("--verify", action="store_true", help="Enable TLS verification")
        p_pup.add_argument("--ca-cert", default=None, help="Path to custom CA certificate")
        p_pup.add_argument("--insecure", action="store_true", help="Skip TLS verification")
        p_pup.add_argument("--http-timeout", type=float, default=None, help="HTTP timeout in seconds")
        p_pup.add_argument("--default", action="store_true", help="Set as default profile")
        p_pup.set_defaults(handler=cmd_profile_upsert, mode="profile", operation=f"profile.{sub_name}")

    p_puse = sp_profile.add_parser("use", parents=[cfg_parent], help="Set default profile")
    p_puse.add_argument("name", help="Profile name")
    p_puse.set_defaults(handler=cmd_profile_use, mode="profile", operation="profile.use")

    p_prm = sp_profile.add_parser("remove", parents=[cfg_parent], help="Remove a saved profile")
    p_prm.add_argument("name", help="Profile name")
    p_prm.add_argument("--yes", action="store_true", help="Confirm removal")
    p_prm.set_defaults(handler=cmd_profile_remove, mode="profile", operation="profile.remove")

    p_ptest = sp_profile.add_parser("test", parents=[conn_parent], help="Test PVE connectivity & auth")
    p_ptest.add_argument("name", nargs="?", default=None, help="Optional profile name to test")
    p_ptest.set_defaults(handler=cmd_profile_test, mode="profile_test", operation="profile.test")

    # --- cluster ---
    p_cluster = top.add_parser("cluster", help="Cluster inspection")
    sp_cluster = p_cluster.add_subparsers(dest="action", required=True)

    p_cstat = sp_cluster.add_parser("status", parents=[conn_parent], help="Cluster quorum & node status")
    p_cstat.set_defaults(handler=cmd_cluster_status, mode="client", operation="cluster.status")

    p_cres = sp_cluster.add_parser("resources", parents=[conn_parent], help="Cluster resources")
    p_cres.add_argument(
        "--type",
        choices=["vm", "storage", "node", "sdn"],
        default=None,
        help="Filter by resource type",
    )
    p_cres.set_defaults(handler=cmd_cluster_resources, mode="client", operation="cluster.resources")

    p_cnext = sp_cluster.add_parser("nextid", parents=[conn_parent], help="Get next free VMID")
    p_cnext.set_defaults(handler=cmd_cluster_nextid, mode="client", operation="cluster.nextid")

    # --- node ---
    p_node = top.add_parser("node", help="Node inspection")
    sp_node = p_node.add_subparsers(dest="action", required=True)

    p_nlist = sp_node.add_parser("list", parents=[conn_parent], help="List cluster nodes")
    p_nlist.set_defaults(handler=cmd_node_list, mode="client", operation="node.list")

    p_nstat = sp_node.add_parser("status", parents=[conn_parent], help="Inspect node status")
    p_nstat.add_argument("node", help="Node name")
    p_nstat.set_defaults(handler=cmd_node_status, mode="client", operation="node.status")

    p_nsvc = sp_node.add_parser("services", parents=[conn_parent], help="List node PVE services")
    p_nsvc.add_argument("node", help="Node name")
    p_nsvc.set_defaults(handler=cmd_node_services, mode="client", operation="node.services")

    # --- task ---
    p_task = top.add_parser("task", help="Inspect, wait on, or stop PVE UPID tasks")
    sp_task = p_task.add_subparsers(dest="action", required=True)

    p_tlist = sp_task.add_parser("list", parents=[conn_parent], help="List recent tasks")
    p_tlist.add_argument("--node", default=None, help="Filter by node")
    p_tlist.add_argument("--vmid", type=int, default=None, help="Filter by VMID")
    p_tlist.add_argument("--limit", type=int, default=50, help="Max tasks to return (default: 50)")
    p_tlist.add_argument("--errors-only", action="store_true", help="Return only failed tasks")
    p_tlist.set_defaults(handler=cmd_task_list, mode="client", operation="task.list")

    p_tstat = sp_task.add_parser("status", parents=[conn_parent], help="Get UPID task status")
    p_tstat.add_argument("upid", help="PVE UPID string")
    p_tstat.add_argument("--node", default=None, help="Override node parsed from UPID")
    p_tstat.set_defaults(handler=cmd_task_status, mode="client", operation="task.status")

    p_tlog = sp_task.add_parser("log", parents=[conn_parent], help="Fetch UPID task log")
    p_tlog.add_argument("upid", help="PVE UPID string")
    p_tlog.add_argument("--node", default=None, help="Override node parsed from UPID")
    p_tlog.add_argument("--start", type=int, default=0, help="Start line offset")
    p_tlog.add_argument("--limit", type=int, default=200, help="Max lines to fetch")
    p_tlog.add_argument(
        "--max-output-bytes",
        type=int,
        default=DEFAULT_MAX_OUTPUT_BYTES,
        help="Max log bytes in JSON output (0 disables truncation)",
    )
    p_tlog.set_defaults(handler=cmd_task_log, mode="client", operation="task.log")

    p_twait = sp_task.add_parser("wait", parents=[conn_parent], help="Wait for UPID completion")
    p_twait.add_argument("upid", help="PVE UPID string")
    p_twait.add_argument("--node", default=None, help="Override node parsed from UPID")
    p_twait.add_argument("--timeout", type=float, default=None, help="Timeout in seconds")
    p_twait.add_argument("--poll-interval", type=float, default=None, help="Poll interval in seconds")
    p_twait.set_defaults(handler=cmd_task_wait, mode="client", operation="task.wait")

    p_tstop = sp_task.add_parser("stop", parents=[conn_parent], help="Stop a running UPID task")
    p_tstop.add_argument("upid", help="PVE UPID string")
    p_tstop.add_argument("--node", default=None, help="Override node parsed from UPID")
    p_tstop.add_argument("--yes", action="store_true", help="Confirm stopping the task")
    p_tstop.set_defaults(handler=cmd_task_stop, mode="client", operation="task.stop")

    # --- guest ---
    p_guest = top.add_parser("guest", help="Unified VM (QEMU) and LXC lifecycle & config")
    sp_guest = p_guest.add_subparsers(dest="action", required=True)

    p_glist = sp_guest.add_parser("list", parents=[conn_parent], help="List VMs and LXC containers")
    p_glist.add_argument("--node", default=None, help="Filter by node")
    p_glist.add_argument("--type", choices=["qemu", "lxc", "vm", "ct"], default=None)
    p_glist.add_argument("--status", choices=["running", "stopped", "paused"], default=None)
    p_glist.add_argument("--search", default=None, help="Substring filter on name or VMID")
    p_glist.set_defaults(handler=cmd_guest_list, mode="client", operation="guest.list")

    p_gstat = sp_guest.add_parser("status", parents=[conn_parent], help="Get guest status")
    _add_target_flags(p_gstat)
    p_gstat.set_defaults(handler=cmd_guest_status, mode="client", operation="guest.status")

    p_gcfg = sp_guest.add_parser("config", help="Read, update, or delete guest configuration")
    sp_gcfg = p_gcfg.add_subparsers(dest="config_action", required=True)

    p_gcget = sp_gcfg.add_parser("get", parents=[conn_parent], help="Get guest configuration")
    _add_target_flags(p_gcget)
    p_gcget.set_defaults(handler=cmd_guest_config_get, mode="client", operation="guest.config.get")

    p_gcset = sp_gcfg.add_parser("set", parents=[conn_parent], help="Update guest configuration")
    _add_target_flags(p_gcset)
    p_gcset.add_argument("--name", default=None, help="Guest name (VM name / LXC hostname)")
    p_gcset.add_argument("--cores", type=int, default=None, help="CPU cores")
    p_gcset.add_argument("--memory", type=int, default=None, help="Memory in MiB")
    p_gcset.add_argument("--description", default=None, help="Description / notes")
    p_gcset.add_argument("--onboot", action=argparse.BooleanOptionalAction, default=None)
    p_gcset.add_argument("--tags", default=None, help="Semicolon-separated tags")
    _add_param_flags(p_gcset)
    _add_wait_flags(p_gcset)
    p_gcset.set_defaults(handler=cmd_guest_config_set, mode="client", operation="guest.config.set")

    p_gcdel = sp_gcfg.add_parser("delete", parents=[conn_parent], help="Delete guest config keys")
    _add_target_flags(p_gcdel)
    p_gcdel.add_argument("--keys", required=True, help="Comma-separated config keys to delete")
    p_gcdel.add_argument("--yes", action="store_true", help="Confirm deleting config keys")
    _add_wait_flags(p_gcdel)
    p_gcdel.set_defaults(
        handler=cmd_guest_config_delete, mode="client", operation="guest.config.delete"
    )

    for action_name, help_text, needs_yes in (
        ("start", "Start guest", False),
        ("shutdown", "Gracefully shut down guest", False),
        ("reboot", "Gracefully reboot guest", False),
        ("suspend", "Suspend QEMU VM", False),
        ("resume", "Resume suspended QEMU VM", False),
        ("stop", "Force power-off guest (requires --yes)", True),
        ("reset", "Force hard-reset QEMU VM (requires --yes)", True),
    ):
        p_act = sp_guest.add_parser(action_name, parents=[conn_parent], help=help_text)
        _add_target_flags(p_act)
        if action_name in {"shutdown", "reboot"}:
            p_act.add_argument(
                "--shutdown-timeout",
                type=int,
                default=None,
                help="PVE ACPI/guest shutdown timeout in seconds",
            )
        if action_name == "shutdown":
            p_act.add_argument(
                "--force-stop",
                action="store_true",
                help="Force stop if graceful shutdown times out (requires --yes)",
            )
            p_act.add_argument("--yes", action="store_true", help="Confirm --force-stop")
        if action_name == "suspend":
            p_act.add_argument("--to-disk", action="store_true", help="Hibernate VM RAM to disk")
        if needs_yes:
            p_act.add_argument("--yes", action="store_true", help=f"Confirm destructive {action_name}")
        _add_wait_flags(p_act)
        p_act.set_defaults(
            handler=lambda client, a, act=action_name: cmd_guest_power(client, a, act),
            mode="client",
            operation=f"guest.{action_name}",
        )

    p_gclone = sp_guest.add_parser("clone", parents=[conn_parent], help="Clone a VM or LXC container")
    _add_target_flags(p_gclone)
    p_gclone.add_argument("--newid", type=int, default=None, help="New VMID")
    p_gclone.add_argument("--auto-id", action="store_true", help="Allocate next free VMID automatically")
    p_gclone.add_argument("--name", default=None, help="Name (QEMU) or hostname (LXC) for clone")
    p_gclone.add_argument("--target-node", default=None, help="Target node for clone")
    p_gclone.add_argument("--storage", default=None, help="Target storage for full clone")
    p_gclone.add_argument("--full", action="store_true", help="Create a full copy instead of linked clone")
    p_gclone.add_argument("--description", default=None)
    p_gclone.add_argument("--pool", default=None)
    p_gclone.add_argument("--snapname", default=None, help="Clone from specific snapshot")
    _add_param_flags(p_gclone)
    _add_wait_flags(p_gclone)
    p_gclone.set_defaults(handler=cmd_guest_clone, mode="client", operation="guest.clone")

    p_gdel = sp_guest.add_parser("delete", parents=[conn_parent], help="Destroy a VM or LXC container")
    _add_target_flags(p_gdel)
    p_gdel.add_argument("--purge", action="store_true", help="Remove from HA, replication, and backup jobs")
    p_gdel.add_argument(
        "--destroy-unreferenced-disks",
        action="store_true",
        help="Destroy unreferenced disks owned by this guest",
    )
    p_gdel.add_argument("--force", action="store_true", help="Force destroy even if running (LXC)")
    p_gdel.add_argument("--yes", action="store_true", help="Confirm permanent destruction")
    _add_wait_flags(p_gdel)
    p_gdel.set_defaults(handler=cmd_guest_delete, mode="client", operation="guest.delete")

    # --- vm ---
    p_vm = top.add_parser("vm", help="QEMU VM creation")
    sp_vm = p_vm.add_subparsers(dest="action", required=True)
    p_vmc = sp_vm.add_parser("create", parents=[conn_parent], help="Create a new QEMU VM")
    p_vmc.add_argument("--node", required=True, help="Target PVE node")
    p_vmc.add_argument("--vmid", type=int, default=None, help="VMID to assign")
    p_vmc.add_argument("--auto-id", action="store_true", help="Allocate next free VMID automatically")
    p_vmc.add_argument("--name", default=None, help="VM name")
    p_vmc.add_argument("--cores", type=int, default=None, help="CPU cores per socket")
    p_vmc.add_argument("--sockets", type=int, default=None, help="CPU sockets")
    p_vmc.add_argument("--memory", type=int, default=None, help="Memory in MiB")
    p_vmc.add_argument("--ostype", default=None, help="PVE ostype (e.g. l26, win11)")
    p_vmc.add_argument("--scsihw", default=None, help="SCSI controller (e.g. virtio-scsi-single)")
    p_vmc.add_argument("--net0", default=None, help="NIC config (e.g. virtio,bridge=vmbr0)")
    p_vmc.add_argument("--iso", default=None, help="ISO volid (mounted as ide2,media=cdrom)")
    p_vmc.add_argument("--disk", default=None, help="Primary scsi0 disk spec (e.g. local-lvm:32)")
    p_vmc.add_argument("--boot", default=None, help="Boot order (e.g. order=scsi0;ide2)")
    p_vmc.add_argument("--agent", default=None, help="Guest agent setting (e.g. enabled=1)")
    p_vmc.add_argument("--onboot", action=argparse.BooleanOptionalAction, default=None)
    p_vmc.add_argument("--start", action="store_true", help="Start VM after creation")
    p_vmc.add_argument("--pool", default=None)
    p_vmc.add_argument("--description", default=None)
    _add_param_flags(p_vmc)
    _add_wait_flags(p_vmc)
    p_vmc.set_defaults(handler=cmd_vm_create, mode="client", operation="vm.create")

    # --- lxc ---
    p_lxc = top.add_parser("lxc", help="LXC container creation")
    sp_lxc = p_lxc.add_subparsers(dest="action", required=True)
    p_lxcc = sp_lxc.add_parser("create", parents=[conn_parent], help="Create a new LXC container")
    p_lxcc.add_argument("--node", required=True, help="Target PVE node")
    p_lxcc.add_argument("--vmid", type=int, default=None, help="CT ID to assign")
    p_lxcc.add_argument("--auto-id", action="store_true", help="Allocate next free VMID automatically")
    p_lxcc.add_argument("--hostname", default=None, help="Container hostname")
    p_lxcc.add_argument("--ostemplate", default=None, help="Template volid (e.g. local:vztmpl/...)")
    p_lxcc.add_argument("--cores", type=int, default=None)
    p_lxcc.add_argument("--memory", type=int, default=None, help="Memory in MiB")
    p_lxcc.add_argument("--swap", type=int, default=None, help="Swap in MiB")
    p_lxcc.add_argument("--rootfs", default=None, help="Rootfs spec (e.g. local-lvm:8)")
    p_lxcc.add_argument("--storage", default=None, help="Default storage")
    p_lxcc.add_argument("--net0", default=None, help="NIC spec (e.g. name=eth0,bridge=vmbr0,ip=dhcp)")
    p_lxcc.add_argument("--unprivileged", action=argparse.BooleanOptionalAction, default=None)
    p_lxcc.add_argument("--features", default=None, help="Container features (e.g. nesting=1)")
    p_lxcc.add_argument("--onboot", action=argparse.BooleanOptionalAction, default=None)
    p_lxcc.add_argument("--start", action="store_true", help="Start container after creation")
    p_lxcc.add_argument("--pool", default=None)
    p_lxcc.add_argument("--description", default=None)
    p_lxcc.add_argument("--password-env", default=None, help="Env var holding root password")
    p_lxcc.add_argument("--ssh-public-keys-file", default=None, help="File with SSH public keys")
    _add_param_flags(p_lxcc)
    _add_wait_flags(p_lxcc)
    p_lxcc.set_defaults(handler=cmd_lxc_create, mode="client", operation="lxc.create")

    # --- snapshot ---
    p_snap = top.add_parser("snapshot", help="VM/LXC snapshot management")
    sp_snap = p_snap.add_subparsers(dest="action", required=True)

    p_slist = sp_snap.add_parser("list", parents=[conn_parent], help="List guest snapshots")
    _add_target_flags(p_slist)
    p_slist.set_defaults(handler=cmd_snapshot_list, mode="client", operation="snapshot.list")

    p_screate = sp_snap.add_parser("create", parents=[conn_parent], help="Create a snapshot")
    _add_target_flags(p_screate)
    p_screate.add_argument("--name", required=True, help="Snapshot name")
    p_screate.add_argument("--description", default=None)
    p_screate.add_argument("--vmstate", action="store_true", help="Include RAM state (QEMU only)")
    _add_wait_flags(p_screate)
    p_screate.set_defaults(handler=cmd_snapshot_create, mode="client", operation="snapshot.create")

    p_srb = sp_snap.add_parser("rollback", parents=[conn_parent], help="Rollback to a snapshot")
    _add_target_flags(p_srb)
    p_srb.add_argument("--name", required=True, help="Snapshot name")
    p_srb.add_argument("--start", action="store_true", help="Start guest after rollback")
    p_srb.add_argument("--yes", action="store_true", help="Confirm destructive rollback")
    _add_wait_flags(p_srb)
    p_srb.set_defaults(handler=cmd_snapshot_rollback, mode="client", operation="snapshot.rollback")

    p_sdel = sp_snap.add_parser("delete", parents=[conn_parent], help="Delete a snapshot")
    _add_target_flags(p_sdel)
    p_sdel.add_argument("--name", required=True, help="Snapshot name")
    p_sdel.add_argument("--force", action="store_true", help="Force removal from config even if disk delete fails")
    p_sdel.add_argument("--yes", action="store_true", help="Confirm snapshot deletion")
    _add_wait_flags(p_sdel)
    p_sdel.set_defaults(handler=cmd_snapshot_delete, mode="client", operation="snapshot.delete")

    # --- backup ---
    p_bak = top.add_parser("backup", help="vzdump backup listing, creation, and deletion")
    sp_bak = p_bak.add_subparsers(dest="action", required=True)

    p_blist = sp_bak.add_parser("list", parents=[conn_parent], help="List backup archives")
    p_blist.add_argument("--node", default=None)
    p_blist.add_argument("--storage", default=None)
    p_blist.add_argument("--vmid", type=int, default=None)
    p_blist.set_defaults(handler=cmd_backup_list, mode="client", operation="backup.list")

    p_bcreate = sp_bak.add_parser("create", parents=[conn_parent], help="Trigger a vzdump backup")
    _add_target_flags(p_bcreate)
    p_bcreate.add_argument("--storage", required=True, help="Target backup storage")
    p_bcreate.add_argument("--mode", choices=["snapshot", "suspend", "stop"], default="snapshot")
    p_bcreate.add_argument("--compress", choices=["zstd", "gzip", "lzo", "0"], default="zstd")
    p_bcreate.add_argument("--notes-template", default=None)
    p_bcreate.add_argument("--protected", action="store_true", help="Mark backup as protected")
    _add_param_flags(p_bcreate)
    _add_wait_flags(p_bcreate)
    p_bcreate.set_defaults(handler=cmd_backup_create, mode="client", operation="backup.create")

    p_bdel = sp_bak.add_parser("delete", parents=[conn_parent], help="Delete a backup archive volume")
    p_bdel.add_argument("--node", required=True)
    p_bdel.add_argument("--storage", required=True)
    p_bdel.add_argument("--volid", required=True, help="Full volume ID (e.g. local:backup/vzdump-...)")
    p_bdel.add_argument("--yes", action="store_true", help="Confirm backup deletion")
    _add_wait_flags(p_bdel)
    p_bdel.set_defaults(handler=cmd_backup_delete, mode="client", operation="backup.delete")

    # --- agent ---
    p_agent = top.add_parser("agent", help="QEMU Guest Agent interaction")
    sp_agent = p_agent.add_subparsers(dest="action", required=True)

    p_aping = sp_agent.add_parser("ping", parents=[conn_parent], help="Ping QEMU Guest Agent")
    _add_target_flags(p_aping)
    p_aping.set_defaults(handler=cmd_agent_ping, mode="client", operation="agent.ping")

    p_ainfo = sp_agent.add_parser("info", parents=[conn_parent], help="Get OS, hostname, and agent info")
    _add_target_flags(p_ainfo)
    p_ainfo.set_defaults(handler=cmd_agent_info, mode="client", operation="agent.info")

    p_anet = sp_agent.add_parser("network", parents=[conn_parent], help="Get guest NICs and IP addresses")
    _add_target_flags(p_anet)
    p_anet.set_defaults(handler=cmd_agent_network, mode="client", operation="agent.network")

    p_aexec = sp_agent.add_parser("exec", parents=[conn_parent], help="Execute a command inside the VM")
    _add_target_flags(p_aexec)
    p_aexec.add_argument("--input-data", default=None, help="Optional stdin string for the command")
    p_aexec.add_argument("--no-wait", action="store_true", help="Return exec PID immediately")
    p_aexec.add_argument("--timeout", type=float, default=60.0, help="Wait timeout in seconds (default: 60)")
    p_aexec.add_argument("--poll-interval", type=float, default=0.5, help="Poll interval in seconds")
    p_aexec.add_argument(
        "--max-output-bytes",
        type=int,
        default=DEFAULT_MAX_OUTPUT_BYTES,
        help="Max stdout/stderr bytes in JSON output",
    )
    p_aexec.add_argument("command", nargs=argparse.REMAINDER, help="Command and arguments after '--'")
    p_aexec.set_defaults(handler=cmd_agent_exec, mode="client", operation="agent.exec")

    p_aestat = sp_agent.add_parser(
        "exec-status", parents=[conn_parent], help="Check status of an async agent exec PID"
    )
    _add_target_flags(p_aestat)
    p_aestat.add_argument("--pid", type=int, required=True, help="Guest agent exec PID")
    p_aestat.add_argument(
        "--max-output-bytes",
        type=int,
        default=DEFAULT_MAX_OUTPUT_BYTES,
    )
    p_aestat.set_defaults(handler=cmd_agent_exec_status, mode="client", operation="agent.exec_status")

    # --- console ---
    p_cons = top.add_parser("console", help="QEMU VM VNC screenshot and keystroke injection")
    sp_cons = p_cons.add_subparsers(dest="action", required=True)

    p_cshot = sp_cons.add_parser(
        "screenshot", parents=[conn_parent], help="Capture VM VNC framebuffer to a PNG image"
    )
    _add_target_flags(p_cshot)
    p_cshot.add_argument("--output", "-o", required=True, help="Output PNG file path")
    p_cshot.add_argument("--timeout", type=float, default=15.0, help="VNC timeout in seconds")
    p_cshot.set_defaults(
        handler=cmd_console_screenshot, mode="client", operation="console.screenshot"
    )

    p_ckey = sp_cons.add_parser(
        "sendkey", parents=[conn_parent], help="Send one or more QEMU key tokens (e.g. ret, tab, down)"
    )
    _add_target_flags(p_ckey)
    p_ckey.add_argument("--delay", type=float, default=0.1, help="Delay between keys in seconds")
    p_ckey.add_argument("keys", nargs="+", help="QEMU key names (ret, esc, down, ctrl-alt-delete, ...)")
    p_ckey.set_defaults(handler=cmd_console_sendkey, mode="client", operation="console.sendkey")

    p_ctype = sp_cons.add_parser(
        "type", parents=[conn_parent], help="Type an ASCII string into VM console via sendkey"
    )
    _add_target_flags(p_ctype)
    p_ctype.add_argument("--text", required=True, help="ASCII text to type")
    p_ctype.add_argument("--enter", action="store_true", help="Press Enter (ret) after typing")
    p_ctype.add_argument("--delay", type=float, default=0.05, help="Delay between keys in seconds")
    p_ctype.set_defaults(handler=cmd_console_type, mode="client", operation="console.type")

    # --- storage ---
    p_st = top.add_parser("storage", help="Storage pools, volumes, ISO/template download & upload")
    sp_st = p_st.add_subparsers(dest="action", required=True)

    p_stlist = sp_st.add_parser("list", parents=[conn_parent], help="List storage pools")
    p_stlist.add_argument("--node", default=None)
    p_stlist.add_argument("--content", default=None, help="Filter by content type (iso, vztmpl, images, backup)")
    p_stlist.set_defaults(handler=cmd_storage_list, mode="client", operation="storage.list")

    p_stcnt = sp_st.add_parser("content", parents=[conn_parent], help="List volumes in a storage pool")
    p_stcnt.add_argument("--node", required=True)
    p_stcnt.add_argument("--storage", required=True)
    p_stcnt.add_argument("--content", default=None, help="Filter by content type")
    p_stcnt.add_argument("--vmid", type=int, default=None)
    p_stcnt.set_defaults(handler=cmd_storage_content, mode="client", operation="storage.content")

    p_stdl = sp_st.add_parser(
        "download-url", parents=[conn_parent], help="Have PVE download an ISO or CT template from URL"
    )
    p_stdl.add_argument("--node", required=True)
    p_stdl.add_argument("--storage", required=True)
    p_stdl.add_argument("--content", required=True, choices=["iso", "vztmpl"])
    p_stdl.add_argument("--url", required=True)
    p_stdl.add_argument("--filename", required=True)
    p_stdl.add_argument("--checksum", default=None)
    p_stdl.add_argument("--checksum-algorithm", default=None)
    p_stdl.add_argument(
        "--verify-certificates",
        action=argparse.BooleanOptionalAction,
        default=None,
    )
    _add_wait_flags(p_stdl)
    p_stdl.set_defaults(handler=cmd_storage_download_url, mode="client", operation="storage.download_url")

    p_stup = sp_st.add_parser(
        "upload", parents=[conn_parent], help="Stream-upload a local ISO or CT template"
    )
    p_stup.add_argument("--node", required=True)
    p_stup.add_argument("--storage", required=True)
    p_stup.add_argument("--content", required=True, choices=["iso", "vztmpl"])
    p_stup.add_argument("--file", required=True, help="Path to local file")
    p_stup.add_argument("--checksum", default=None)
    p_stup.add_argument("--checksum-algorithm", default=None)
    _add_wait_flags(p_stup)
    p_stup.set_defaults(handler=cmd_storage_upload, mode="client", operation="storage.upload")

    p_stdel = sp_st.add_parser("delete", parents=[conn_parent], help="Delete a storage volume")
    p_stdel.add_argument("--node", required=True)
    p_stdel.add_argument("--storage", required=True)
    p_stdel.add_argument("--volid", required=True, help="Full volume ID")
    p_stdel.add_argument("--yes", action="store_true", help="Confirm volume deletion")
    _add_wait_flags(p_stdel)
    p_stdel.set_defaults(handler=cmd_storage_delete, mode="client", operation="storage.delete")

    # --- raw ---
    p_raw = top.add_parser("raw", parents=[conn_parent], help="Direct passthrough to any PVE REST API endpoint")
    p_raw.add_argument("method", help="HTTP method: GET, POST, PUT, DELETE")
    p_raw.add_argument("path", help="PVE API path (e.g. /cluster/firewall/rules)")
    p_raw.add_argument("--yes", action="store_true", help="Confirm mutating POST/PUT/DELETE request")
    _add_param_flags(p_raw)
    _add_wait_flags(p_raw)
    p_raw.set_defaults(handler=cmd_raw, mode="client", operation="raw")

    return root


def run_cli(
    argv: list[str] | None = None,
    *,
    client_factory: Callable[..., PveClient] = PveClient,
) -> tuple[int, dict[str, Any], list[str]]:
    """Parse arguments, execute command, and return (exit_code, payload, secrets)."""
    parser = build_parser()
    args = parser.parse_args(argv)
    operation = getattr(args, "operation", None)
    secrets: list[str] = []

    try:
        config_dir = get_config_dir(getattr(args, "config_dir", None))
        mode = args.mode
        if mode == "profile":
            payload = args.handler(args, config_dir)
            return 0, payload, secrets
        if mode == "profile_test":
            payload = args.handler(args, config_dir, client_factory=client_factory)
            return 0, payload, secrets

        conn = resolve_connection(
            config_dir=config_dir,
            profile_name=getattr(args, "profile", None),
            host=getattr(args, "host", None),
            port=getattr(args, "port", None),
            token_id=getattr(args, "token_id", None),
            token_secret_env=getattr(args, "token_secret_env", None),
            verify=getattr(args, "verify", False),
            insecure=getattr(args, "insecure", False),
            ca_cert=getattr(args, "ca_cert", None),
            http_timeout=getattr(args, "http_timeout", None),
        )
        secrets = list(conn.secrets)
        client = client_factory(conn)
        payload = args.handler(client, args)
        return 0, payload, secrets
    except PveSkillError as exc:
        return exc.exit_code, exc.to_payload(operation=operation), secrets
    except Exception as exc:
        payload = {
            "success": False,
            "error_type": "unexpected_error",
            "error": str(exc),
        }
        if operation:
            payload["operation"] = operation
        return 1, payload, secrets


def main(argv: list[str] | None = None) -> int:
    exit_code, payload, secrets = run_cli(argv)
    emit_json(payload, secrets=secrets)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
