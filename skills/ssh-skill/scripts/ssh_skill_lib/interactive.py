from __future__ import annotations

import json
import os
import select
import signal
import sys
import time
from pathlib import Path
from typing import Any

from .models import (
    BUFFER_SIZE,
    ConnectionConfig,
    SSHSkillError,
    collect_connection_secrets,
    format_timestamp,
    redact_secrets,
)
from .transport import connect_client


def resolve_project_output_path(path: Path, *, root: Path, option: str) -> Path:
    expanded = path.expanduser()
    candidate = expanded if expanded.is_absolute() else root / expanded
    resolved = candidate.resolve(strict=False)
    resolved_root = root.resolve(strict=False)
    try:
        resolved.relative_to(resolved_root)
    except ValueError as exc:
        raise SSHSkillError(f"{option} must be inside the project root: {root}") from exc
    return resolved


def prepare_output_path(
    path: Path | None,
    *,
    root: Path,
    option: str,
    overwrite: bool,
    append: bool = False,
) -> Path | None:
    if path is None:
        return None
    if overwrite and append:
        raise SSHSkillError(f"{option} cannot use overwrite and append together")
    resolved = resolve_project_output_path(path, root=root, option=option)
    if resolved.exists() and not overwrite and not append:
        raise SSHSkillError(
            f"{option} already exists; use the matching overwrite or append option: {resolved}"
        )
    return resolved


def open_interactive_log(path: Path | None, *, append: bool, overwrite: bool):
    if path is None:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "ab" if append else "wb" if overwrite else "xb"
    return path.open(mode)


def write_interactive_summary(path: Path | None, payload: dict[str, Any], *, overwrite: bool) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "w" if overwrite else "x"
    with path.open(mode, encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def current_terminal_size(rows: int | None = None, cols: int | None = None) -> tuple[int, int]:
    if rows is not None and cols is not None:
        return rows, cols
    try:
        size = os.get_terminal_size(sys.stdin.fileno())
        terminal_rows = size.lines
        terminal_cols = size.columns
    except OSError:
        terminal_rows = 24
        terminal_cols = 80
    return rows or terminal_rows or 24, cols or terminal_cols or 80


def write_terminal_output(data: bytes, *, fd: int, log_handle: Any | None) -> None:
    if not data:
        return
    os.write(fd, data)
    if log_handle is not None:
        log_handle.write(data)
        log_handle.flush()


def drain_interactive_channel(
    channel: Any,
    *,
    stdout_fd: int,
    stderr_fd: int,
    log_handle: Any | None,
) -> None:
    while True:
        received = False
        if channel.recv_ready():
            data = channel.recv(BUFFER_SIZE)
            if data:
                write_terminal_output(data, fd=stdout_fd, log_handle=log_handle)
                received = True
        if channel.recv_stderr_ready():
            data = channel.recv_stderr(BUFFER_SIZE)
            if data:
                write_terminal_output(data, fd=stderr_fd, log_handle=log_handle)
                received = True
        if not received:
            return


def bridge_interactive_channel(
    channel: Any,
    *,
    shell_mode: bool,
    session_timeout: int | None,
    rows: int | None,
    cols: int | None,
    log_handle: Any | None,
) -> tuple[int, str]:
    try:
        import termios
        import tty
    except ImportError as exc:
        raise SSHSkillError("interactive PTY mode is only supported on POSIX platforms") from exc

    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    stderr_fd = sys.stderr.fileno()
    started = time.monotonic()
    old_attrs = termios.tcgetattr(stdin_fd)
    old_winch_handler = None
    resize_pending = False

    def mark_resize(_signum: int | None = None, _frame: Any | None = None) -> None:
        nonlocal resize_pending
        resize_pending = True

    def apply_resize() -> None:
        resized_rows, resized_cols = current_terminal_size(rows, cols)
        try:
            channel.resize_pty(width=resized_cols, height=resized_rows)
        except Exception:
            pass

    try:
        tty.setraw(stdin_fd)
        if hasattr(signal, "SIGWINCH"):
            old_winch_handler = signal.getsignal(signal.SIGWINCH)
            signal.signal(signal.SIGWINCH, mark_resize)
        while True:
            if resize_pending:
                resize_pending = False
                apply_resize()

            if session_timeout is not None and time.monotonic() - started >= session_timeout:
                channel.close()
                return 255, "session timeout"

            try:
                readables, _, _ = select.select([stdin_fd, channel], [], [], 0.1)
            except InterruptedError:
                continue

            if resize_pending:
                resize_pending = False
                apply_resize()

            if channel in readables:
                drain_interactive_channel(
                    channel,
                    stdout_fd=stdout_fd,
                    stderr_fd=stderr_fd,
                    log_handle=log_handle,
                )
            if stdin_fd in readables:
                data = os.read(stdin_fd, BUFFER_SIZE)
                if not data:
                    try:
                        channel.shutdown_write()
                    except Exception:
                        pass
                else:
                    # Pass Ctrl+D (\x04) and all other control keys through to the remote PTY.
                    channel.sendall(data)

            drain_interactive_channel(
                channel,
                stdout_fd=stdout_fd,
                stderr_fd=stderr_fd,
                log_handle=log_handle,
            )
            if channel.exit_status_ready():
                return int(channel.recv_exit_status()), ""
            if channel.closed:
                if channel.exit_status_ready():
                    return int(channel.recv_exit_status()), ""
                if shell_mode:
                    return 0, ""
                return 255, "ssh channel closed without exit status"
    finally:
        termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_attrs)
        if old_winch_handler is not None and hasattr(signal, "SIGWINCH"):
            signal.signal(signal.SIGWINCH, old_winch_handler)


