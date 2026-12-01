from __future__ import annotations

import atexit
import base64
import hashlib
import hmac
import json
import os
import secrets
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .models import (
    BUFFER_SIZE,
    DEFAULT_MAX_OUTPUT_BYTES,
    HEARTBEAT_SECONDS,
    HOST_KEY_ACCEPT_NEW,
    MAX_MESSAGE_BYTES,
    ConnectionConfig,
    DaemonUncertainError,
    DaemonUnavailableError,
    RemoteChannelOpenError,
    SSHSkillError,
    atomic_write_text,
    check_private_file_security,
    daemon_state_dir,
    normalize_identity_file_path,
    script_root,
    validate_host_key_policy,
    validate_non_negative_int,
    validate_port,
    validate_positive_int,
)
from .profiles import ensure_daemon_directory
from .transport import SSHClientBundle, connect_client, exec_on_bundle


_UNIX_SOCK_MAX_BYTES = 96


def daemon_key(hostname: str, port: int, username: str) -> str:
    return f"{hostname.strip().lower()}:{validate_port(port)}:{username.strip()}"


def daemon_key_for_connection(connection: ConnectionConfig) -> str:
    if not connection.username:
        raise SSHSkillError("Daemon lookup requires a username")
    base = daemon_key(connection.hostname, connection.port, connection.username)
    if connection.jump is not None:
        return f"{base}@via={daemon_key_for_connection(connection.jump)}"
    return base


