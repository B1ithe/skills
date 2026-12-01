from __future__ import annotations

import json
import os
import posixpath
import stat
import sys
import time
from pathlib import Path
from typing import Any, Callable

from .models import ConnectionConfig, SSHSkillError
from .profiles import save_project_profile
from .transport import SSHClientBundle, connect_client


def sftp_connect(
    connection: ConnectionConfig,
    *,
    timeout: int,
    root: Path,
    save_name: str | None = None,
    stop_daemon_fn: Callable[[ConnectionConfig, Path], Any] | None = None,
) -> tuple[SSHClientBundle, Any]:
    bundle = connect_client(connection, timeout=timeout, root=root)
    try:
        if save_name:
            save_project_profile(
                save_name,
                connection,
                root=root,
                stop_daemon_fn=stop_daemon_fn,
            )
        sftp = bundle.open_sftp()
        channel = sftp.get_channel()
        if channel is not None:
            channel.settimeout(timeout)
        return bundle, sftp
    except Exception:
        bundle.close()
        raise


def remote_is_dir(sftp: Any, path: str) -> bool:
    try:
        return stat.S_ISDIR(sftp.stat(path).st_mode)
    except (FileNotFoundError, OSError):
        return False


def remote_mkdir_p(sftp: Any, path: str) -> None:
    if not path or path == "/":
        return
    parts = [part for part in path.split("/") if part]
    current = "/" if path.startswith("/") else ""
    for part in parts:
        current = posixpath.join(current, part) if current else part
        try:
            sftp.stat(current)
        except OSError:
            sftp.mkdir(current)


def validate_safe_remote_entry_name(name: str, *, base_dir: Path, current_local_dir: Path) -> Path:
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise SSHSkillError(f"Refusing unsafe remote filename during SFTP download: {name!r}")
    resolved_base = base_dir.resolve(strict=False)
    candidate = (current_local_dir / name).resolve(strict=False)
    try:
        candidate.relative_to(resolved_base)
    except ValueError as exc:
        raise SSHSkillError(
            f"Refusing remote path traversal outside target directory: {name!r}"
        ) from exc
    return current_local_dir / name