def build_interactive_summary(
    *,
    target: str,
    shell_mode: bool,
    command: str | None,
    started_at: str,
    started_monotonic: float,
    exit_code: int,
    disconnect_reason: str,
) -> dict[str, Any]:
    ended_at = format_timestamp()
    duration = max(0, int(round(time.monotonic() - started_monotonic)))
    return {
        "success": exit_code == 0,
        "target": target,
        "mode": "shell" if shell_mode else "command",
        "command": command or "",
        "shell": shell_mode,
        "exit_code": exit_code,
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_seconds": duration,
        "disconnect_reason": disconnect_reason,
    }


def run_interactive(
    connection: ConnectionConfig,
    *,
    root: Path,
    command: str | None,
    shell_mode: bool,
    connect_timeout: int,
    session_timeout: int | None,
    term: str,
    rows: int | None,
    cols: int | None,
    summary_path: Path | None,
    overwrite_summary: bool,
    log_path: Path | None,
    append_log: bool,
    overwrite_log: bool,
) -> int:
    started_at = format_timestamp()
    started_monotonic = time.monotonic()
    log_handle = None
    bundle = None
    channel = None

    def finish(exit_code: int, reason: str = "") -> int:
        summary = build_interactive_summary(
            target=connection.target,
            shell_mode=shell_mode,
            command=command,
            started_at=started_at,
            started_monotonic=started_monotonic,
            exit_code=exit_code,
            disconnect_reason=reason,
        )
        try:
            write_interactive_summary(summary_path, summary, overwrite=overwrite_summary)
        except Exception as exc:
            print(f"interactive summary write failed: {exc}", file=sys.stderr)
        if reason:
            print(f"interactive: {reason}", file=sys.stderr)
        return exit_code

    if os.name == "nt":
        return finish(2, "interactive PTY mode is only supported on POSIX platforms")
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return finish(2, "interactive requires a local TTY; use exec for non-interactive commands")

    try:
        import termios  # noqa: F401
    except ImportError:
        return finish(2, "interactive PTY mode is only supported on POSIX platforms")

    try:
        log_handle = open_interactive_log(log_path, append=append_log, overwrite=overwrite_log)
        bundle = connect_client(connection, timeout=connect_timeout, root=root)
        initial_rows, initial_cols = current_terminal_size(rows, cols)
        if shell_mode:
            channel = bundle.invoke_shell(
                term=term,
                width=initial_cols,
                height=initial_rows,
            )
        else:
            transport = bundle.get_transport()
            if not transport:
                return finish(255, "ssh transport is unavailable")
            channel = transport.open_session(timeout=connect_timeout)
            channel.get_pty(term=term, width=initial_cols, height=initial_rows)
            channel.exec_command(command or "")
        exit_code, reason = bridge_interactive_channel(
            channel,
            shell_mode=shell_mode,
            session_timeout=session_timeout,
            rows=rows,
            cols=cols,
            log_handle=log_handle,
        )
        return finish(exit_code, reason)
    except Exception as exc:
        if type(exc).__name__ == "error" and type(exc).__module__ == "termios":
            return finish(2, f"local TTY setup failed: {exc}")
        message = redact_secrets(f"{type(exc).__name__}: {exc}", collect_connection_secrets(connection))
        return finish(255, message)
    finally:
        if channel is not None:
            try:
                channel.close()
            except Exception:
                pass
        if log_handle is not None:
            try:
                log_handle.close()
            except Exception:
                pass
        if bundle is not None:
            bundle.close()
