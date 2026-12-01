from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ssh_skill  # noqa: E402
from ssh_skill_lib import daemon as daemon_mod  # noqa: E402
from ssh_skill_lib import models as models_mod  # noqa: E402
from ssh_skill_lib import profiles as profiles_mod  # noqa: E402
from ssh_skill_lib import sftp as sftp_mod  # noqa: E402
from ssh_skill_lib import transport as transport_mod  # noqa: E402


class FakeChannel:
    def __init__(
        self,
        *,
        stdout_chunks: list[bytes] | None = None,
        stderr_chunks: list[bytes] | None = None,
        exit_code: int | None = 0,
        close_without_status: bool = False,
        delay: float = 0.0,
    ):
        self._stdout = list(stdout_chunks or [])
        self._stderr = list(stderr_chunks or [])
        self._exit_code = exit_code
        self._close_without_status = close_without_status
        self._delay = delay
        self.closed = False
        self.eof_received = False
        self.sent_stdin = bytearray()
        self.shutdown_write_called = False
        self.command_executed: str | None = None
        self._started_at: float | None = None

    def settimeout(self, _timeout: float) -> None:
        pass

    def exec_command(self, command: str) -> None:
        self.command_executed = command
        self._started_at = time.monotonic()

    def _ready_now(self) -> bool:
        if self._started_at is None:
            return True
        return (time.monotonic() - self._started_at) >= self._delay

    def recv_ready(self) -> bool:
        return self._ready_now() and bool(self._stdout)

    def recv(self, _size: int) -> bytes:
        return self._stdout.pop(0) if self._stdout else b""

    def recv_stderr_ready(self) -> bool:
        return self._ready_now() and bool(self._stderr)

    def recv_stderr(self, _size: int) -> bytes:
        return self._stderr.pop(0) if self._stderr else b""

    def exit_status_ready(self) -> bool:
        if not self._ready_now():
            return False
        if self._close_without_status:
            self.closed = True
            return False
        if not self._stdout and not self._stderr:
            self.eof_received = True
            return self._exit_code is not None
        return False

    def recv_exit_status(self) -> int:
        assert self._exit_code is not None
        return self._exit_code

    def sendall(self, data: bytes) -> None:
        self.sent_stdin.extend(data)

    def shutdown_write(self) -> None:
        self.shutdown_write_called = True

    def close(self) -> None:
        self.closed = True


class FakeTransport:
    def __init__(self, channel_factory, *, active: bool = True):
        self._channel_factory = channel_factory
        self._active = active
        self.ignore_count = 0

    def is_active(self) -> bool:
        return self._active

    def send_ignore(self) -> None:
        if not self._active:
            raise OSError("transport closed")
        self.ignore_count += 1

    def open_session(self, timeout: int = 30) -> FakeChannel:
        return self._channel_factory(timeout)

    def join(self, timeout: float = 2.0) -> None:
        pass


class FakeSSHClient:
    def __init__(self, fake_transport: FakeTransport):
        self._transport = fake_transport
        self.closed = False

    def get_transport(self) -> FakeTransport:
        return self._transport

    def close(self) -> None:
        self.closed = True
        self._transport._active = False


class TestArgumentParsing(unittest.TestCase):
    def test_split_cli_and_remote_argv_with_interactive_in_root_path(self) -> None:
        raw = [
            "--root",
            "/tmp/interactive/project",
            "interactive",
            "prod",
            "--rows",
            "40",
            "--",
            "sudo",
            "ls",
            "-la",
        ]
        cli, remote, sep = ssh_skill.split_cli_and_remote_argv(raw)
        self.assertTrue(sep)
        self.assertEqual(remote, ["sudo", "ls", "-la"])
        args = ssh_skill.build_parser().parse_args(cli)
        self.assertEqual(args.command, "interactive")
        self.assertEqual(args.target, "prod")
        self.assertEqual(args.rows, 40)
        self.assertEqual(str(args.root), "/tmp/interactive/project")

    def test_exec_options_after_target_before_separator(self) -> None:
        raw = [
            "exec",
            "prod",
            "--timeout",
            "15",
            "--max-output-bytes",
            "4096",
            "--jump",
            "bastion",
            "--",
            "echo",
            "--timeout",
            "999",
        ]
        cli, remote, sep = ssh_skill.split_cli_and_remote_argv(raw)
        self.assertTrue(sep)
        self.assertEqual(remote, ["echo", "--timeout", "999"])
        args = ssh_skill.build_parser().parse_args(cli)
        self.assertEqual(args.timeout, 15)
        self.assertEqual(args.max_output_bytes, 4096)
        self.assertEqual(args.jump, "bastion")

    def test_parse_host_spec(self) -> None:
        self.assertEqual(models_mod.parse_host_spec("192.168.1.10"), (None, "192.168.1.10", None))
        self.assertEqual(models_mod.parse_host_spec("root@192.168.1.10"), ("root", "192.168.1.10", None))
        self.assertEqual(models_mod.parse_host_spec("root@192.168.1.10:2222"), ("root", "192.168.1.10", 2222))
        self.assertEqual(models_mod.parse_host_spec("ops@[::1]:2200"), ("ops", "::1", 2200))


class TestProfilesAndSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_password_env_profile_does_not_store_plaintext(self) -> None:
        with mock.patch.dict(os.environ, {"TEST_SSH_PW": "super-secret-value"}):
            opts = profiles_mod.prepare_connection_options(
                models_mod.ConnectionOptions(
                    username="root",
                    password_env="TEST_SSH_PW",
                    save=True,
                    save_as="prod",
                )
            )
            conn = profiles_mod.resolve_connection("10.0.0.5", root=self.root, options=opts, require_auth=True)
            self.assertEqual(conn.password, "super-secret-value")
            profiles_mod.save_project_profile("prod", conn, root=self.root, stop_daemons=False)

        profiles_file = models_mod.profiles_path(self.root)
        raw_text = profiles_file.read_text(encoding="utf-8")
        self.assertNotIn("super-secret-value", raw_text)
        self.assertIn('"auth": "password-env"', raw_text)
        self.assertIn('"password_env": "TEST_SSH_PW"', raw_text)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(profiles_file.stat().st_mode), 0o600)

        gitignore_text = (models_mod.ssh_skill_state_dir(self.root) / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("/profiles.json", gitignore_text)
        self.assertIn("/daemon/", gitignore_text)
        self.assertIn("/known_hosts", gitignore_text)
        self.assertIn("/outputs/", gitignore_text)

    def test_jump_profile_resolution_and_cycle_detection(self) -> None:
        with mock.patch.dict(os.environ, {"BASTION_PW": "b1", "TARGET_PW": "t1"}):
            b_opts = profiles_mod.prepare_connection_options(
                models_mod.ConnectionOptions(username="jump", password_env="BASTION_PW", port=2222, save=True, save_as="bastion")
            )
            b_conn = profiles_mod.resolve_connection("10.0.0.1", root=self.root, options=b_opts, require_auth=True)
            profiles_mod.save_project_profile("bastion", b_conn, root=self.root, stop_daemons=False)

            t_opts = profiles_mod.prepare_connection_options(
                models_mod.ConnectionOptions(username="root", password_env="TARGET_PW", jump="bastion", save=True, save_as="internal")
            )
            t_conn = profiles_mod.resolve_connection("192.168.1.20", root=self.root, options=t_opts, require_auth=True)
            profiles_mod.save_project_profile("internal", t_conn, root=self.root, stop_daemons=False)

            resolved = profiles_mod.resolve_connection("internal", root=self.root, require_auth=True)
            self.assertIsNotNone(resolved.jump)
            assert resolved.jump is not None
            self.assertEqual(resolved.jump.hostname, "10.0.0.1")
            self.assertEqual(resolved.jump.port, 2222)
            self.assertEqual(
                daemon_mod.daemon_key_for_connection(resolved),
                "192.168.1.20:22:root@via=10.0.0.1:2222:jump",
            )

        # Introduce cycle directly and verify detection
        loaded = profiles_mod.load_project_profiles(self.root)
        loaded["bastion"].jump = "internal"
        profiles_mod.write_project_profiles(loaded, self.root)
        with self.assertRaisesRegex(models_mod.SSHSkillError, "Circular SSH jump profile"):
            profiles_mod.resolve_connection("internal", root=self.root, require_auth=False)

    def test_known_hosts_accept_new_and_mismatch(self) -> None:
        import paramiko

        key1 = paramiko.RSAKey.generate(1024)
        key2 = paramiko.RSAKey.generate(1024)
        kh_path = models_mod.known_hosts_default_path(self.root)

        profiles_mod._persist_known_host_entry(kh_path, "192.168.1.10", key1, paramiko, root=self.root)
        self.assertTrue(kh_path.exists())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(kh_path.stat().st_mode), 0o600)

        # Same key succeeds idempotently
        profiles_mod._persist_known_host_entry(kh_path, "192.168.1.10", key1, paramiko, root=self.root)

        # Different key raises mismatch
        with self.assertRaisesRegex(models_mod.SSHSkillError, "Host key verification failed"):
            profiles_mod._persist_known_host_entry(kh_path, "192.168.1.10", key2, paramiko, root=self.root)


