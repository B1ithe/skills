from __future__ import annotations

import os
import secrets
import select
import shlex
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .models import (
    BUFFER_SIZE,
    DEFAULT_MAX_OUTPUT_BYTES,
    ConnectionConfig,
    RemoteChannelOpenError,
    SSHSkillError,
    ensure_paramiko,
    validate_identity_file,
)
from .profiles import (
    configure_client_host_keys,
    ensure_outputs_directory,
    key_sha256_fingerprint,
    save_project_profile,
)


def close_raw_ssh_client(client: Any) -> None:
    transport = None
    try:
        transport = client.get_transport()
    except Exception:
        transport = None
    try:
        client.close()
    except Exception:
        pass
    finally:
        if transport and hasattr(transport, "join") and transport is not threading.current_thread():
            try:
                transport.join(timeout=2)
            except Exception:
                pass


class SSHClientBundle:
    """Holds a target SSHClient along with any underlying jump host clients."""

    def __init__(self, client: Any, jump_clients: list[Any] | None = None):
        self.client = client
        self.jump_clients: list[Any] = list(jump_clients or [])

    def get_transport(self) -> Any:
        return self.client.get_transport()

    def open_sftp(self) -> Any:
        return self.client.open_sftp()

    def invoke_shell(self, **kwargs: Any) -> Any:
        return self.client.invoke_shell(**kwargs)

    def is_alive(self, *, send_probe: bool = False) -> bool:
        try:
            for item in (*self.jump_clients, self.client):
                transport = item.get_transport()
                if not transport or not transport.is_active():
                    return False
                if send_probe:
                    transport.send_ignore()
            return True
        except Exception:
            return False

    def close(self) -> None:
        close_raw_ssh_client(self.client)
        for jump_client in reversed(self.jump_clients):
            close_raw_ssh_client(jump_client)


def _connect_single_client(
    connection: ConnectionConfig,
    *,
    timeout: int,
    root: Path,
    sock: Any | None = None,
) -> Any:
    if not connection.has_auth():
        if connection.password_env:
            raise SSHSkillError(
                f"Environment variable {connection.password_env} for SSH password is not set or empty"
            )
        raise SSHSkillError(
            "Connection requires --password, --password-env, --identity-file, --use-agent, or a saved profile"
        )
    paramiko = ensure_paramiko()
    client = paramiko.SSHClient()
    kh_path = configure_client_host_keys(client, connection, root=root, paramiko=paramiko)

    connect_kwargs: dict[str, Any] = {
        "hostname": connection.hostname,
        "port": connection.port,
        "username": connection.username,
        "timeout": timeout,
        "banner_timeout": timeout,
        "auth_timeout": timeout,
        "allow_agent": bool(connection.use_agent),
        "look_for_keys": False,
    }
    if sock is not None:
        connect_kwargs["sock"] = sock
    if connection.identity_file is not None:
        connect_kwargs["key_filename"] = validate_identity_file(connection.identity_file)
        if connection.passphrase is not None:
            connect_kwargs["passphrase"] = connection.passphrase
    if connection.password is not None:
        connect_kwargs["password"] = connection.password

    try:
        client.connect(**connect_kwargs)
    except paramiko.BadHostKeyException as exc:
        close_raw_ssh_client(client)
        expected_fp = key_sha256_fingerprint(exc.expected_key)
        got_fp = key_sha256_fingerprint(exc.key)
        raise SSHSkillError(
            f"Host key mismatch for {exc.hostname}: expected {expected_fp}, got {got_fp} "
            f"(known_hosts: {kh_path}). Verify the host key before updating {kh_path} or passing "
            "--host-key-policy auto."
        ) from exc
    except Exception:
        close_raw_ssh_client(client)
        raise
    return client


def connect_client(
    connection: ConnectionConfig,
    *,
    timeout: int,
    root: Path,
) -> SSHClientBundle:
    if connection.jump is None:
        client = _connect_single_client(connection, timeout=timeout, root=root)
        return SSHClientBundle(client=client)

    jump_bundle = connect_client(connection.jump, timeout=timeout, root=root)
    jump_channel = None
    try:
        jump_transport = jump_bundle.get_transport()
        if not jump_transport or not jump_transport.is_active():
            raise SSHSkillError(
                f"Jump host transport is not active: {connection.jump.username}@{connection.jump.hostname}:{connection.jump.port}"
            )
        jump_channel = jump_transport.open_channel(
            "direct-tcpip",
            (connection.hostname, connection.port),
            ("127.0.0.1", 0),
            timeout=timeout,
        )
        target_client = _connect_single_client(
            connection,
            timeout=timeout,
            root=root,
            sock=jump_channel,
        )
        return SSHClientBundle(
            client=target_client,
            jump_clients=[*jump_bundle.jump_clients, jump_bundle.client],
        )
    except Exception:
        if jump_channel is not None:
            try:
                jump_channel.close()
            except Exception:
                pass
        jump_bundle.close()
        raise


