#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import shlex
import sys
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from ssh_skill_lib.daemon import (
    SSHDaemon,
    daemon_list,
    daemon_status,
    daemon_stop,
    daemon_stop_all,
    read_daemon_start_stdin,
    start_daemon_background,
    try_daemon_execute,
)
from ssh_skill_lib.interactive import prepare_output_path, run_interactive
from ssh_skill_lib.models import (
    DEFAULT_MAX_OUTPUT_BYTES,
    IDLE_TIMEOUT_SECONDS,
    VALID_HOST_KEY_POLICIES,
    ConnectionConfig,
    ConnectionOptions,
    DependencyError,
    SSHSkillError,
    collect_connection_secrets,
    ensure_paramiko,
    json_error,
    json_print,
    redact_secrets,
    validate_non_negative_int,
    validate_positive_int,
)
from ssh_skill_lib.profiles import (
    find_targets,
    list_targets,
    load_project_profiles,
    prepare_connection_options,
    remove_project_profile,
    resolve_connection,
    resolve_control_connection,
    save_project_profile,
)
from ssh_skill_lib.sftp import download_path, upload_path
from ssh_skill_lib.transport import build_script_command, connect_client, execute_direct


def split_cli_and_remote_argv(raw_argv: list[str]) -> tuple[list[str], list[str], bool]:
    if "--" not in raw_argv:
        return list(raw_argv), [], False
    sep_index = raw_argv.index("--")
    return list(raw_argv[:sep_index]), list(raw_argv[sep_index + 1 :]), True


def command_from_parts(parts: list[str]) -> str:
    if not parts:
        raise SSHSkillError("Missing remote command after --")
    if len(parts) == 1:
        return parts[0]
    return shlex.join(parts)


def _connection_options_from_args(args: argparse.Namespace) -> ConnectionOptions:
    if getattr(args, "password_stdin", False):
        raise SSHSkillError(
            "--password-stdin is not supported; use --password-env <VAR>, --password, or a saved profile"
        )
    identity_file = getattr(args, "identity_file", None)
    jump_identity_file = getattr(args, "jump_identity_file", None)
    known_hosts = getattr(args, "known_hosts", None)
    return ConnectionOptions(
        username=getattr(args, "username", None),
        password=getattr(args, "password", None),
        password_env=getattr(args, "password_env", None),
        identity_file=str(identity_file) if identity_file is not None else None,
        passphrase_env=getattr(args, "passphrase_env", None),
        use_agent=bool(getattr(args, "use_agent", False)),
        port=getattr(args, "port", None),
        jump=getattr(args, "jump", None),
        jump_username=getattr(args, "jump_username", None),
        jump_port=getattr(args, "jump_port", None),
        jump_password=getattr(args, "jump_password", None),
        jump_password_env=getattr(args, "jump_password_env", None),
        jump_identity_file=str(jump_identity_file) if jump_identity_file is not None else None,
        jump_passphrase_env=getattr(args, "jump_passphrase_env", None),
        jump_use_agent=bool(getattr(args, "jump_use_agent", False)),
        host_key_policy=getattr(args, "host_key_policy", None),
        known_hosts=str(known_hosts) if known_hosts is not None else None,
        save=bool(getattr(args, "save", False)),
        save_as=getattr(args, "save_as", None),
    )