class TestTransportAndExecution(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_read_exec_result_fails_fast_on_closed_channel_without_exit_status(self) -> None:
        channel = FakeChannel(stdout_chunks=[b"partial"], close_without_status=True)
        started = time.monotonic()
        with self.assertRaisesRegex(models_mod.SSHSkillError, "closed before returning an exit status"):
            transport_mod.read_exec_result(channel, timeout=10, root=self.root)
        self.assertLess(time.monotonic() - started, 2.0)

    def test_read_exec_result_truncates_and_spills_overflow(self) -> None:
        payload = b"A" * 1024 + b"B" * 1024 + b"C" * 1024
        channel = FakeChannel(stdout_chunks=[payload[:1024], payload[1024:2048], payload[2048:]], exit_code=0)
        res = transport_mod.read_exec_result(channel, timeout=5, root=self.root, max_output_bytes=1500)
        self.assertTrue(res["success"])
        self.assertTrue(res["stdout_truncated"])
        self.assertEqual(res["stdout_bytes"], 3072)
        self.assertEqual(len(res["stdout"]), 1500)
        overflow_file = Path(res["stdout_file"])
        self.assertTrue(overflow_file.exists())
        self.assertEqual(overflow_file.read_bytes(), payload)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(overflow_file.stat().st_mode), 0o600)

    def test_read_exec_result_sends_stdin_script(self) -> None:
        channel = FakeChannel(stdout_chunks=[b"ok\n"], exit_code=0)
        res = transport_mod.read_exec_result(
            channel,
            timeout=5,
            root=self.root,
            stdin_data=b"echo hello\n",
        )
        self.assertTrue(res["success"])
        self.assertEqual(bytes(channel.sent_stdin), b"echo hello\n")
        self.assertTrue(channel.shutdown_write_called)