def close_ssh_client(client_or_bundle: Any) -> None:
    if isinstance(client_or_bundle, SSHClientBundle):
        client_or_bundle.close()
    elif client_or_bundle is not None:
        close_raw_ssh_client(client_or_bundle)


class OutputCollector:
    """Collects bounded output in memory and spills full overflow to a 0600 file when truncated."""

    def __init__(self, *, stream_name: str, max_bytes: int, root: Path):
        self.stream_name = stream_name
        self.max_bytes = max_bytes
        self.root = root
        self.chunks: list[bytes] = []
        self.kept_bytes = 0
        self.total_bytes = 0
        self.truncated = False
        self.overflow_path: Path | None = None
        self._overflow_handle: Any | None = None

    def _open_overflow_file(self) -> None:
        directory = ensure_outputs_directory(self.root)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        token = secrets.token_hex(4)
        path = directory / f"{stamp}-{token}-{self.stream_name}.log"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd = os.open(path, flags, 0o600)
        if os.name != "nt":
            os.fchmod(fd, 0o600)
        handle = os.fdopen(fd, "wb")
        for existing in self.chunks:
            handle.write(existing)
        self.overflow_path = path
        self._overflow_handle = handle

    def append(self, data: bytes) -> None:
        if not data:
            return
        self.total_bytes += len(data)
        if self.max_bytes <= 0:
            self.chunks.append(data)
            self.kept_bytes += len(data)
            return

        if not self.truncated:
            remaining = self.max_bytes - self.kept_bytes
            if len(data) <= remaining:
                self.chunks.append(data)
                self.kept_bytes += len(data)
                return
            self._open_overflow_file()
            if remaining > 0:
                self.chunks.append(data[:remaining])
                self.kept_bytes += remaining
            self.truncated = True
            if self._overflow_handle is not None:
                self._overflow_handle.write(data)
        else:
            if self._overflow_handle is not None:
                self._overflow_handle.write(data)

    def close(self) -> None:
        if self._overflow_handle is not None:
            try:
                self._overflow_handle.flush()
            finally:
                self._overflow_handle.close()
                self._overflow_handle = None

    def text(self) -> str:
        return b"".join(self.chunks).decode("utf-8", errors="replace")


def _drain_channel_buffers(channel: Any, stdout_buf: OutputCollector, stderr_buf: OutputCollector) -> bool:
    received = False
    while channel.recv_ready():
        chunk = channel.recv(BUFFER_SIZE)
        if not chunk:
            break
        stdout_buf.append(chunk)
        received = True
    while channel.recv_stderr_ready():
        chunk = channel.recv_stderr(BUFFER_SIZE)
        if not chunk:
            break
        stderr_buf.append(chunk)
        received = True
    return received


def _wait_channel_activity(channel: Any, wait_seconds: float) -> None:
    if wait_seconds <= 0:
        return
    try:
        fileno = channel.fileno()
        if isinstance(fileno, int) and fileno >= 0:
            select.select([fileno], [], [], wait_seconds)
            return
    except Exception:
        pass
    time.sleep(wait_seconds)