def _add_common_auth_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--username", help="SSH username")
    parser.add_argument(
        "--password",
        help="SSH password (may be exposed in shell history and process listings; prefer --password-env)",
    )
    parser.add_argument(
        "--password-env",
        help="Environment variable name containing the SSH password",
    )
    parser.add_argument("--password-stdin", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--identity-file", help="Private key file path")
    parser.add_argument(
        "--passphrase-env",
        help="Environment variable name containing the private key passphrase",
    )
    parser.add_argument(
        "--use-agent",
        action="store_true",
        help="Authenticate using the local SSH agent",
    )
    parser.add_argument("--port", type=int, help="SSH port")
    parser.add_argument(
        "--jump",
        help="Jump host profile name or [user@]host[:port]",
    )
    parser.add_argument("--jump-username", help="Jump host SSH username")
    parser.add_argument("--jump-port", type=int, help="Jump host SSH port")
    parser.add_argument("--jump-password", help="Jump host SSH password")
    parser.add_argument(
        "--jump-password-env",
        help="Environment variable name containing the jump host SSH password",
    )
    parser.add_argument("--jump-identity-file", help="Jump host private key file path")
    parser.add_argument(
        "--jump-passphrase-env",
        help="Environment variable name containing the jump host private key passphrase",
    )
    parser.add_argument(
        "--jump-use-agent",
        action="store_true",
        help="Authenticate to the jump host using the local SSH agent",
    )
    parser.add_argument(
        "--host-key-policy",
        choices=list(VALID_HOST_KEY_POLICIES),
        help="Host key verification policy (default: accept-new)",
    )
    parser.add_argument(
        "--known-hosts",
        help="Path to known_hosts file (default: .ssh-skill/known_hosts)",
    )


def add_connection_arguments(parser: argparse.ArgumentParser) -> None:
    _add_common_auth_arguments(parser)
    parser.add_argument(
        "--save",
        action="store_true",
        help="Save the successfully authenticated connection as a project profile",
    )
    parser.add_argument("--save-as", help="Project profile name; requires --save")


def add_control_identity_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--username", help="SSH username for direct daemon lookup")
    parser.add_argument("--port", type=int, help="SSH port")
    parser.add_argument("--jump", help="Jump host profile or [user@]host[:port] for daemon lookup")
    parser.add_argument("--jump-username", help="Jump host username for daemon lookup")
    parser.add_argument("--jump-port", type=int, help="Jump host port for daemon lookup")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="SSH skill CLI")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Project root for local state")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("list", help="List saved SSH profiles")

    find_parser = subparsers.add_parser("find", help="Find saved SSH profiles")
    find_parser.add_argument("keyword")

    test_parser = subparsers.add_parser("test", help="Test an SSH connection")
    test_parser.add_argument("target")
    test_parser.add_argument("--timeout", type=int, default=30)
    add_connection_arguments(test_parser)

    exec_parser = subparsers.add_parser("exec", help="Execute a remote command")
    exec_parser.add_argument("target")
    exec_parser.add_argument("--timeout", type=int, default=30)
    exec_parser.add_argument("--no-daemon", action="store_true")
    exec_parser.add_argument(
        "--max-output-bytes",
        type=int,
        default=DEFAULT_MAX_OUTPUT_BYTES,
        help="Maximum bytes per stream kept in JSON output (0 for unlimited; overflow spills to .ssh-skill/outputs/)",
    )
    exec_parser.add_argument(
        "--script",
        type=Path,
        help="Local script file to execute remotely over stdin",
    )
    exec_parser.add_argument(
        "--interpreter",
        default="sh",
        help="Remote interpreter used with --script (default: sh)",
    )
    add_connection_arguments(exec_parser)
    exec_parser.add_argument("remote_command", nargs="*")

    interactive_parser = subparsers.add_parser(
        "interactive",
        help="Run a remote command or shell through a local interactive PTY",
    )
    interactive_parser.add_argument("target")
    _add_common_auth_arguments(interactive_parser)
    interactive_parser.add_argument("--connect-timeout", type=int, default=30)
    interactive_parser.add_argument("--session-timeout", type=int)
    interactive_parser.add_argument("--term")
    interactive_parser.add_argument("--rows", type=int)
    interactive_parser.add_argument("--cols", type=int)
    interactive_parser.add_argument("--shell", action="store_true")
    interactive_parser.add_argument("--summary-file", type=Path)
    interactive_parser.add_argument("--overwrite-summary", action="store_true")
    interactive_parser.add_argument("--log-file", type=Path)
    log_group = interactive_parser.add_mutually_exclusive_group()
    log_group.add_argument("--append-log", action="store_true")
    log_group.add_argument("--overwrite-log", action="store_true")

    upload_parser = subparsers.add_parser("upload", help="Upload a file or directory")
    upload_parser.add_argument("target")
    upload_parser.add_argument("local_path", type=Path)
    upload_parser.add_argument("remote_path")
    upload_parser.add_argument("--timeout", type=int, default=30)
    upload_parser.add_argument("--recursive", action="store_true")
    upload_parser.add_argument("--no-progress", action="store_true")
    add_connection_arguments(upload_parser)

    download_parser = subparsers.add_parser("download", help="Download a file or directory")
    download_parser.add_argument("target")
    download_parser.add_argument("remote_path")
    download_parser.add_argument("local_path", type=Path)
    download_parser.add_argument("--timeout", type=int, default=30)
    download_parser.add_argument("--recursive", action="store_true")
    download_parser.add_argument("--no-progress", action="store_true")
    add_connection_arguments(download_parser)

    profiles_parser = subparsers.add_parser(
        "profiles",
        help="List or remove saved SSH profiles",
    )
    profiles_parser.add_argument("action", choices=["list", "remove"])
    profiles_parser.add_argument("name", nargs="?")

    control_parser = subparsers.add_parser("control", help="Manage background SSH daemons")
    control_parser.add_argument("action", choices=["status", "stop", "list", "stop-all"])
    control_parser.add_argument("target", nargs="?")
    add_control_identity_arguments(control_parser)

    daemon_parser = subparsers.add_parser("daemon", help=argparse.SUPPRESS)
    daemon_subparsers = daemon_parser.add_subparsers(dest="daemon_command", required=True)
    start_parser = daemon_subparsers.add_parser("start")
    start_parser.add_argument("--stdin", action="store_true", required=True)
    start_parser.add_argument("--idle-timeout", type=int, default=IDLE_TIMEOUT_SECONDS)

    return parser