class TestDaemonSecurityConcurrencyAndReconnect(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_daemon_token_auth_concurrent_ping_and_reconnect_semantics(self) -> None:
        connect_calls = 0

        def fake_connect(_conn, *, timeout: int, root: Path):
            nonlocal connect_calls
            connect_calls += 1
            call_num = connect_calls

            def channel_factory(_t: int) -> FakeChannel:
                if call_num == 1:
                    # First session handles slow command and fast command concurrently
                    return FakeChannel(stdout_chunks=[b"ok\n"], exit_code=0, delay=0.0)
                return FakeChannel(stdout_chunks=[b"reconnected\n"], exit_code=0)

            ft = FakeTransport(channel_factory)
            return transport_mod.SSHClientBundle(FakeSSHClient(ft))

        conn = models_mod.ConnectionConfig(
            target="10.0.0.9",
            hostname="10.0.0.9",
            username="root",
            password="pw",
        )
        d = daemon_mod.SSHDaemon(conn, root=self.root, idle_timeout=60)

        with mock.patch.object(daemon_mod, "connect_client", side_effect=fake_connect):
            t = threading.Thread(target=d.start, daemon=True)
            t.start()
            key = d.key
            info = None
            for _ in range(40):
                info = daemon_mod.read_daemon_info(key, self.root)
                if info:
                    break
                time.sleep(0.05)
            self.assertIsNotNone(info)
            assert info is not None

            try:
                # 1. Unauthorized request (wrong token) must be rejected
                bad_info = dict(info)
                bad_info["auth_token"] = "wrong-token"
                unauth = daemon_mod.request_daemon(bad_info, {"action": "execute", "command": "id"}, timeout=5)
                self.assertFalse(unauth["success"])
                self.assertIn("Unauthorized", unauth["stderr"])

                # 2. Authorized ping works and does NOT leak auth_token
                pong = daemon_mod.request_daemon(info, {"action": "ping"}, timeout=5)
                self.assertEqual(pong["status"], "running")
                self.assertNotIn("auth_token", pong)

                # 3. Silent drop before open_session triggers automatic reconnect and succeeds
                assert d.bundle is not None
                orig_transport = d.bundle.get_transport()

                def fail_open(_t: int):
                    raise OSError("broken pipe before channel open")

                orig_transport._channel_factory = fail_open
                res = daemon_mod.try_daemon_execute(conn, "hostname", root=self.root, timeout=5)
                self.assertIsNotNone(res)
                assert res is not None
                self.assertTrue(res["success"])
                self.assertEqual(res["stdout"], "reconnected\n")
                self.assertEqual(connect_calls, 2)

                # 4. Concurrent slow command does NOT block ping
                slow_started = threading.Event()
                release_slow = threading.Event()

                def slow_channel_factory(_t: int):
                    class BlockingChannel(FakeChannel):
                        def exec_command(self, command: str) -> None:
                            super().exec_command(command)
                            slow_started.set()

                        def _ready_now(self) -> bool:
                            return release_slow.is_set()

                    return BlockingChannel(stdout_chunks=[b"slow-done\n"], exit_code=0)

                assert d.bundle is not None
                d.bundle.get_transport()._channel_factory = slow_channel_factory
                slow_result: list[dict] = []

                def run_slow() -> None:
                    r = daemon_mod.try_daemon_execute(conn, "sleep 5", root=self.root, timeout=10)
                    assert r is not None
                    slow_result.append(r)

                slow_thread = threading.Thread(target=run_slow)
                slow_thread.start()
                self.assertTrue(slow_started.wait(timeout=2.0))

                ping_start = time.monotonic()
                pong_during_slow = daemon_mod.request_daemon(info, {"action": "ping"}, timeout=2)
                self.assertEqual(pong_during_slow["status"], "running")
                self.assertLess(time.monotonic() - ping_start, 1.0)

                release_slow.set()
                slow_thread.join(timeout=3.0)
                self.assertEqual(slow_result[0]["stdout"], "slow-done\n")
            finally:
                d.request_stop()
                t.join(timeout=3.0)

    def test_daemon_uncertain_error_is_not_swallowed_for_retry(self) -> None:
        conn = models_mod.ConnectionConfig(target="10.0.0.9", hostname="10.0.0.9", username="root", password="pw")
        key = daemon_mod.daemon_key_for_connection(conn)
        daemon_mod.write_daemon_info(
            key,
            {"key": key, "pid": os.getpid(), "ipc_transport": "tcp", "port": 1, "auth_token": "tok"},
            self.root,
        )
        with mock.patch.object(
            daemon_mod,
            "request_daemon",
            side_effect=models_mod.DaemonUncertainError("timeout after send"),
        ):
            with self.assertRaises(models_mod.DaemonUncertainError):
                daemon_mod.try_daemon_execute(conn, "rm -rf /tmp/x", root=self.root, timeout=5)


class TestSFTPSafety(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_validate_safe_remote_entry_name_blocks_traversal(self) -> None:
        base = self.root / "dl"
        base.mkdir()
        for bad in ("..", "../evil", "a/b", "a\\b", "/etc/passwd", "", "."):
            with self.assertRaises(models_mod.SSHSkillError):
                sftp_mod.validate_safe_remote_entry_name(bad, base_dir=base, current_local_dir=base)
        ok = sftp_mod.validate_safe_remote_entry_name("normal.txt", base_dir=base, current_local_dir=base)
        self.assertEqual(ok, base / "normal.txt")

    def test_progress_printer_throttles_output(self) -> None:
        buf = io.StringIO()
        cb = sftp_mod.progress_printer("big.bin", 1000, no_progress=False, min_interval_seconds=60.0, min_percent_step=25.0)
        with mock.patch.object(sys, "stderr", buf):
            for i in range(1, 1001):
                cb(i, 1000)
        lines = [line for line in buf.getvalue().splitlines() if line.strip()]
        # Expect only ~5 updates (0%, 25%, 50%, 75%, 100%) instead of 1000 lines
        self.assertLessEqual(len(lines), 6)
        self.assertGreaterEqual(len(lines), 4)
        self.assertEqual(json.loads(lines[-1])["percent"], 100.0)


if __name__ == "__main__":
    unittest.main()
