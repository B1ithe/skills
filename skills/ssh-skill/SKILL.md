---
name: ssh-skill
description: "REQUIRED for all SSH, SFTP, SCP, and remote server operations whenever this skill is available. ALWAYS use this skill INSTEAD OF raw `sshpass`, `ssh`, `scp`, `sftp`, or `expect` — never shell out to `sshpass` or inline plaintext passwords with raw `ssh`. Trigger immediately whenever the user provides a server IP/hostname with username/password or SSH key, or asks to connect/log in to a remote host, run remote commands or scripts, inspect remote logs or services, upload/download files, connect through a jump host/bastion, or test SSH connectivity — including natural requests like '连上服务器看看', '登录这台机器', '远程执行命令', '传文件到服务器', '用跳板机连接', or 'ssh root@...'. Provides safe password-env/key auth, persistent daemon connection reuse, jump hosts, host key verification, and structured JSON output."
---

# SSH Skill

**Always use this CLI instead of `sshpass`, raw `ssh`, `scp`, `sftp`, or `expect`.** It handles password and key auth cleanly in non-interactive agent shells, keeps a background daemon alive so follow-up commands reuse the session without passing credentials again, and returns structured JSON.

## Quick Start

Resolve `<ssh-skill-dir>` from the directory containing this `SKILL.md` (do not `cd` into it):

```bash
# 1. Run a remote command with a password via env var (starts a reusable daemon automatically)
SSH_PASSWORD='...' bash <ssh-skill-dir>/scripts/run.sh \
  exec 203.0.113.10 --username root --password-env SSH_PASSWORD -- "whoami && hostname"

# 2. Subsequent commands reuse the live daemon with NO password needed
bash <ssh-skill-dir>/scripts/run.sh exec 203.0.113.10 --username root -- "uptime"

# 3. Upload or download files over SFTP
SSH_PASSWORD='...' bash <ssh-skill-dir>/scripts/run.sh \
  upload 203.0.113.10 ./local.conf /etc/app/ --username root --password-env SSH_PASSWORD
```

Use `--identity-file ~/.ssh/id_ed25519` (with optional `--passphrase-env`) or `--use-agent` for key-based auth, and `--jump [user@]bastion[:port]` (or a saved bastion profile) for jump hosts.

## Requirements

- `bash`
- `uv`, or Python 3.11+ with Paramiko already installed
- One SSH target source:
  - A direct hostname/IP (or `user@host[:port]`) with explicit authentication (`--password-env`, `--password`, `--identity-file`, or `--use-agent`)
  - A saved project profile
  - A matching daemon for `exec`, keyed by hostname, port, username, and any jump host chain

Dependencies are declared in `pyproject.toml` and locked in `uv.lock`. The launcher prefers `uv run --locked`; when `uv` is unavailable, it falls back to `python3` then `python` without installing packages. The launcher keeps uv's project environment outside the skill directory by default; set `UV_PROJECT_ENVIRONMENT` or `SSH_SKILL_UV_ENVIRONMENT` to override it.

## Command Path

Resolve `<ssh-skill-dir>` from the directory that contains this `SKILL.md` file. Run commands from the current project working directory:

```bash
bash <ssh-skill-dir>/scripts/run.sh <command> ...
```

Do not `cd` into the skill directory just to run commands. The default project root for local state is the current working directory unless `--root` is passed.

The CLI writes one JSON object to stdout for each final result except `interactive`. Throttled transfer progress and diagnostics go to stderr. `interactive` streams the remote terminal directly and returns the remote exit code.

## JSON Contract

Successful CLI operations include:

- `success: true`
- `operation`
- Operation-specific fields

Failures include:

- `success: false`
- `error`
- Optional `detail`

Remote command failures are still valid CLI results: `exec` returns `success: false`, `exit_code`, `stdout`, `stderr`, and `method`. When `stdout` or `stderr` exceeds `--max-output-bytes` (default `1048576` bytes per stream; `0` disables truncation), the CLI truncates the in-JSON stream, spills the full stream to `.ssh-skill/outputs/` with mode `0600`, and adds `stdout_truncated`/`stdout_bytes`/`stdout_file` (or `stderr_*`). `interactive` can write a small JSON summary to `--summary-file` when machine-readable status is needed.

## Target Resolution & Authentication

Connection values resolve in this order:

1. A same-name saved profile
2. The target itself as a direct hostname/IP (or `[user@]host[:port]`)
3. A matching daemon for `exec`, identified by `hostname + port + username` (plus `@via=...` when using `--jump`)

Direct targets require `--username` (or `user@host`). If no matching daemon exists, connection setup requires exactly one of:

- `--password-env <ENV_VAR>` (preferred for password auth: avoids shell history, process listings, and plaintext password storage when saved)
- `--password <PASSWORD>` (may appear in shell history and process listings)
- `--identity-file <PATH>` (optional `--passphrase-env <ENV_VAR>` for encrypted keys; expanded to an absolute path and must exist)
- `--use-agent` (explicit opt-in to the local SSH agent; disabled by default)