def _stop_daemon_cb(connection: ConnectionConfig, root: Path) -> dict[str, Any]:
    return daemon_stop(connection, root=root)


def _missing_auth_message(connection: ConnectionConfig) -> str:
    if connection.password_env:
        return (
            f"No matching daemon for {connection.username}@{connection.hostname}:{connection.port}, "
            f"and environment variable {connection.password_env} is not set or empty"
        )
    if connection.jump is not None and not connection.jump.has_auth():
        if connection.jump.password_env:
            return (
                f"Jump host {connection.jump.username}@{connection.jump.hostname}:{connection.jump.port} "
                f"environment variable {connection.jump.password_env} is not set or empty"
            )
        return (
            f"Jump host {connection.jump.username}@{connection.jump.hostname}:{connection.jump.port} "
            "requires authentication"
        )
    return (
        f"No matching daemon for {connection.username}@{connection.hostname}:{connection.port}; "
        "provide --password, --password-env, --identity-file, --use-agent, or use a saved profile"
    )


def _connection_chain_has_auth(connection: ConnectionConfig) -> bool:
    current: ConnectionConfig | None = connection
    while current is not None:
        if not current.has_auth():
            return False
        current = current.jump
    return True


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    cli_argv, remote_argv, separator_present = split_cli_and_remote_argv(raw_argv)
    args = parser.parse_args(cli_argv)
    root = Path(args.root).resolve()
    secret_values: set[str] = set()

    try:
        try:
            secret_values.update(
                profile.password for profile in load_project_profiles(root).values() if profile.password
            )
        except SSHSkillError:
            pass

        if args.command == "list":
            json_print(
                {
                    "success": True,
                    "operation": "list",
                    "targets": list_targets(root=root),
                }
            )
            return 0

        if args.command == "find":
            json_print(
                {
                    "success": True,
                    "operation": "find",
                    "keyword": args.keyword,
                    "targets": find_targets(args.keyword, root=root),
                }
            )
            return 0

        if args.command == "profiles":
            if args.action == "list":
                if args.name is not None:
                    raise SSHSkillError("profiles list does not accept a profile name")
                json_print(
                    {
                        "success": True,
                        "operation": "profiles_list",
                        "profiles": [
                            profile.as_dict()
                            for profile in sorted(
                                load_project_profiles(root).values(),
                                key=lambda item: item.name.lower(),
                            )
                        ],
                    }
                )
                return 0
            if not args.name:
                raise SSHSkillError("profiles remove requires a profile name")
            result = remove_project_profile(args.name, root=root, stop_daemon_fn=_stop_daemon_cb)
            result["operation"] = "profiles_remove"
            json_print(result)
            return 0 if result["removed"] else 1

        if args.command == "test":
            options = prepare_connection_options(_connection_options_from_args(args))
            if options.password:
                secret_values.add(options.password)
            if options.jump_password:
                secret_values.add(options.jump_password)
            connection = resolve_connection(
                args.target,
                root=root,
                options=options,
                require_auth=True,
            )
            secret_values.update(collect_connection_secrets(connection))
            from ssh_skill_lib.models import validate_connection_auth_files

            validate_connection_auth_files(connection)
            ensure_paramiko()
            timeout = int(validate_positive_int(args.timeout, "--timeout") or 30)
            bundle = connect_client(connection, timeout=timeout, root=root)
            try:
                if options.save:
                    save_project_profile(
                        options.save_as or args.target,
                        connection,
                        root=root,
                        stop_daemon_fn=_stop_daemon_cb,
                    )
            finally:
                bundle.close()
            payload: dict[str, Any] = {
                "success": True,
                "operation": "test",
                "target": args.target,
                "source": connection.source,
                "host_key_policy": connection.host_key_policy,
            }
            if connection.jump is not None:
                payload["jump"] = f"{connection.jump.username}@{connection.jump.hostname}:{connection.jump.port}"
            json_print(payload)
            return 0

        if args.command == "exec":
            options = prepare_connection_options(_connection_options_from_args(args))
            if options.password:
                secret_values.add(options.password)
            if options.jump_password:
                secret_values.add(options.jump_password)

            timeout = int(validate_positive_int(args.timeout, "--timeout") or 30)
            max_output_bytes = int(
                validate_non_negative_int(args.max_output_bytes, "--max-output-bytes")
                if args.max_output_bytes is not None
                else DEFAULT_MAX_OUTPUT_BYTES
            )
            no_daemon = bool(args.no_daemon)

            stdin_data: bytes | None = None
            if args.script is not None:
                script_path = Path(args.script).expanduser()
                if not script_path.exists() or not script_path.is_file():
                    raise SSHSkillError(f"Script file not found: {script_path}")
                stdin_data = script_path.read_bytes()
                script_args = remote_argv if separator_present else list(args.remote_command)
                command = build_script_command(args.interpreter, script_args)
            else:
                if separator_present:
                    if args.remote_command:
                        raise SSHSkillError(
                            f"Unexpected arguments before --: {' '.join(args.remote_command)}"
                        )
                    command = command_from_parts(remote_argv)
                else:
                    command = command_from_parts(list(args.remote_command))

            require_auth_now = no_daemon or bool(options.save)
            connection = resolve_connection(
                args.target,
                root=root,
                options=options,
                require_auth=require_auth_now,
            )
            secret_values.update(collect_connection_secrets(connection))
            from ssh_skill_lib.models import validate_connection_auth_files

            result: dict[str, Any] | None = None
            must_validate_new_creds = bool(options.save and connection.explicit_auth)

            if no_daemon:
                validate_connection_auth_files(connection)
                ensure_paramiko()
                result = execute_direct(
                    connection,
                    command,
                    timeout=timeout,
                    root=root,
                    max_output_bytes=max_output_bytes,
                    stdin_data=stdin_data,
                    save_name=(options.save_as or args.target) if options.save else None,
                    stop_daemon_fn=_stop_daemon_cb,
                )
            else:
                if must_validate_new_creds:
                    # Explicit new credentials with --save: rotate any existing daemon so new creds are verified.
                    daemon_stop(connection, root=root)
                else:
                    result = try_daemon_execute(
                        connection,
                        command,
                        root=root,
                        timeout=timeout,
                        max_output_bytes=max_output_bytes,
                        stdin_data=stdin_data,
                    )
                    if result is not None and options.save:
                        save_project_profile(
                            options.save_as or args.target,
                            connection,
                            root=root,
                            stop_daemons=False,
                        )

                if result is None:
                    if not _connection_chain_has_auth(connection):
                        raise SSHSkillError(_missing_auth_message(connection))
                    validate_connection_auth_files(connection)
                    ensure_paramiko()
                    if start_daemon_background(
                        connection,
                        root=root,
                        idle_timeout=IDLE_TIMEOUT_SECONDS,
                        entry_script=Path(__file__).resolve(),
                    ):
                        if options.save:
                            save_project_profile(
                                options.save_as or args.target,
                                connection,
                                root=root,
                                stop_daemons=False,
                            )
                        result = try_daemon_execute(
                            connection,
                            command,
                            root=root,
                            timeout=timeout,
                            max_output_bytes=max_output_bytes,
                            stdin_data=stdin_data,
                        )

                if result is None:
                    if not _connection_chain_has_auth(connection):
                        raise SSHSkillError(_missing_auth_message(connection))
                    validate_connection_auth_files(connection)
                    ensure_paramiko()
                    result = execute_direct(
                        connection,
                        command,
                        timeout=timeout,
                        root=root,
                        max_output_bytes=max_output_bytes,
                        stdin_data=stdin_data,
                        save_name=(options.save_as or args.target) if options.save else None,
                        stop_daemon_fn=_stop_daemon_cb,
                    )

            result["operation"] = "exec"
            json_print(result)
            return 0 if result.get("success") else 1

        if args.command == "interactive":
            options = prepare_connection_options(_connection_options_from_args(args))
            if options.password:
                secret_values.add(options.password)
            if options.jump_password:
                secret_values.add(options.jump_password)
            shell_mode = bool(args.shell)
            if shell_mode:
                if separator_present and remote_argv:
                    raise SSHSkillError("--shell cannot be combined with a remote command")
                command: str | None = None
            else:
                if not separator_present:
                    raise SSHSkillError("interactive requires -- <remote command> or --shell")
                command = command_from_parts(remote_argv)

            connect_timeout = validate_positive_int(args.connect_timeout, "--connect-timeout")
            session_timeout = validate_positive_int(args.session_timeout, "--session-timeout")
            rows = validate_positive_int(args.rows, "--rows")
            cols = validate_positive_int(args.cols, "--cols")
            summary_path = prepare_output_path(
                args.summary_file,
                root=root,
                option="--summary-file",
                overwrite=bool(args.overwrite_summary),
            )
            log_path = prepare_output_path(
                args.log_file,
                root=root,
                option="--log-file",
                overwrite=bool(args.overwrite_log),
                append=bool(args.append_log),
            )
            term = (args.term or os.environ.get("TERM") or "xterm-256color").strip() or "xterm-256color"
            connection = resolve_connection(
                args.target,
                root=root,
                options=options,
                require_auth=True,
            )
            secret_values.update(collect_connection_secrets(connection))
            from ssh_skill_lib.models import validate_connection_auth_files

            validate_connection_auth_files(connection)
            ensure_paramiko()
            return run_interactive(
                connection,
                root=root,
                command=command,
                shell_mode=shell_mode,
                connect_timeout=int(connect_timeout or 30),
                session_timeout=session_timeout,
                term=term,
                rows=rows,
                cols=cols,
                summary_path=summary_path,
                overwrite_summary=bool(args.overwrite_summary),
                log_path=log_path,
                append_log=bool(args.append_log),
                overwrite_log=bool(args.overwrite_log),
            )

        if args.command == "upload":
            options = prepare_connection_options(_connection_options_from_args(args))
            if options.password:
                secret_values.add(options.password)
            if options.jump_password:
                secret_values.add(options.jump_password)
            connection = resolve_connection(
                args.target,
                root=root,
                options=options,
                require_auth=True,
            )
            secret_values.update(collect_connection_secrets(connection))
            from ssh_skill_lib.models import validate_connection_auth_files

            validate_connection_auth_files(connection)
            ensure_paramiko()
            timeout = int(validate_positive_int(args.timeout, "--timeout") or 30)
            result = upload_path(
                connection,
                args.local_path,
                args.remote_path,
                root=root,
                recursive=args.recursive,
                no_progress=args.no_progress,
                timeout=timeout,
                save_name=(options.save_as or args.target) if options.save else None,
                stop_daemon_fn=_stop_daemon_cb,
            )
            json_print(result)
            return 0

        if args.command == "download":
            options = prepare_connection_options(_connection_options_from_args(args))
            if options.password:
                secret_values.add(options.password)
            if options.jump_password:
                secret_values.add(options.jump_password)
            connection = resolve_connection(
                args.target,
                root=root,
                options=options,
                require_auth=True,
            )
            secret_values.update(collect_connection_secrets(connection))
            from ssh_skill_lib.models import validate_connection_auth_files

            validate_connection_auth_files(connection)
            ensure_paramiko()
            timeout = int(validate_positive_int(args.timeout, "--timeout") or 30)
            result = download_path(
                connection,
                args.remote_path,
                args.local_path,
                root=root,
                recursive=args.recursive,
                no_progress=args.no_progress,
                timeout=timeout,
                save_name=(options.save_as or args.target) if options.save else None,
                stop_daemon_fn=_stop_daemon_cb,
            )
            json_print(result)
            return 0

        if args.command == "control":
            if args.action == "list":
                if args.target is not None:
                    raise SSHSkillError("control list does not accept a target")
                daemons = daemon_list(root=root)
                json_print(
                    {
                        "success": True,
                        "operation": "control_list",
                        "daemons": daemons,
                        "count": len(daemons),
                    }
                )
                return 0
            if args.action == "stop-all":
                if args.target is not None:
                    raise SSHSkillError("control stop-all does not accept a target")
                summary = daemon_stop_all(root=root)
                json_print(
                    {
                        "success": True,
                        "operation": "control_stop_all",
                        **summary,
                    }
                )
                return 0
            if not args.target:
                raise SSHSkillError(f"control {args.action} requires a target")
            connection = resolve_control_connection(
                args.target,
                root=root,
                username=args.username,
                port=args.port,
                jump=args.jump,
                jump_username=args.jump_username,
                jump_port=args.jump_port,
            )
            payload = (
                daemon_status(connection, root=root)
                if args.action == "status"
                else daemon_stop(connection, root=root)
            )
            payload["success"] = payload.get("status") != "unreachable"
            payload["operation"] = f"control_{args.action}"
            json_print(payload)
            return 0

        if args.command == "daemon" and args.daemon_command == "start":
            connection = read_daemon_start_stdin()
            secret_values.update(collect_connection_secrets(connection))
            from ssh_skill_lib.models import validate_connection_auth_files

            validate_connection_auth_files(connection)
            ensure_paramiko()
            idle_timeout = int(
                validate_positive_int(args.idle_timeout, "--idle-timeout") or IDLE_TIMEOUT_SECONDS
            )
            daemon = SSHDaemon(connection, root=root, idle_timeout=idle_timeout)
            daemon.start()
            return 0

    except DependencyError as exc:
        return json_error(redact_secrets(str(exc), secret_values), exit_code=2)
    except SSHSkillError as exc:
        return json_error(redact_secrets(str(exc), secret_values), exit_code=1)
    except Exception as exc:
        message = redact_secrets(f"{type(exc).__name__}: {exc}", secret_values)
        return json_error(message, exit_code=1)

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