def daemon_id(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def daemon_info_path(key: str, root: Path | None = None) -> Path:
    return daemon_state_dir(root) / f"{daemon_id(key)}.json"


def daemon_socket_path(key: str, root: Path | None = None) -> Path:
    return daemon_state_dir(root) / f"{daemon_id(key)}.sock"


def is_process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _cleanup_daemon_files(key: str, root: Path | None, sock_path: str | None = None) -> None:
    daemon_info_path(key, root).unlink(missing_ok=True)
    default_sock = daemon_socket_path(key, root)
    default_sock.unlink(missing_ok=True)
    if sock_path:
        try:
            Path(sock_path).unlink(missing_ok=True)
        except OSError:
            pass


def read_daemon_info(key: str, root: Path | None = None) -> dict[str, Any] | None:
    path = daemon_info_path(key, root)
    if not path.exists() and not path.is_symlink():
        return None
    try:
        check_private_file_security(path, "daemon info file")
        info = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        _cleanup_daemon_files(key, root)
        return None
    if not isinstance(info, dict) or info.get("key") != key:
        _cleanup_daemon_files(key, root)
        return None
    pid = info.get("pid")
    if isinstance(pid, int) and is_process_alive(pid):
        return info
    _cleanup_daemon_files(key, root, info.get("socket_path"))
    return None


def write_daemon_info(key: str, info: dict[str, Any], root: Path | None = None) -> None:
    project_root = root or Path.cwd()
    ensure_daemon_directory(project_root)
    content = json.dumps(info, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(daemon_info_path(key, project_root), content, mode=0o600, label="daemon info file")


def send_message(sock: socket.socket, payload: dict[str, Any]) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(data) > MAX_MESSAGE_BYTES:
        raise ValueError(f"Outgoing message too large: {len(data)} bytes")
    sock.sendall(struct.pack("!I", len(data)) + data)


def recv_message(sock: socket.socket, timeout: float | None = None) -> dict[str, Any]:
    if timeout is not None:
        sock.settimeout(timeout)
    header = b""
    while len(header) < 4:
        chunk = sock.recv(4 - len(header))
        if not chunk:
            raise ConnectionError("Connection closed while reading message header")
        header += chunk
    length = struct.unpack("!I", header)[0]
    if length > MAX_MESSAGE_BYTES:
        raise ValueError(f"Message too large: {length} bytes")
    body = b""
    while len(body) < length:
        chunk = sock.recv(min(BUFFER_SIZE, length - len(body)))
        if not chunk:
            raise ConnectionError("Connection closed while reading message body")
        body += chunk
    return json.loads(body.decode("utf-8"))


def connection_to_payload(connection: ConnectionConfig) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "target": connection.target,
        "hostname": connection.hostname,
        "username": connection.username,
        "port": connection.port,
        "password": connection.password,
        "password_env": connection.password_env,
        "identity_file": connection.identity_file,
        "passphrase": connection.passphrase,
        "passphrase_env": connection.passphrase_env,
        "use_agent": connection.use_agent,
        "source": connection.source,
        "host_key_policy": connection.host_key_policy,
        "known_hosts_path": connection.known_hosts_path,
        "jump_target": connection.jump_target,
    }
    if connection.jump is not None:
        payload["jump"] = connection_to_payload(connection.jump)
    return payload


def connection_from_payload(payload: dict[str, Any]) -> ConnectionConfig:
    hostname = payload.get("hostname")
    username = payload.get("username")
    port = payload.get("port", 22)
    password = payload.get("password")
    password_env = payload.get("password_env")
    identity_file = payload.get("identity_file")
    passphrase = payload.get("passphrase")
    passphrase_env = payload.get("passphrase_env")
    use_agent = bool(payload.get("use_agent", False))
    target = payload.get("target") or hostname
    source = payload.get("source") or "direct"
    host_key_policy = validate_host_key_policy(str(payload.get("host_key_policy") or HOST_KEY_ACCEPT_NEW))
    known_hosts_path = payload.get("known_hosts_path")
    jump_target = payload.get("jump_target")
    raw_jump = payload.get("jump")

    if not isinstance(hostname, str) or not hostname.strip():
        raise SSHSkillError("Daemon start payload has an invalid hostname")
    if not isinstance(username, str) or not username.strip():
        raise SSHSkillError("Daemon start payload has an invalid username")
    if not isinstance(port, int) or isinstance(port, bool):
        raise SSHSkillError("Daemon start payload has an invalid port")
    if password is not None and not isinstance(password, str):
        raise SSHSkillError("Daemon start payload has an invalid password")
    if password_env is not None and not isinstance(password_env, str):
        raise SSHSkillError("Daemon start payload has an invalid password_env")
    if identity_file is not None and not isinstance(identity_file, str):
        raise SSHSkillError("Daemon start payload has an invalid identity_file")
    if passphrase is not None and not isinstance(passphrase, str):
        raise SSHSkillError("Daemon start payload has an invalid passphrase")
    if passphrase_env is not None and not isinstance(passphrase_env, str):
        raise SSHSkillError("Daemon start payload has an invalid passphrase_env")
    if known_hosts_path is not None and not isinstance(known_hosts_path, str):
        raise SSHSkillError("Daemon start payload has an invalid known_hosts_path")

    jump = None
    if raw_jump is not None:
        if not isinstance(raw_jump, dict):
            raise SSHSkillError("Daemon start payload has an invalid jump")
        jump = connection_from_payload(raw_jump)

    return ConnectionConfig(
        target=str(target),
        hostname=hostname.strip(),
        username=username.strip(),
        port=validate_port(port),
        password=password,
        password_env=password_env,
        identity_file=normalize_identity_file_path(identity_file) if identity_file else None,
        passphrase=passphrase,
        passphrase_env=passphrase_env,
        use_agent=use_agent,
        source=str(source),
        host_key_policy=host_key_policy,
        known_hosts_path=known_hosts_path,
        jump=jump,
        jump_target=str(jump_target) if jump_target is not None else None,
    )


def read_daemon_start_stdin() -> ConnectionConfig:
    raw = sys.stdin.read()
    try:
        devnull_fd = os.open(os.devnull, os.O_RDONLY)
        try:
            os.dup2(devnull_fd, 0)
        finally:
            os.close(devnull_fd)
    except OSError:
        pass
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SSHSkillError("Unable to parse daemon startup payload from stdin") from exc
    if not isinstance(payload, dict):
        raise SSHSkillError("Invalid daemon startup payload from stdin")
    return connection_from_payload(payload)


def _open_daemon_socket(info: dict[str, Any], *, connect_timeout: float = 5.0) -> socket.socket:
    transport = info.get("ipc_transport")
    if transport == "unix":
        sock_path = info.get("socket_path")
        if not isinstance(sock_path, str) or not sock_path:
            raise DaemonUnavailableError("Daemon info missing unix socket path")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(connect_timeout)
        try:
            sock.connect(sock_path)
            return sock
        except OSError as exc:
            sock.close()
            raise DaemonUnavailableError(f"Unable to connect to daemon socket: {exc}") from exc

    port = info.get("port")
    if not isinstance(port, int):
        raise DaemonUnavailableError("Daemon info missing IPC port")
    try:
        return socket.create_connection(("127.0.0.1", port), timeout=connect_timeout)
    except OSError as exc:
        raise DaemonUnavailableError(f"Unable to connect to daemon port {port}: {exc}") from exc


def request_daemon(info: dict[str, Any], payload: dict[str, Any], *, timeout: int) -> dict[str, Any]:
    token = info.get("auth_token")
    outbound = dict(payload)
    if isinstance(token, str) and token:
        outbound["auth_token"] = token

    sock = _open_daemon_socket(info, connect_timeout=5.0)
    try:
        try:
            send_message(sock, outbound)
        except OSError as exc:
            raise DaemonUnavailableError(f"Failed to deliver request to daemon: {exc}") from exc
        try:
            return recv_message(sock, timeout=timeout)
        except Exception as exc:
            raise DaemonUncertainError(
                f"Daemon connection interrupted after request was sent ({type(exc).__name__}: {exc}); "
                "inspect remote state before retrying"
            ) from exc
    finally:
        try:
            sock.close()
        except Exception:
            pass


def live_daemon_info(key: str, root: Path) -> dict[str, Any] | None:
    info = read_daemon_info(key, root)
    if not info:
        return None
    try:
        payload = request_daemon(info, {"action": "ping"}, timeout=5)
        if payload.get("key") != key:
            _cleanup_daemon_files(key, root, info.get("socket_path"))
            return None
        return info
    except DaemonUnavailableError:
        _cleanup_daemon_files(key, root, info.get("socket_path"))
        return None
    except DaemonUncertainError:
        # Process is alive but response timed out; do NOT delete active daemon info.
        if isinstance(info.get("pid"), int) and is_process_alive(info["pid"]):
            return info
        _cleanup_daemon_files(key, root, info.get("socket_path"))
        return None


def try_daemon_execute(
    connection: ConnectionConfig,
    command: str,
    *,
    root: Path,
    timeout: int,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    stdin_data: bytes | None = None,
) -> dict[str, Any] | None:
    key = daemon_key_for_connection(connection)
    info = read_daemon_info(key, root)
    if not info:
        return None
    request_payload: dict[str, Any] = {
        "action": "execute",
        "command": command,
        "timeout": timeout,
        "max_output_bytes": max_output_bytes,
    }
    if stdin_data is not None:
        request_payload["stdin_b64"] = base64.b64encode(stdin_data).decode("ascii")
    try:
        result = request_daemon(info, request_payload, timeout=timeout + 10)
    except DaemonUnavailableError:
        _cleanup_daemon_files(key, root, info.get("socket_path"))
        return None
    # Note: DaemonUncertainError intentionally propagates so non-idempotent commands are NOT re-run.
    result["method"] = "daemon"
    return result


def start_daemon_background(
    connection: ConnectionConfig,
    *,
    root: Path,
    idle_timeout: int,
    entry_script: Path | None = None,
) -> bool:
    key = daemon_key_for_connection(connection)
    if live_daemon_info(key, root):
        return True
    ensure_daemon_directory(root)
    script = entry_script or (script_root() / "scripts" / "ssh_skill.py")
    cmd = [
        sys.executable,
        str(script),
        "--root",
        str(root),
        "daemon",
        "start",
        "--stdin",
        "--idle-timeout",
        str(idle_timeout),
    ]
    payload_bytes = (json.dumps(connection_to_payload(connection), ensure_ascii=False) + "\n").encode("utf-8")
    with open(os.devnull, "wb") as devnull:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=devnull,
            stderr=devnull,
            start_new_session=(os.name != "nt"),
        )
    assert proc.stdin is not None
    try:
        proc.stdin.write(payload_bytes)
        proc.stdin.flush()
    except OSError:
        pass
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass

    for _ in range(40):
        time.sleep(0.15)
        if live_daemon_info(key, root):
            return True
        if proc.poll() is not None:
            return False
    return False


