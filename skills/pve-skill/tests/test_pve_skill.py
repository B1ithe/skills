"""Comprehensive offline unit tests for pve-skill."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import pve_skill
from pve_skill_lib.client import PveClient
from pve_skill_lib.config import ConnectionConfig, parse_token_id, resolve_connection
from pve_skill_lib.commands.console import text_to_qemu_keys
from pve_skill_lib.errors import ConfigError, ValidationError
from pve_skill_lib.tasks import parse_upid_node, wait_for_task
from pve_skill_lib.vnc import (
    _WsByteReader,
    _capture_rfb_frame,
    des_encrypt_block,
    encode_png_rgb,
    vnc_auth_response,
)


class FakeResource:
    """Mock proxmoxer resource chain recording (method, path, kwargs)."""

    def __init__(self, api: "FakeProxmoxAPI", path: str = "") -> None:
        self._api = api
        self._path = path.strip("/")

    def __call__(self, path: str) -> "FakeResource":
        combined = "/".join(p for p in (self._path, path.strip("/")) if p)
        return FakeResource(self._api, combined)

    def get(self, **kwargs: Any) -> Any:
        return self._api.dispatch("GET", self._path, kwargs)

    def post(self, **kwargs: Any) -> Any:
        return self._api.dispatch("POST", self._path, kwargs)

    def put(self, **kwargs: Any) -> Any:
        return self._api.dispatch("PUT", self._path, kwargs)

    def delete(self, **kwargs: Any) -> Any:
        return self._api.dispatch("DELETE", self._path, kwargs)


class FakeProxmoxAPI(FakeResource):
    def __init__(self, routes: dict[tuple[str, str], Any] | None = None) -> None:
        super().__init__(self, "")
        self.routes = dict(routes or {})
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def dispatch(self, method: str, path: str, kwargs: dict[str, Any]) -> Any:
        self.calls.append((method, path, dict(kwargs)))
        key = (method, path)
        if key not in self.routes:
            raise AssertionError(f"Unexpected API call: {method} /{path} params={kwargs}")
        handler = self.routes[key]
        if callable(handler):
            return handler(kwargs)
        if isinstance(handler, list) and handler and isinstance(handler[0], tuple) and handler[0][0] == "__seq__":
            seq = handler[0][1]
            return seq.pop(0) if len(seq) > 1 else seq[0]
        return handler


def make_client_factory(fake_api: FakeProxmoxAPI):
    captured: list[ConnectionConfig] = []

    def factory(conn: ConnectionConfig) -> PveClient:
        captured.append(conn)
        return PveClient(conn, api=fake_api)

    factory.captured = captured  # type: ignore[attr-defined]
    return factory


SAMPLE_VM_RESOURCES = [
    {
        "vmid": 101,
        "name": "ubuntu-dev",
        "node": "pve1",
        "type": "qemu",
        "status": "running",
        "maxcpu": 4,
        "maxmem": 4294967296,
    },
    {
        "vmid": 102,
        "name": "nginx-ct",
        "node": "pve1",
        "type": "lxc",
        "status": "running",
        "maxcpu": 2,
        "maxmem": 1073741824,
    },
    {
        "vmid": 201,
        "name": "dup-vm",
        "node": "pve1",
        "type": "qemu",
        "status": "stopped",
    },
    {
        "vmid": 202,
        "name": "dup-vm",
        "node": "pve2",
        "type": "qemu",
        "status": "running",
    },
]

UPID_OK = "UPID:pve1:00001234:00005678:66A00000:qmstart:101:root@pam!agent:"
UPID_FAIL = "UPID:pve1:00009999:00005678:66A00001:qmstart:101:root@pam!agent:"
UPID_CLONE = "UPID:pve1:00002222:00005678:66A00002:qmclone:101:root@pam!agent:"


class PveSkillTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.config_dir = Path(self.tmpdir.name) / "pve-config"
        self.env_patch = mock.patch.dict(os.environ, {}, clear=False)
        self.env_patch.start()
        for key in list(os.environ):
            if key.startswith("PVE_"):
                os.environ.pop(key, None)

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmpdir.cleanup()

    def _seed_profile(self, name: str = "lab", secret: str = "super-secret-token-value") -> None:
        with mock.patch.object(sys, "stdin", io.StringIO(secret)):
            code, payload, _ = pve_skill.run_cli(
                [
                    "--config-dir",
                    str(self.config_dir),
                    "profile",
                    "add",
                    name,
                    "--host",
                    "https://192.0.2.10:8006/",
                    "--token-id",
                    "root@pam!agent",
                    "--token-secret-stdin",
                    "--default",
                ]
            )
        self.assertEqual(code, 0, payload)

    # --- Profile, config, TLS, redaction ---

    def test_profile_lifecycle_permissions_and_redaction(self) -> None:
        secret = "my-very-secret-uuid-1234"
        self._seed_profile("homelab", secret=secret)

        profiles_file = self.config_dir / "profiles.json"
        self.assertEqual(stat.S_IMODE(self.config_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(profiles_file.stat().st_mode), 0o600)

        code, listed, _ = pve_skill.run_cli(
            ["--config-dir", str(self.config_dir), "profile", "list"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(listed["default_profile"], "homelab")
        self.assertEqual(listed["profiles"][0]["secret_source"], "stored")
        self.assertEqual(listed["profiles"][0]["tls_mode"], "insecure")
        self.assertNotIn(secret, json.dumps(listed))

        # Update to env-based secret + verify TLS
        code, updated, _ = pve_skill.run_cli(
            [
                "--config-dir",
                str(self.config_dir),
                "profile",
                "set",
                "homelab",
                "--token-secret-env",
                "MY_PVE_SECRET",
                "--verify",
            ]
        )
        self.assertEqual(code, 0)
        self.assertEqual(updated["profile"]["secret_source"], "env:MY_PVE_SECRET")
        self.assertEqual(updated["profile"]["tls_mode"], "verify")

        # Removing without --yes must fail
        code, err, _ = pve_skill.run_cli(
            ["--config-dir", str(self.config_dir), "profile", "remove", "homelab"]
        )
        self.assertEqual(code, 3)
        self.assertTrue(err["requires_confirmation"])

        # Removing with --yes succeeds
        code, rm, _ = pve_skill.run_cli(
            ["--config-dir", str(self.config_dir), "profile", "remove", "homelab", "--yes"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(rm["removed"], "homelab")

    def test_symlink_config_rejected(self) -> None:
        real_dir = Path(self.tmpdir.name) / "real"
        real_dir.mkdir()
        link_dir = Path(self.tmpdir.name) / "link"
        link_dir.symlink_to(real_dir)
        code, payload, _ = pve_skill.run_cli(
            ["--config-dir", str(link_dir), "profile", "list"]
        )
        self.assertEqual(code, 2)
        self.assertEqual(payload["error_type"], "config_error")

    def test_tls_resolution_defaults_and_overrides(self) -> None:
        self._seed_profile("lab")
        # Default: insecure (verify_ssl=False)
        conn = resolve_connection(config_dir=self.config_dir)
        self.assertEqual(conn.host, "192.0.2.10")
        self.assertEqual(conn.port, 8006)
        self.assertIs(conn.verify_ssl, False)
        self.assertEqual(conn.tls_mode, "insecure")

        # --verify enables verification
        conn_v = resolve_connection(config_dir=self.config_dir, verify=True)
        self.assertIs(conn_v.verify_ssl, True)
        self.assertEqual(conn_v.tls_mode, "verify")

        # --ca-cert validates path existence
        ca_file = Path(self.tmpdir.name) / "pve-root-ca.pem"
        ca_file.write_text("DUMMY CA", encoding="utf-8")
        conn_ca = resolve_connection(config_dir=self.config_dir, ca_cert=str(ca_file))
        self.assertEqual(conn_ca.verify_ssl, str(ca_file))
        self.assertEqual(conn_ca.tls_mode, "ca_cert")

        with self.assertRaises(ConfigError):
            resolve_connection(config_dir=self.config_dir, ca_cert="/nonexistent/ca.pem")

    def test_parse_token_id_validation(self) -> None:
        self.assertEqual(parse_token_id("root@pam!agent"), ("root@pam", "agent"))
        with self.assertRaises(ValidationError):
            parse_token_id("root@pam")
        with self.assertRaises(ValidationError):
            parse_token_id("invalid!token")

    def test_profile_test_and_secret_redaction_in_error(self) -> None:
        secret = "leak-me-not-987654"
        self._seed_profile("lab", secret=secret)
        fake = FakeProxmoxAPI({("GET", "version"): {"version": "8.2.2", "release": "8.2"}})
        factory = make_client_factory(fake)
        code, payload, secrets = pve_skill.run_cli(
            ["--config-dir", str(self.config_dir), "profile", "test"],
            client_factory=factory,
        )
        self.assertEqual(code, 0)
        self.assertEqual(payload["version"]["version"], "8.2.2")
        self.assertNotIn(secret, json.dumps(payload))

    # --- Target auto-resolution ---

    def test_guest_auto_resolve_by_name_vmid_ambiguous_and_fastpath(self) -> None:
        self._seed_profile("lab")
        fake = FakeProxmoxAPI(
            {
                ("GET", "cluster/resources"): SAMPLE_VM_RESOURCES,
                ("GET", "nodes/pve1/qemu/101/status/current"): {"status": "running", "cpus": 4},
            }
        )
        factory = make_client_factory(fake)

        # Resolve by name
        code, res, _ = pve_skill.run_cli(
            ["--config-dir", str(self.config_dir), "guest", "status", "ubuntu-dev"],
            client_factory=factory,
        )
        self.assertEqual(code, 0)
        self.assertEqual(res["target"]["vmid"], 101)
        self.assertEqual(res["target"]["node"], "pve1")

        # Ambiguous duplicate name
        code, err, _ = pve_skill.run_cli(
            ["--config-dir", str(self.config_dir), "guest", "status", "dup-vm"],
            client_factory=factory,
        )
        self.assertEqual(code, 4)
        self.assertEqual(err["error_type"], "ambiguous_target")
        self.assertEqual(len(err["detail"]["candidates"]), 2)

        # Fast-path skips cluster/resources when VMID + --node + --type provided
        fake.calls.clear()
        code, res2, _ = pve_skill.run_cli(
            [
                "--config-dir",
                str(self.config_dir),
                "guest",
                "status",
                "101",
                "--node",
                "pve1",
                "--type",
                "qemu",
            ],
            client_factory=factory,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][1], "nodes/pve1/qemu/101/status/current")

        # Reject LXC on QEMU-only agent command
        code, lxc_err, _ = pve_skill.run_cli(
            ["--config-dir", str(self.config_dir), "agent", "ping", "nginx-ct"],
            client_factory=factory,
        )
        self.assertEqual(code, 2)
        self.assertEqual(lxc_err["error_type"], "invalid_target_type")

    def test_guest_name_fallback_for_fresh_vm_without_cached_name(self) -> None:
        """When /cluster/resources lags populating 'name', fall back to /nodes/{n}/qemu."""
        self._seed_profile("lab")
        fake = FakeProxmoxAPI(
            {
                ("GET", "cluster/resources"): [
                    {"vmid": 121, "node": "pve1", "type": "qemu", "status": "stopped"}
                ],
                ("GET", "nodes/pve1/qemu"): [
                    {"vmid": 121, "name": "fresh-clone", "status": "stopped"}
                ],
                ("GET", "nodes/pve1/lxc"): [],
                ("GET", "nodes/pve1/qemu/121/status/current"): {"status": "stopped"},
            }
        )
        factory = make_client_factory(fake)
        code, res, _ = pve_skill.run_cli(
            ["--config-dir", str(self.config_dir), "guest", "status", "fresh-clone"],
            client_factory=factory,
        )
        self.assertEqual(code, 0, res)
        self.assertEqual(res["target"]["vmid"], 121)
        self.assertEqual(res["target"]["name"], "fresh-clone")

    # --- UPID async task handling ---

    def test_upid_wait_ok_fail_with_log_and_timeout(self) -> None:
        self.assertEqual(parse_upid_node(UPID_OK), "pve1")
        self._seed_profile("lab")
        conn = resolve_connection(config_dir=self.config_dir)

        # 1. Success after polling
        seq_ok = [{"status": "running"}, {"status": "stopped", "exitstatus": "OK"}]
        fake_ok = FakeProxmoxAPI(
            {("GET", f"nodes/pve1/tasks/{UPID_OK}/status"): [("__seq__", seq_ok)]}
        )
        res = wait_for_task(
            PveClient(conn, api=fake_ok),
            UPID_OK,
            timeout=10,
            poll_interval=0.1,
            sleep_fn=lambda _: None,
        )
        self.assertEqual(res["task_status"], "OK")
        self.assertTrue(res["waited"])

        # 2. Failure attaches task_log_tail
        fake_fail = FakeProxmoxAPI(
            {
                ("GET", f"nodes/pve1/tasks/{UPID_FAIL}/status"): {
                    "status": "stopped",
                    "exitstatus": "TASK ERROR: start failed",
                },
                ("GET", f"nodes/pve1/tasks/{UPID_FAIL}/log"): [
                    {"n": 1, "t": "kvm: cannot allocate memory"},
                    {"n": 2, "t": "TASK ERROR: start failed"},
                ],
            }
        )
        with self.assertRaises(pve_skill.PveSkillError) as ctx:
            wait_for_task(
                PveClient(conn, api=fake_fail),
                UPID_FAIL,
                timeout=10,
                sleep_fn=lambda _: None,
            )
        self.assertEqual(ctx.exception.error_type, "task_failed")
        self.assertIn("kvm: cannot allocate memory", ctx.exception.detail["task_log_tail"])

        # 3. Timeout preserves UPID
        ticks = iter([0.0, 1.0, 2.5])
        fake_to = FakeProxmoxAPI(
            {("GET", f"nodes/pve1/tasks/{UPID_OK}/status"): {"status": "running"}}
        )
        with self.assertRaises(pve_skill.PveSkillError) as ctx_to:
            wait_for_task(
                PveClient(conn, api=fake_to),
                UPID_OK,
                timeout=2.0,
                poll_interval=0.5,
                sleep_fn=lambda _: None,
                monotonic_fn=lambda: next(ticks),
            )
        self.assertEqual(ctx_to.exception.error_type, "task_timeout")
        self.assertEqual(ctx_to.exception.detail["upid"], UPID_OK)

    def test_tiered_wait_defaults_short_vs_long(self) -> None:
        self._seed_profile("lab")
        fake = FakeProxmoxAPI(
            {
                ("GET", "cluster/resources"): SAMPLE_VM_RESOURCES,
                ("GET", "cluster/nextid"): "300",
                ("POST", "nodes/pve1/qemu/101/status/start"): UPID_OK,
                ("GET", f"nodes/pve1/tasks/{UPID_OK}/status"): {
                    "status": "stopped",
                    "exitstatus": "OK",
                },
                ("POST", "nodes/pve1/qemu/101/clone"): UPID_CLONE,
            }
        )
        factory = make_client_factory(fake)

        # Short task (start) waits by default
        code, start_res, _ = pve_skill.run_cli(
            ["--config-dir", str(self.config_dir), "guest", "start", "101"],
            client_factory=factory,
        )
        self.assertEqual(code, 0)
        self.assertTrue(start_res["waited"])
        self.assertEqual(start_res["task_status"], "OK")

        # Long task (clone) returns UPID without waiting by default
        code, clone_res, _ = pve_skill.run_cli(
            [
                "--config-dir",
                str(self.config_dir),
                "guest",
                "clone",
                "101",
                "--auto-id",
                "--name",
                "cloned-vm",
                "--full",
            ],
            client_factory=factory,
        )
        self.assertEqual(code, 0)
        self.assertFalse(clone_res["waited"])
        self.assertEqual(clone_res["upid"], UPID_CLONE)
        self.assertEqual(clone_res["newid"], 300)

    # --- Safety guardrails ---

    def test_destructive_operations_require_yes(self) -> None:
        self._seed_profile("lab")
        fake = FakeProxmoxAPI({})
        factory = make_client_factory(fake)

        guarded_commands = [
            ["guest", "stop", "101"],
            ["guest", "reset", "101"],
            ["guest", "shutdown", "101", "--force-stop"],
            ["guest", "delete", "101"],
            ["guest", "config", "delete", "101", "--keys", "tags"],
            ["snapshot", "rollback", "101", "--name", "s1"],
            ["snapshot", "delete", "101", "--name", "s1"],
            ["backup", "delete", "--node", "pve1", "--storage", "local", "--volid", "local:backup/x.vma"],
            ["storage", "delete", "--node", "pve1", "--storage", "local", "--volid", "local:iso/x.iso"],
            ["task", "stop", UPID_OK],
            ["raw", "POST", "/pools", "--param", "poolid=test"],
            ["raw", "PUT", "/cluster/options", "--param", "keyboard=en-us"],
            ["raw", "DELETE", "/pools/test"],
        ]

        for cmd in guarded_commands:
            code, payload, _ = pve_skill.run_cli(
                ["--config-dir", str(self.config_dir), *cmd],
                client_factory=factory,
            )
            self.assertEqual(code, 3, f"Expected exit 3 for {cmd}, got {payload}")
            self.assertEqual(payload["error_type"], "confirmation_required", cmd)
            self.assertTrue(payload.get("requires_confirmation"), cmd)
        # Ensure zero API calls were sent!
        self.assertEqual(fake.calls, [])

    # --- Domain commands ---

    def test_vm_and_lxc_create_param_merge(self) -> None:
        self._seed_profile("lab")
        captured_vm: dict[str, Any] = {}
        captured_lxc: dict[str, Any] = {}

        def on_vm_create(kwargs: dict[str, Any]) -> str:
            captured_vm.update(kwargs)
            return UPID_OK

        def on_lxc_create(kwargs: dict[str, Any]) -> str:
            captured_lxc.update(kwargs)
            return UPID_OK

        fake = FakeProxmoxAPI(
            {
                ("GET", "cluster/nextid"): "400",
                ("POST", "nodes/pve1/qemu"): on_vm_create,
                ("POST", "nodes/pve1/lxc"): on_lxc_create,
                ("GET", f"nodes/pve1/tasks/{UPID_OK}/status"): {
                    "status": "stopped",
                    "exitstatus": "OK",
                },
            }
        )
        factory = make_client_factory(fake)

        code, res, _ = pve_skill.run_cli(
            [
                "--config-dir",
                str(self.config_dir),
                "vm",
                "create",
                "--node",
                "pve1",
                "--auto-id",
                "--name",
                "web-1",
                "--cores",
                "2",
                "--memory",
                "2048",
                "--iso",
                "local:iso/ubuntu.iso",
                "--json",
                '{"cores": 1, "ciuser": "ubuntu", "onboot": true}',
                "--param",
                "memory=4096",
            ],
            client_factory=factory,
        )
        self.assertEqual(code, 0, res)
        # Precedence: json < named (--cores 2) < --param (memory=4096)
        self.assertEqual(captured_vm["vmid"], 400)
        self.assertEqual(captured_vm["cores"], 2)
        self.assertEqual(captured_vm["memory"], "4096")
        self.assertEqual(captured_vm["ciuser"], "ubuntu")
        self.assertEqual(captured_vm["onboot"], 1)
        self.assertEqual(captured_vm["ide2"], "local:iso/ubuntu.iso,media=cdrom")

        os.environ["LXC_ROOT_PW"] = "topsecret"
        code, res_ct, _ = pve_skill.run_cli(
            [
                "--config-dir",
                str(self.config_dir),
                "lxc",
                "create",
                "--node",
                "pve1",
                "--vmid",
                "401",
                "--hostname",
                "ct-1",
                "--ostemplate",
                "local:vztmpl/debian.tar.zst",
                "--unprivileged",
                "--password-env",
                "LXC_ROOT_PW",
            ],
            client_factory=factory,
        )
        self.assertEqual(code, 0, res_ct)
        self.assertEqual(captured_lxc["vmid"], 401)
        self.assertEqual(captured_lxc["unprivileged"], 1)
        self.assertEqual(captured_lxc["password"], "topsecret")

    def test_agent_exec_and_network(self) -> None:
        self._seed_profile("lab")
        exec_seq = [
            {"exited": 0},
            {"exited": 1, "exitcode": 0, "out-data": "Linux pve-vm 6.8\n", "err-data": ""},
        ]
        fake = FakeProxmoxAPI(
            {
                ("GET", "cluster/resources"): SAMPLE_VM_RESOURCES,
                ("GET", "nodes/pve1/qemu/101/agent/network-get-interfaces"): {
                    "result": [{"name": "eth0", "ip-addresses": [{"ip-address": "10.0.0.5"}]}]
                },
                ("POST", "nodes/pve1/qemu/101/agent/exec"): {"pid": 777},
                ("GET", "nodes/pve1/qemu/101/agent/exec-status"): [("__seq__", exec_seq)],
            }
        )
        factory = make_client_factory(fake)

        code, net, _ = pve_skill.run_cli(
            ["--config-dir", str(self.config_dir), "agent", "network", "ubuntu-dev"],
            client_factory=factory,
        )
        self.assertEqual(code, 0)
        self.assertEqual(net["interfaces"][0]["name"], "eth0")

        code, ex, _ = pve_skill.run_cli(
            [
                "--config-dir",
                str(self.config_dir),
                "agent",
                "exec",
                "101",
                "--poll-interval",
                "0.01",
                "--",
                "uname",
                "-a",
            ],
            client_factory=factory,
        )
        self.assertEqual(code, 0, ex)
        self.assertTrue(ex["exited"])
        self.assertEqual(ex["exitcode"], 0)
        self.assertIn("Linux pve-vm", ex["stdout"])

    def test_storage_upload_streams_file_handle_and_raw_passthrough(self) -> None:
        self._seed_profile("lab")
        iso_path = Path(self.tmpdir.name) / "test.iso"
        iso_path.write_bytes(b"ISO-BINARY-CONTENT")

        seen_stream = {"is_file_handle": False}

        def on_upload(kwargs: dict[str, Any]) -> str:
            fh = kwargs.get("filename")
            seen_stream["is_file_handle"] = hasattr(fh, "read") and not isinstance(fh, (bytes, str))
            return UPID_OK

        fake = FakeProxmoxAPI(
            {
                ("POST", "nodes/pve1/storage/local/upload"): on_upload,
                ("GET", "cluster/firewall/rules"): [{"pos": 0, "action": "ACCEPT"}],
                ("POST", "pools"): None,
            }
        )
        factory = make_client_factory(fake)

        code, up, _ = pve_skill.run_cli(
            [
                "--config-dir",
                str(self.config_dir),
                "storage",
                "upload",
                "--node",
                "pve1",
                "--storage",
                "local",
                "--content",
                "iso",
                "--file",
                str(iso_path),
            ],
            client_factory=factory,
        )
        self.assertEqual(code, 0, up)
        self.assertTrue(seen_stream["is_file_handle"])
        self.assertFalse(up["waited"])
        self.assertEqual(up["upid"], UPID_OK)

        # raw GET strips /api2/json prefix
        code, raw_get, _ = pve_skill.run_cli(
            ["--config-dir", str(self.config_dir), "raw", "GET", "/api2/json/cluster/firewall/rules"],
            client_factory=factory,
        )
        self.assertEqual(code, 0, raw_get)
        self.assertEqual(raw_get["path"], "/cluster/firewall/rules")
        self.assertEqual(raw_get["data"][0]["action"], "ACCEPT")

        # raw POST with --yes succeeds
        code, raw_post, _ = pve_skill.run_cli(
            [
                "--config-dir",
                str(self.config_dir),
                "raw",
                "POST",
                "/pools",
                "--param",
                "poolid=dev",
                "--yes",
            ],
            client_factory=factory,
        )
        self.assertEqual(code, 0, raw_post)

    def test_snapshot_vmstate_rejected_for_lxc_and_backup_list_discovery(self) -> None:
        self._seed_profile("lab")
        fake = FakeProxmoxAPI(
            {
                ("GET", "cluster/resources"): lambda kw: (
                    SAMPLE_VM_RESOURCES
                    if kw.get("type") == "vm"
                    else [
                        {"node": "pve1", "storage": "local", "content": "iso,backup,vztmpl"},
                        {"node": "pve1", "storage": "local-lvm", "content": "images,rootdir"},
                    ]
                ),
                ("GET", "nodes/pve1/storage/local/content"): [
                    {"volid": "local:backup/vzdump-qemu-101.vma.zst", "ctime": 1700000000}
                ],
            }
        )
        factory = make_client_factory(fake)

        code, err, _ = pve_skill.run_cli(
            [
                "--config-dir",
                str(self.config_dir),
                "snapshot",
                "create",
                "nginx-ct",
                "--name",
                "s1",
                "--vmstate",
            ],
            client_factory=factory,
        )
        self.assertEqual(code, 2)
        self.assertEqual(err["error_type"], "validation_error")

        code, bak, _ = pve_skill.run_cli(
            ["--config-dir", str(self.config_dir), "backup", "list"],
            client_factory=factory,
        )
        self.assertEqual(code, 0, bak)
        self.assertEqual(bak["count"], 1)
        self.assertEqual(bak["backups"][0]["storage"], "local")

    # --- VNC screenshot & console sendkey/type ---

    def test_des_known_answer_vector_png_and_rfb_capture(self) -> None:
        import struct

        # Official FIPS 46-3 DES known-answer test vector
        ct = des_encrypt_block(bytes.fromhex("0123456789ABCDEF"), bytes.fromhex("133457799BBCDFF1"))
        self.assertEqual(ct.hex().upper(), "85E813540F0AB405")

        resp = vnc_auth_response(b"\x01" * 16, "PVEVNC:ticket")
        self.assertEqual(len(resp), 16)

        png = encode_png_rgb(2, 2, bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 255]))
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

        # Simulate a full RFB 3.8 server over WebSocket with VNC Auth + Raw 2x2 frame
        challenge = b"\xAA" * 16
        server_init = struct.pack(">HH", 2, 2) + (b"\x00" * 16) + struct.pack(">I", 4) + b"QEMU"
        # 2x2 RGBX pixels
        pixels = bytes([255, 0, 0, 0, 0, 255, 0, 0, 0, 0, 255, 0, 128, 128, 128, 0])
        fb_update = struct.pack(">BBH", 0, 0, 1) + struct.pack(">HHHHi", 0, 0, 2, 2, 0) + pixels

        stream = b"".join(
            [
                b"RFB 003.008\n",
                b"\x01\x02",  # 1 security type: VNC Auth (2)
                challenge,
                struct.pack(">I", 0),  # SecurityResult OK
                server_init,
                fb_update,
            ]
        )

        class FakeWs:
            def __init__(self, payload: bytes) -> None:
                self._buf = bytearray(payload)
                self.sent: list[bytes] = []

            def recv(self) -> bytes:
                # Return small chunks to verify buffered recv_exact
                chunk = bytes(self._buf[:7])
                del self._buf[:7]
                return chunk

            def send_binary(self, data: bytes) -> None:
                self.sent.append(data)

        ws = FakeWs(stream)
        cap = _capture_rfb_frame(_WsByteReader(ws), password="secret-ticket")
        self.assertEqual((cap.width, cap.height, cap.desktop_name), (2, 2, "QEMU"))
        self.assertTrue(cap.png_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertIn(vnc_auth_response(challenge, "secret-ticket"), ws.sent)

    def test_console_sendkey_type_and_screenshot_cli(self) -> None:
        self._seed_profile("lab")
        self.assertEqual(text_to_qemu_keys("Hi-1!"), ["shift-h", "i", "minus", "1", "shift-1"])

        sent_keys: list[str] = []

        def on_sendkey(kwargs: dict[str, Any]) -> None:
            sent_keys.append(str(kwargs["key"]))

        fake = FakeProxmoxAPI(
            {
                ("GET", "cluster/resources"): SAMPLE_VM_RESOURCES,
                ("PUT", "nodes/pve1/qemu/101/sendkey"): on_sendkey,
                ("POST", "nodes/pve1/qemu/101/vncproxy"): {"port": 5901, "ticket": "PVEVNC:abc"},
            }
        )
        factory = make_client_factory(fake)

        code, res, _ = pve_skill.run_cli(
            ["--config-dir", str(self.config_dir), "console", "sendkey", "ubuntu-dev", "--delay", "0", "down", "ret"],
            client_factory=factory,
        )
        self.assertEqual(code, 0, res)
        self.assertEqual(sent_keys, ["down", "ret"])

        sent_keys.clear()
        code, res2, _ = pve_skill.run_cli(
            ["--config-dir", str(self.config_dir), "console", "type", "101", "--text", "ok", "--enter", "--delay", "0"],
            client_factory=factory,
        )
        self.assertEqual(code, 0, res2)
        self.assertEqual(sent_keys, ["o", "k", "ret"])

        # LXC rejected for console commands
        code, lxc_err, _ = pve_skill.run_cli(
            ["--config-dir", str(self.config_dir), "console", "sendkey", "nginx-ct", "ret"],
            client_factory=factory,
        )
        self.assertEqual(code, 2)
        self.assertEqual(lxc_err["error_type"], "invalid_target_type")


if __name__ == "__main__":
    unittest.main()