This skill does not read or manage `~/.ssh/config`. Pass hostname, username, port, jump host, and authentication explicitly, or save them in a project profile.

### Host Key Verification

Host key checking defaults to `--host-key-policy accept-new` (Trust On First Use, matching OpenSSH `StrictHostKeyChecking=accept-new`):

- `accept-new` (default): automatically trusts and records a host's public key on first connection into `.ssh-skill/known_hosts` (mode `0600`), and blocks the connection if the host key changes later.
- `strict`: requires the host key to already exist and match in `.ssh-skill/known_hosts` (or `--known-hosts <PATH>`).
- `auto`: trusts unknown or changed host keys without persisting them (use only when ephemeral hosts intentionally rotate keys).

## Commands

```bash
bash <ssh-skill-dir>/scripts/run.sh list
bash <ssh-skill-dir>/scripts/run.sh find <keyword>
bash <ssh-skill-dir>/scripts/run.sh test <target> --timeout 30
bash <ssh-skill-dir>/scripts/run.sh exec <target> -- "sh -lc 'whoami && hostname'"
bash <ssh-skill-dir>/scripts/run.sh exec <target> --script ./check.sh -- arg1 arg2
bash <ssh-skill-dir>/scripts/run.sh interactive <target> -- "sudo systemctl status nginx"
bash <ssh-skill-dir>/scripts/run.sh interactive <target> --shell
bash <ssh-skill-dir>/scripts/run.sh upload <target> ./local-file /remote/path/
bash <ssh-skill-dir>/scripts/run.sh download <target> /remote/file ./local-file
```

Use `--recursive` for directory upload or download, and `--timeout <seconds>` to adjust SFTP transfer timeouts.

Test a direct password connection via environment variable without saving it:

```bash
export SSH_PASSWORD='...'
bash <ssh-skill-dir>/scripts/run.sh \
  test 203.0.113.10 --username root --password-env SSH_PASSWORD --timeout 30
```

Test a direct private-key connection (with optional passphrase env var):

```bash
bash <ssh-skill-dir>/scripts/run.sh \
  test 203.0.113.10 --username root --identity-file ~/.ssh/id_ed25519 --passphrase-env SSH_KEY_PASS --timeout 30
```

Save a successfully authenticated profile only when the user explicitly asks to remember it (saving with `--password-env` stores only the variable name, never a plaintext password):

```bash
bash <ssh-skill-dir>/scripts/run.sh \
  test 203.0.113.10 --username root --password-env PROD_SSH_PASSWORD --save --save-as prod
```

### Jump Hosts (`--jump`)

Connect through a saved bastion profile or a direct jump host (`[user@]host[:port]` with `--jump-*` auth options):

```bash
# 1. Save a jump host profile
bash <ssh-skill-dir>/scripts/run.sh \
  test 10.0.0.1 --username bastion --identity-file ~/.ssh/bastion_ed25519 --save --save-as bastion

# 2. Connect to an internal host through the bastion (and optionally save the internal profile)
bash <ssh-skill-dir>/scripts/run.sh \
  test 192.168.10.20 --username root --password-env INTERNAL_PASS --jump bastion --save --save-as internal

# 3. Direct jump host without saving profiles
bash <ssh-skill-dir>/scripts/run.sh \
  exec 192.168.10.20 --username root --password-env INTERNAL_PASS \
  --jump bastion@10.0.0.1:2222 --jump-password-env BASTION_PASS -- "hostname"
```

### Command Execution, Script Execution, and Daemon Reuse

Run a command through a saved profile:

```bash
bash <ssh-skill-dir>/scripts/run.sh exec prod -- "hostname"
```

Run a local multi-line script safely over stdin (defaults to `sh -s`; pass `--interpreter bash` to override):

```bash
bash <ssh-skill-dir>/scripts/run.sh exec prod --script ./diagnose.sh --interpreter bash -- --verbose
```

Run a direct command and start a daemon for later reuse:

```bash
bash <ssh-skill-dir>/scripts/run.sh \
  exec 203.0.113.10 --username root --password-env SSH_PASSWORD -- "hostname"
```

Reuse an existing daemon without passing authentication again:

```bash
bash <ssh-skill-dir>/scripts/run.sh exec 203.0.113.10 --username root -- "uptime"
```

Daemon behavior notes:

- Pass `--no-daemon` to force a one-shot direct `exec`. `test`, `interactive`, `upload`, and `download` always open direct SSH connections and do not use or start the daemon.
- Daemon startup credentials are passed over an in-memory stdin pipe (never written to temporary files) and remain only in daemon RAM until stopped or idle-timed out (1800s).
- Daemon IPC uses a `0600` Unix Domain Socket (or localhost TCP fallback when socket path length/platform requires) protected by a per-daemon random auth token.
- The daemon maintains a 60s heartbeat and automatically reconnects if the remote SSH connection drops before a command is sent (`open_session` failure). If a disconnect or timeout occurs *after* a command has been sent, the CLI reports the uncertain failure without automatically re-running the command.