def progress_printer(
    path: str,
    total: int,
    no_progress: bool,
    *,
    min_interval_seconds: float = 1.0,
    min_percent_step: float = 25.0,
):
    state = {"last_time": 0.0, "last_percent": -min_percent_step}

    def callback(transferred: int, _total: int) -> None:
        if no_progress:
            return
        now = time.monotonic()
        percent = round((transferred / total * 100), 2) if total else 100.0
        is_complete = total == 0 or transferred >= total
        if not is_complete:
            if (
                now - state["last_time"] < min_interval_seconds
                and percent - state["last_percent"] < min_percent_step
            ):
                return
        state["last_time"] = now
        state["last_percent"] = percent
        print(
            json.dumps(
                {"file": path, "transferred": transferred, "total": total, "percent": percent},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )

    return callback


def upload_path(
    connection: ConnectionConfig,
    local_path: Path,
    remote_path: str,
    *,
    root: Path,
    recursive: bool,
    no_progress: bool,
    timeout: int = 30,
    save_name: str | None = None,
    stop_daemon_fn: Callable[[ConnectionConfig, Path], Any] | None = None,
) -> dict[str, Any]:
    if not local_path.exists():
        raise SSHSkillError(f"Local path not found: {local_path}")
    bundle, sftp = sftp_connect(
        connection,
        timeout=timeout,
        root=root,
        save_name=save_name,
        stop_daemon_fn=stop_daemon_fn,
    )
    transferred_files = 0
    transferred_bytes = 0
    skipped_symlinks = 0
    resolved_remote_path = remote_path
    try:
        if local_path.is_dir():
            if not recursive:
                raise SSHSkillError(f"Local path is a directory; use --recursive: {local_path}")
            remote_mkdir_p(sftp, remote_path)
            for dirpath, dirnames, filenames in os.walk(local_path, followlinks=False):
                current_dir = Path(dirpath)
                rel_dir = current_dir.relative_to(local_path).as_posix()
                remote_dir = remote_path if rel_dir == "." else posixpath.join(remote_path, rel_dir)
                remote_mkdir_p(sftp, remote_dir)

                kept_dirs: list[str] = []
                for dirname in sorted(dirnames):
                    sub = current_dir / dirname
                    if sub.is_symlink():
                        skipped_symlinks += 1
                        continue
                    kept_dirs.append(dirname)
                dirnames[:] = kept_dirs

                for filename in sorted(filenames):
                    file_path = current_dir / filename
                    if file_path.is_symlink() or not file_path.is_file():
                        if file_path.is_symlink():
                            skipped_symlinks += 1
                        continue
                    remote_file = posixpath.join(remote_dir, filename)
                    size = file_path.stat().st_size
                    sftp.put(
                        str(file_path),
                        remote_file,
                        callback=progress_printer(str(file_path), size, no_progress),
                    )
                    transferred_files += 1
                    transferred_bytes += size
        else:
            target = remote_path
            if target.endswith("/") or remote_is_dir(sftp, target):
                target = posixpath.join(target, local_path.name)
            remote_mkdir_p(sftp, posixpath.dirname(target))
            size = local_path.stat().st_size
            sftp.put(
                str(local_path),
                target,
                callback=progress_printer(str(local_path), size, no_progress),
            )
            transferred_files = 1
            transferred_bytes = size
            resolved_remote_path = target

        payload: dict[str, Any] = {
            "success": True,
            "operation": "upload",
            "files": transferred_files,
            "bytes": transferred_bytes,
            "local_path": str(local_path),
            "remote_path": remote_path,
            "resolved_remote_path": resolved_remote_path,
        }
        if skipped_symlinks:
            payload["skipped_symlinks"] = skipped_symlinks
        return payload
    finally:
        try:
            sftp.close()
        except Exception:
            pass
        bundle.close()


def download_path(
    connection: ConnectionConfig,
    remote_path: str,
    local_path: Path,
    *,
    root: Path,
    recursive: bool,
    no_progress: bool,
    timeout: int = 30,
    save_name: str | None = None,
    stop_daemon_fn: Callable[[ConnectionConfig, Path], Any] | None = None,
) -> dict[str, Any]:
    bundle, sftp = sftp_connect(
        connection,
        timeout=timeout,
        root=root,
        save_name=save_name,
        stop_daemon_fn=stop_daemon_fn,
    )
    transferred_files = 0
    transferred_bytes = 0
    skipped_entries = 0
    resolved_local_path = local_path
    try:
        if remote_is_dir(sftp, remote_path):
            if not recursive:
                raise SSHSkillError(f"Remote path is a directory; use --recursive: {remote_path}")
            local_path.mkdir(parents=True, exist_ok=True)
            stack = [(remote_path, local_path)]
            while stack:
                remote_dir, local_dir = stack.pop()
                local_dir.mkdir(parents=True, exist_ok=True)
                for attr in sftp.listdir_attr(remote_dir):
                    local_item = validate_safe_remote_entry_name(
                        attr.filename,
                        base_dir=local_path,
                        current_local_dir=local_dir,
                    )
                    remote_item = posixpath.join(remote_dir, attr.filename)
                    mode = attr.st_mode or 0
                    if stat.S_ISLNK(mode):
                        skipped_entries += 1
                        continue
                    if stat.S_ISDIR(mode):
                        stack.append((remote_item, local_item))
                    elif stat.S_ISREG(mode):
                        size = int(attr.st_size or 0)
                        sftp.get(
                            remote_item,
                            str(local_item),
                            callback=progress_printer(remote_item, size, no_progress),
                        )
                        transferred_files += 1
                        transferred_bytes += size
                    else:
                        skipped_entries += 1
        else:
            try:
                attrs = sftp.stat(remote_path)
            except OSError as exc:
                raise SSHSkillError(f"Remote path not found: {remote_path}") from exc
            target = local_path
            if local_path.exists() and local_path.is_dir():
                basename = posixpath.basename(remote_path.rstrip("/"))
                target = validate_safe_remote_entry_name(
                    basename,
                    base_dir=local_path,
                    current_local_dir=local_path,
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            size = int(attrs.st_size or 0)
            sftp.get(
                remote_path,
                str(target),
                callback=progress_printer(remote_path, size, no_progress),
            )
            transferred_files = 1
            transferred_bytes = size
            resolved_local_path = target

        payload: dict[str, Any] = {
            "success": True,
            "operation": "download",
            "files": transferred_files,
            "bytes": transferred_bytes,
            "remote_path": remote_path,
            "local_path": str(local_path),
            "resolved_local_path": str(resolved_local_path),
        }
        if skipped_entries:
            payload["skipped_entries"] = skipped_entries
        return payload
    finally:
        try:
            sftp.close()
        except Exception:
            pass
        bundle.close()