def read_exec_result(
    channel: Any,
    *,
    timeout: int,
    root: Path,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    stdin_data: bytes | None = None,
) -> dict[str, Any]:
    stdout_buf = OutputCollector(stream_name="stdout", max_bytes=max_output_bytes, root=root)
    stderr_buf = OutputCollector(stream_name="stderr", max_bytes=max_output_bytes, root=root)
    deadline = time.monotonic() + timeout if timeout > 0 else None

    stdin_error: list[Exception] = []
    writer_thread: threading.Thread | None = None
    if stdin_data is not None:
        def _feed_stdin() -> None:
            try:
                offset = 0
                total = len(stdin_data)
                while offset < total:
                    channel.sendall(stdin_data[offset : offset + BUFFER_SIZE])
                    offset += BUFFER_SIZE
                try:
                    channel.shutdown_write()
                except Exception:
                    pass
            except Exception as exc:
                stdin_error.append(exc)

        writer_thread = threading.Thread(target=_feed_stdin, name="ssh-skill-stdin", daemon=True)
        writer_thread.start()

    try:
        while True:
            _drain_channel_buffers(channel, stdout_buf, stderr_buf)

            if channel.exit_status_ready():
                # Drain any trailing bytes still arriving before EOF
                eof_grace = time.monotonic() + 0.2
                while not getattr(channel, "eof_received", True) and not getattr(channel, "closed", False):
                    if _drain_channel_buffers(channel, stdout_buf, stderr_buf):
                        continue
                    if time.monotonic() >= eof_grace:
                        break
                    _wait_channel_activity(channel, 0.02)
                _drain_channel_buffers(channel, stdout_buf, stderr_buf)
                exit_code = int(channel.recv_exit_status())
                payload: dict[str, Any] = {
                    "success": exit_code == 0,
                    "exit_code": exit_code,
                    "stdout": stdout_buf.text(),
                    "stderr": stderr_buf.text(),
                }
                if stdout_buf.truncated:
                    payload["stdout_truncated"] = True
                    payload["stdout_bytes"] = stdout_buf.total_bytes
                    if stdout_buf.overflow_path is not None:
                        payload["stdout_file"] = str(stdout_buf.overflow_path)
                if stderr_buf.truncated:
                    payload["stderr_truncated"] = True
                    payload["stderr_bytes"] = stderr_buf.total_bytes
                    if stderr_buf.overflow_path is not None:
                        payload["stderr_file"] = str(stderr_buf.overflow_path)
                return payload

            if getattr(channel, "closed", False):
                _drain_channel_buffers(channel, stdout_buf, stderr_buf)
                if channel.exit_status_ready():
                    continue
                raise SSHSkillError("Remote SSH channel closed before returning an exit status")

            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    try:
                        channel.close()
                    except Exception:
                        pass
                    raise SSHSkillError(f"Remote command timed out after {timeout} seconds")
                wait_slice = min(0.05, remaining)
            else:
                wait_slice = 0.05

            _wait_channel_activity(channel, wait_slice)
    finally:
        stdout_buf.close()
        stderr_buf.close()
        if writer_thread is not None:
            writer_thread.join(timeout=1.0)


def exec_on_bundle(
    bundle: SSHClientBundle,
    command: str,
    *,
    timeout: int,
    root: Path,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    stdin_data: bytes | None = None,
) -> dict[str, Any]:
    transport = bundle.get_transport()
    if not transport or not transport.is_active():
        raise RemoteChannelOpenError("SSH transport is not active")
    try:
        channel = transport.open_session(timeout=timeout)
    except Exception as exc:
        raise RemoteChannelOpenError(f"Failed to open SSH channel: {exc}") from exc

    try:
        channel.settimeout(timeout)
        channel.exec_command(command)
        return read_exec_result(
            channel,
            timeout=timeout,
            root=root,
            max_output_bytes=max_output_bytes,
            stdin_data=stdin_data,
        )
    finally:
        try:
            channel.close()
        except Exception:
            pass


def build_script_command(interpreter: str, script_args: list[str]) -> str:
    clean_interp = interpreter.strip()
    if not clean_interp:
        raise SSHSkillError("--interpreter must not be empty")
    if not script_args:
        return f"{clean_interp} -s"
    quoted_args = " ".join(shlex.quote(arg) for arg in script_args)
    return f"{clean_interp} -s -- {quoted_args}"


def execute_direct(
    connection: ConnectionConfig,
    command: str,
    *,
    timeout: int,
    root: Path,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    stdin_data: bytes | None = None,
    save_name: str | None = None,
    stop_daemon_fn: Callable[[ConnectionConfig, Path], Any] | None = None,
) -> dict[str, Any]:
    bundle = connect_client(connection, timeout=timeout, root=root)
    try:
        if save_name:
            save_project_profile(
                save_name,
                connection,
                root=root,
                stop_daemon_fn=stop_daemon_fn,
            )
        result = exec_on_bundle(
            bundle,
            command,
            timeout=timeout,
            root=root,
            max_output_bytes=max_output_bytes,
            stdin_data=stdin_data,
        )
        result["method"] = "direct"
        return result
    finally:
        bundle.close()