class SSHDaemon:
    def __init__(self, connection: ConnectionConfig, *, root: Path, idle_timeout: int):
        self.connection = connection
        self.key = daemon_key_for_connection(connection)
        self.root = root
        self.idle_timeout = idle_timeout
        self.auth_token = secrets.token_hex(32)
        self.last_activity = time.time()
        self.started_at = time.time()
        self.running = False
        self.ipc_transport = "tcp"
        self.socket_path: Path | None = None
        self.listen_port: int | None = None
        self.server_socket: socket.socket | None = None
        self.bundle: SSHClientBundle | None = None
        self.conn_lock = threading.Lock()
        self.stop_event = threading.Event()
        self._threads_lock = threading.Lock()
        self._active_threads: set[threading.Thread] = set()
        self.client_sockets: set[socket.socket] = set()
        self.client_sockets_lock = threading.Lock()
        self._shutdown_lock = threading.Lock()
        self._shutdown_done = False

    def _bind_ipc_socket(self) -> None:
        ensure_daemon_directory(self.root)
        sock_path = daemon_socket_path(self.key, self.root)
        use_unix = (
            os.name != "nt"
            and hasattr(socket, "AF_UNIX")
            and len(str(sock_path).encode("utf-8")) <= _UNIX_SOCK_MAX_BYTES
        )
        if use_unix:
            sock_path.unlink(missing_ok=True)
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                old_umask = os.umask(0o177)
                try:
                    srv.bind(str(sock_path))
                finally:
                    os.umask(old_umask)
                os.chmod(sock_path, 0o600)
                srv.listen(16)
                srv.settimeout(5.0)
                self.server_socket = srv
                self.ipc_transport = "unix"
                self.socket_path = sock_path
                self.listen_port = None
                return
            except OSError:
                try:
                    srv.close()
                except OSError:
                    pass
                sock_path.unlink(missing_ok=True)

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(16)
        srv.settimeout(5.0)
        self.server_socket = srv
        self.ipc_transport = "tcp"
        self.socket_path = None
        self.listen_port = srv.getsockname()[1]

    def start(self) -> None:
        if live_daemon_info(self.key, self.root):
            return
        atexit.register(self.shutdown)
        self._install_signal_handlers()
        self.bundle = connect_client(self.connection, timeout=30, root=self.root)
        self._bind_ipc_socket()
        self.running = True
        info_payload: dict[str, Any] = {
            "key": self.key,
            "pid": os.getpid(),
            "ipc_transport": self.ipc_transport,
            "auth_token": self.auth_token,
            "hostname": self.connection.hostname,
            "ssh_port": self.connection.port,
            "username": self.connection.username,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "idle_timeout": self.idle_timeout,
        }
        if self.ipc_transport == "unix" and self.socket_path is not None:
            info_payload["socket_path"] = str(self.socket_path)
        if self.listen_port is not None:
            info_payload["port"] = self.listen_port
        if self.connection.jump is not None:
            info_payload["jump"] = daemon_key_for_connection(self.connection.jump)
        write_daemon_info(self.key, info_payload, self.root)

        self._start_thread(self._heartbeat_loop, "ssh-skill-heartbeat")
        self._start_thread(self._idle_loop, "ssh-skill-idle")
        try:
            while self.running and self.server_socket is not None:
                try:
                    client_sock, _addr = self.server_socket.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                self._start_thread(self._handle_client, "ssh-skill-client", client_sock)
        finally:
            self.shutdown()

    def _install_signal_handlers(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return

        def _handle_signal(_signum: int, _frame: Any) -> None:
            self.request_stop()

        for sig_name in ("SIGTERM", "SIGINT"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, _handle_signal)
                except (ValueError, OSError):
                    pass

    def _start_thread(self, target: Any, name: str, *args: Any) -> None:
        def _runner() -> None:
            try:
                target(*args)
            finally:
                with self._threads_lock:
                    self._active_threads.discard(threading.current_thread())

        thread = threading.Thread(target=_runner, name=name, daemon=True)
        with self._threads_lock:
            self._active_threads.add(thread)
        thread.start()

    def _verify_token(self, request: dict[str, Any]) -> bool:
        token = request.get("auth_token")
        return isinstance(token, str) and hmac.compare_digest(token, self.auth_token)

    def _handle_client(self, client_sock: socket.socket) -> None:
        with self.client_sockets_lock:
            self.client_sockets.add(client_sock)
        try:
            request = recv_message(client_sock, timeout=300)
            if not self._verify_token(request):
                send_message(
                    client_sock,
                    {
                        "success": False,
                        "exit_code": -1,
                        "stdout": "",
                        "stderr": "Unauthorized daemon IPC request",
                    },
                )
                return
            action = request.get("action")
            if action == "ping":
                send_message(client_sock, self.status_payload())
                return
            if action == "shutdown":
                send_message(client_sock, {"status": "shutting_down"})
                self.request_stop()
                return
            if action == "execute":
                self.last_activity = time.time()
                command = str(request.get("command", ""))
                timeout = int(
                    validate_positive_int(int(request.get("timeout", 30)), "timeout") or 30
                )
                raw_max = request.get("max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES)
                max_output_bytes = int(
                    validate_non_negative_int(int(raw_max), "max_output_bytes") or 0
                )
                stdin_data: bytes | None = None
                if request.get("stdin_b64") is not None:
                    stdin_data = base64.b64decode(str(request["stdin_b64"]))
                send_message(
                    client_sock,
                    self.execute(
                        command,
                        timeout,
                        max_output_bytes=max_output_bytes,
                        stdin_data=stdin_data,
                    ),
                )
                return
            send_message(
                client_sock,
                {
                    "success": False,
                    "exit_code": -1,
                    "stdout": "",
                    "stderr": f"Unknown action: {action}",
                },
            )
        except Exception as exc:
            try:
                send_message(
                    client_sock,
                    {"success": False, "exit_code": -1, "stdout": "", "stderr": str(exc)},
                )
            except Exception:
                pass
        finally:
            with self.client_sockets_lock:
                self.client_sockets.discard(client_sock)
            try:
                client_sock.close()
            except Exception:
                pass

    def status_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": "running",
            "pid": os.getpid(),
            "key": self.key,
            "hostname": self.connection.hostname,
            "port": self.connection.port,
            "username": self.connection.username,
            "ipc_transport": self.ipc_transport,
            "ssh_alive": self.is_ssh_alive(),
            "uptime_seconds": int(time.time() - self.started_at),
            "idle_seconds": int(time.time() - self.last_activity),
        }
        if self.connection.jump is not None:
            payload["jump"] = daemon_key_for_connection(self.connection.jump)
        return payload

    def _get_or_reconnect_bundle(
        self,
        *,
        timeout: int,
        force_reconnect: bool = False,
        failed_bundle: SSHClientBundle | None = None,
    ) -> SSHClientBundle:
        with self.conn_lock:
            if force_reconnect:
                if self.bundle is not None and (failed_bundle is None or self.bundle is failed_bundle):
                    self.bundle.close()
                    self.bundle = None
            if self.bundle is None or not self.bundle.is_alive(send_probe=False):
                if self.bundle is not None:
                    self.bundle.close()
                    self.bundle = None
                self.bundle = connect_client(self.connection, timeout=timeout, root=self.root)
            return self.bundle

    def _invalidate_bundle_if_current(self, bundle: SSHClientBundle) -> None:
        with self.conn_lock:
            if self.bundle is bundle and not bundle.is_alive(send_probe=False):
                self.bundle.close()
                self.bundle = None

    def execute(
        self,
        command: str,
        timeout: int,
        *,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        stdin_data: bytes | None = None,
    ) -> dict[str, Any]:
        try:
            bundle = self._get_or_reconnect_bundle(timeout=timeout)
        except Exception as exc:
            return {"success": False, "exit_code": -1, "stdout": "", "stderr": f"Reconnect failed: {exc}"}

        for attempt in range(2):
            try:
                return exec_on_bundle(
                    bundle,
                    command,
                    timeout=timeout,
                    root=self.root,
                    max_output_bytes=max_output_bytes,
                    stdin_data=stdin_data,
                )
            except RemoteChannelOpenError as exc:
                # Transport dropped before the command was sent; safe to reconnect once and retry.
                if attempt == 0:
                    try:
                        bundle = self._get_or_reconnect_bundle(
                            timeout=timeout,
                            force_reconnect=True,
                            failed_bundle=bundle,
                        )
                        continue
                    except Exception as reconn_exc:
                        return {
                            "success": False,
                            "exit_code": -1,
                            "stdout": "",
                            "stderr": f"Reconnect failed: {reconn_exc}",
                        }
                return {"success": False, "exit_code": -1, "stdout": "", "stderr": f"Execution failed: {exc}"}
            except Exception as exc:
                # Command was already sent; never retry automatically, but clean up dead transport.
                self._invalidate_bundle_if_current(bundle)
                return {"success": False, "exit_code": -1, "stdout": "", "stderr": f"Execution failed: {exc}"}

        return {"success": False, "exit_code": -1, "stdout": "", "stderr": "Execution failed"}

    def is_ssh_alive(self) -> bool:
        with self.conn_lock:
            return self.bundle is not None and self.bundle.is_alive(send_probe=True)

    def _heartbeat_loop(self) -> None:
        while not self.stop_event.wait(HEARTBEAT_SECONDS):
            if not self.running:
                break
            with self.conn_lock:
                if self.bundle is not None and self.bundle.is_alive(send_probe=True):
                    continue
                try:
                    if self.bundle is not None:
                        self.bundle.close()
                        self.bundle = None
                    self.bundle = connect_client(self.connection, timeout=30, root=self.root)
                except Exception:
                    pass

    def _idle_loop(self) -> None:
        while not self.stop_event.wait(10):
            if time.time() - self.last_activity >= self.idle_timeout:
                self.request_stop()
                return

    def request_stop(self) -> None:
        self.running = False
        self.stop_event.set()
        self._wake_accept()

    def _wake_accept(self) -> None:
        if not self.server_socket:
            return
        try:
            if self.ipc_transport == "unix" and self.socket_path is not None:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as wake_sock:
                    wake_sock.settimeout(1)
                    wake_sock.connect(str(self.socket_path))
            elif self.listen_port is not None:
                with socket.create_connection(("127.0.0.1", self.listen_port), timeout=1):
                    pass
        except Exception:
            pass

    def shutdown(self) -> None:
        with self._shutdown_lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
        self.running = False
        self.stop_event.set()
        if self.server_socket:
            try:
                self.server_socket.close()
            except Exception:
                pass
        with self.client_sockets_lock:
            client_sockets = list(self.client_sockets)
        for client_sock in client_sockets:
            try:
                client_sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                client_sock.close()
            except Exception:
                pass
        with self.conn_lock:
            if self.bundle is not None:
                self.bundle.close()
                self.bundle = None
        current = threading.current_thread()
        with self._threads_lock:
            threads = list(self._active_threads)
        for thread in threads:
            if thread is current:
                continue
            thread.join(timeout=2)
        _cleanup_daemon_files(self.key, self.root, str(self.socket_path) if self.socket_path else None)


def daemon_status(connection: ConnectionConfig, *, root: Path) -> dict[str, Any]:
    key = daemon_key_for_connection(connection)
    info = read_daemon_info(key, root)
    if not info:
        return {
            "status": "not_running",
            "key": key,
            "hostname": connection.hostname,
            "port": connection.port,
            "username": connection.username,
        }
    try:
        payload = request_daemon(info, {"action": "ping"}, timeout=5)
        payload["key"] = key
        return payload
    except DaemonUnavailableError as exc:
        _cleanup_daemon_files(key, root, info.get("socket_path"))
        return {
            "status": "unreachable",
            "key": key,
            "hostname": connection.hostname,
            "port": connection.port,
            "username": connection.username,
            "error": str(exc),
        }
    except DaemonUncertainError as exc:
        return {
            "status": "unreachable",
            "key": key,
            "pid": info.get("pid"),
            "hostname": connection.hostname,
            "port": connection.port,
            "username": connection.username,
            "error": str(exc),
        }


def _stop_daemon_by_info(info: dict[str, Any], *, root: Path) -> dict[str, Any]:
    key = str(info["key"])
    pid = info.get("pid")
    sock_path = info.get("socket_path")
    base = {
        "key": key,
        "hostname": info.get("hostname"),
        "port": info.get("ssh_port", 22),
        "username": info.get("username"),
    }
    try:
        payload = request_daemon(info, {"action": "shutdown"}, timeout=5)
        for _ in range(40):
            if not (isinstance(pid, int) and is_process_alive(pid)):
                break
            time.sleep(0.05)
        if isinstance(pid, int) and is_process_alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
                for _ in range(20):
                    if not is_process_alive(pid):
                        break
                    time.sleep(0.05)
            except OSError:
                pass
        _cleanup_daemon_files(key, root, sock_path)
        return {**payload, **base, "status": "stopped"}
    except Exception as exc:
        if isinstance(pid, int) and is_process_alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
                for _ in range(20):
                    if not is_process_alive(pid):
                        break
                    time.sleep(0.05)
            except OSError:
                pass
        _cleanup_daemon_files(key, root, sock_path)
        return {**base, "status": "force_cleaned", "error": str(exc)}


def daemon_stop(connection: ConnectionConfig, *, root: Path) -> dict[str, Any]:
    key = daemon_key_for_connection(connection)
    info = read_daemon_info(key, root)
    if not info:
        return {
            "status": "not_running",
            "key": key,
            "hostname": connection.hostname,
            "port": connection.port,
            "username": connection.username,
        }
    return _stop_daemon_by_info(info, root=root)


def _iter_daemon_infos(root: Path) -> list[dict[str, Any]]:
    directory = daemon_state_dir(root)
    if not directory.exists() or directory.is_symlink():
        return []
    infos: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        if path.is_symlink():
            continue
        try:
            check_private_file_security(path, "daemon info file")
            info = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            path.unlink(missing_ok=True)
            continue
        if not isinstance(info, dict) or not isinstance(info.get("key"), str):
            path.unlink(missing_ok=True)
            continue
        pid = info.get("pid")
        if not isinstance(pid, int) or not is_process_alive(pid):
            _cleanup_daemon_files(info["key"], root, info.get("socket_path"))
            continue
        infos.append(info)
    return infos


def daemon_list(*, root: Path) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for info in _iter_daemon_infos(root):
        key = info["key"]
        try:
            payload = request_daemon(info, {"action": "ping"}, timeout=5)
            payload["key"] = key
            results.append(payload)
        except DaemonUnavailableError:
            _cleanup_daemon_files(key, root, info.get("socket_path"))
        except DaemonUncertainError as exc:
            results.append(
                {
                    "status": "unreachable",
                    "key": key,
                    "pid": info.get("pid"),
                    "hostname": info.get("hostname"),
                    "port": info.get("ssh_port", 22),
                    "username": info.get("username"),
                    "error": str(exc),
                }
            )
    return results


def daemon_stop_all(*, root: Path) -> dict[str, Any]:
    stopped: list[dict[str, Any]] = []
    for info in _iter_daemon_infos(root):
        stopped.append(_stop_daemon_by_info(info, root=root))
    return {"stopped": stopped, "count": len(stopped)}