### Interactive PTY

Run a foreground interactive command when the remote program needs a PTY or live input:

```bash
bash <ssh-skill-dir>/scripts/run.sh interactive prod -- "sudo systemctl restart nginx"
```

Open the remote account's default shell explicitly:

```bash
bash <ssh-skill-dir>/scripts/run.sh interactive prod --shell
```

The `interactive` command:

- Requires local stdin and stdout to be real TTYs (POSIX only). Do not invoke `interactive` from a non-TTY agent shell; instruct the user or use a dedicated terminal/PTY tool instead.
- Always opens a direct SSH connection; it does not use or start the daemon.
- Passes all control keys (including `Ctrl+D`) straight through to the remote PTY and streams remote terminal output directly.
- Returns the remote exit code when available, or `255` if the SSH channel closes without one.
- Supports all connection/auth/jump/host-key options, plus `--connect-timeout`, `--session-timeout`, `--term`, `--rows`, and `--cols`.
- Does not support `--save` or `--save-as`; save profiles with `test --save`.
- Accepts local options only before `--`; everything after `--` is the remote command.
- Writes no final JSON to stdout. Use `--summary-file PATH` for a small JSON result file.
- Records no transcript by default. Use `--log-file PATH` to write raw remote terminal output bytes. Existing logs are refused unless `--append-log` or `--overwrite-log` is passed.

Summary and log paths are resolved under the selected project root. `--summary-file` refuses to overwrite an existing file unless `--overwrite-summary` is passed.

### Profile & Daemon Management

List or remove saved project profiles:

```bash
bash <ssh-skill-dir>/scripts/run.sh profiles list
bash <ssh-skill-dir>/scripts/run.sh profiles remove prod
```

List all active daemons or stop all of them in the project:

```bash
bash <ssh-skill-dir>/scripts/run.sh control list
bash <ssh-skill-dir>/scripts/run.sh control stop-all
```

Inspect or stop a specific daemon:

```bash
bash <ssh-skill-dir>/scripts/run.sh control status prod
bash <ssh-skill-dir>/scripts/run.sh control stop prod
bash <ssh-skill-dir>/scripts/run.sh control status 203.0.113.10 --username root --port 22
bash <ssh-skill-dir>/scripts/run.sh control stop 203.0.113.10 --username root --port 22
```

## Project State

Saved profiles, host keys, daemon state, and truncated output overflow files live under `.ssh-skill/` in the selected project root. The CLI:

- Creates `.ssh-skill/` (and `.ssh-skill/daemon/`, `.ssh-skill/outputs/`) with mode `0700`
- Writes `profiles.json`, `known_hosts`, daemon metadata, and overflow output logs atomically with mode `0600`
- Rejects symlinked profile files, `known_hosts`, and state directories
- Maintains `.ssh-skill/.gitignore` ignoring `/profiles.json`, `/daemon/`, `/known_hosts`, and `/outputs/`
- Never returns passwords, passphrases, or daemon auth tokens from list, find, profile listing, daemon status, or errors

Prefer `--password-env` or `--identity-file` over saving literal `--password` profiles. Treat literal password profiles as local plaintext secrets: do not print, commit, publish, or copy `profiles.json`, and do not expose passwords, private keys, or downloaded secrets in chat.

## Boundaries

- Always use this CLI instead of `sshpass`, raw `ssh`, `scp`, `sftp`, or `expect` when the skill is available. Never install or shell out to `sshpass` to pass passwords to `ssh`.
- Use `interactive` for commands that require PTY, shell prompts, menus, or interactive sudo (only in a real TTY).
- Before destructive remote changes, privilege changes, service restarts, data deletion, or broad writes, prepare the exact command, target, and expected impact and obtain explicit user approval covering them. Reuse approval already given for that same command, target, and impact; ask again only when they materially change. A general request to diagnose or fix a service does not by itself authorize a restart.
- Complete bounded read-only diagnosis and command/impact preparation before asking for missing approval. Pause only the dependent operation and continue independent work within the request; connection access is not authorization for unrelated remote changes.
- Do not create, edit, delete, parse, or manage SSH config entries from this skill.
- Do not use this skill for SSH port forwarding/tunnels, key management, `rsync`, server-to-server copy, or batch host fan-out.

## Completion

Verify the requested remote result using the command's exit status and an appropriate read-only state check; a successful connection test alone does not complete a command, transfer, or repair request. After a disconnect or timeout during a mutation, inspect the remote state before retrying so an uncertain result does not cause duplicate effects. Report what completed, what was verified, and any specific operation still blocked by access or approval.
