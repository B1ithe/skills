---
name: pve-skill
description: "Operate Proxmox VE (PVE) clusters, nodes, QEMU VMs, LXC containers, snapshots, vzdump backups, QEMU Guest Agent, storage pools, ISO/CT templates, and arbitrary PVE REST API endpoints through a structured JSON CLI backed by proxmoxer. Trigger whenever the user asks to inspect, start, stop, reboot, create, clone, configure, snapshot, back up, or manage Proxmox VE / PVE resources, run commands inside a PVE VM via Guest Agent, upload or download ISOs/CT templates, check PVE tasks/UPIDs, or call PVE APIs — including requests like '看看 PVE 上有哪些虚拟机', '重启 PVE 101', '给这台 VM 打个快照', '用 Guest Agent 看下虚拟机 IP', or '调用 PVE API'."
---

# Proxmox VE (`pve-skill`)

Operate Proxmox VE clusters through the bundled `proxmoxer`-backed CLI with API Token authentication, named multi-cluster profiles, automatic VMID/name target resolution, UPID task tracking, tiered safety confirmation, and structured JSON output.

## Quick Start

Resolve `<pve-skill-dir>` from the directory containing this `SKILL.md` (do not `cd` into it):

```bash
# 1. Save a cluster profile referencing a token secret env var (preferred)
export PVE_HOMELAB_SECRET='xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx'
bash <pve-skill-dir>/scripts/run.sh profile add homelab \
  --host 192.168.1.10 --token-id 'root@pam!agent' \
  --token-secret-env PVE_HOMELAB_SECRET --default

# Or store the secret directly into 0600 ~/.config/pve-skill/profiles.json via stdin
printf '%s' "$PVE_HOMELAB_SECRET" | bash <pve-skill-dir>/scripts/run.sh profile add homelab \
  --host 192.168.1.10 --token-id 'root@pam!agent' --token-secret-stdin --default

# 2. Verify connectivity and inspect the cluster
bash <pve-skill-dir>/scripts/run.sh profile test
bash <pve-skill-dir>/scripts/run.sh guest list
bash <pve-skill-dir>/scripts/run.sh storage list
```

## References

- For common PVE REST paths, QEMU/LXC config keys, and Cloud-Init parameters, read [references/api-cheat-sheet.md](references/api-cheat-sheet.md).
- For creating PVE API Tokens and assigning least-privilege RBAC roles, read [references/permissions.md](references/permissions.md).

## Runtime & Command Path

- Requirements: `bash` + `uv` (or Python 3.11+ with `proxmoxer`, `requests`, and `requests-toolbelt`).
- Launcher: `bash <pve-skill-dir>/scripts/run.sh <domain> <action> ...`
- `run.sh` runs `uv run --project <pve-skill-dir> --locked` using a cached virtual environment (`${XDG_CACHE_HOME:-$HOME/.cache}/pve-skill/venv`, overridable via `PVE_SKILL_UV_ENVIRONMENT` or `UV_PROJECT_ENVIRONMENT`).
- stdout emits exactly one JSON object per invocation (`success: true|false`, `operation`, and structured result/error fields).

## Authentication, Profiles, and TLS

- **API Token only**: PVE authentication uses `user@realm!tokenname` + token secret (`PVEAPIToken`). Password login / ticket sessions are intentionally not supported.
- **Named profiles first**: Profiles live in `${XDG_CONFIG_HOME:-$HOME/.config}/pve-skill/profiles.json` (`0700` dir, `0600` atomic writes, symlinks rejected). Override directory with `--config-dir` or `PVE_SKILL_CONFIG_DIR`.
- **Resolution precedence**: CLI flags (`--host`, `--port`, `--token-id`, `--token-secret-env`, `--verify`, `--ca-cert`, `--insecure`) > environment variables (`PVE_HOST`, `PVE_PORT`, `PVE_TOKEN_ID`, `PVE_TOKEN_SECRET`, `PVE_VERIFY_SSL`, `PVE_CA_CERT`) > explicit `--profile` / `PVE_PROFILE` > `default_profile`.
- **TLS defaults**: Skips TLS verification by default (`verify_ssl=false`) for self-signed Homelab PVE nodes. Pass `--verify` (system CA) or `--ca-cert /path/to/pve-root-ca.pem` (per command or persisted in a profile) to verify certificates.
- **Secret hygiene**: Never print, log, commit, or pass plaintext token secrets as CLI arguments. `profile list`, `profile show`, `profile test`, and errors strictly redact secrets.

## Target Auto-Resolution

Unified guest commands (`guest`, `snapshot`, `backup create`, `agent`) accept `<target>` as either a numeric VMID (e.g. `101`) or a unique guest name (e.g. `ubuntu-dev`):

- When `--node` or `--type` is omitted, the CLI queries `/cluster/resources?type=vm` to resolve `(node, type, vmid)`.
- If multiple guests share a name, the CLI fails safely with `error_type: "ambiguous_target"` and returns the candidate list so you can disambiguate with VMID, `--node`, or `--type`.
- Passing numeric VMID + `--node` + `--type` skips the extra cluster lookup.

## Commands

### Profiles, Cluster, Nodes, and Tasks

```bash
bash <pve-skill-dir>/scripts/run.sh profile list
bash <pve-skill-dir>/scripts/run.sh profile show homelab
bash <pve-skill-dir>/scripts/run.sh profile use homelab
bash <pve-skill-dir>/scripts/run.sh profile test [homelab]
bash <pve-skill-dir>/scripts/run.sh profile remove old-lab --yes

bash <pve-skill-dir>/scripts/run.sh cluster status
bash <pve-skill-dir>/scripts/run.sh cluster resources --type vm
bash <pve-skill-dir>/scripts/run.sh cluster nextid
bash <pve-skill-dir>/scripts/run.sh node list
bash <pve-skill-dir>/scripts/run.sh node status pve1
bash <pve-skill-dir>/scripts/run.sh node services pve1

bash <pve-skill-dir>/scripts/run.sh task list --limit 20 --errors-only
bash <pve-skill-dir>/scripts/run.sh task status "UPID:pve1:..."
bash <pve-skill-dir>/scripts/run.sh task log "UPID:pve1:..." --limit 100
bash <pve-skill-dir>/scripts/run.sh task wait "UPID:pve1:..." --timeout 600
bash <pve-skill-dir>/scripts/run.sh task stop "UPID:pve1:..." --yes
```

### Guest (VM / LXC) Lifecycle, Config, and Creation

```bash
bash <pve-skill-dir>/scripts/run.sh guest list --status running
bash <pve-skill-dir>/scripts/run.sh guest status 101
bash <pve-skill-dir>/scripts/run.sh guest config get ubuntu-dev
bash <pve-skill-dir>/scripts/run.sh guest config set 101 --cores 4 --memory 4096 --param balloon=2048
bash <pve-skill-dir>/scripts/run.sh guest config delete 101 --keys ide2,tags --yes

bash <pve-skill-dir>/scripts/run.sh guest start 101
bash <pve-skill-dir>/scripts/run.sh guest shutdown 101 --shutdown-timeout 90
bash <pve-skill-dir>/scripts/run.sh guest reboot 101
bash <pve-skill-dir>/scripts/run.sh guest suspend 101
bash <pve-skill-dir>/scripts/run.sh guest resume 101
bash <pve-skill-dir>/scripts/run.sh guest stop 101 --yes
bash <pve-skill-dir>/scripts/run.sh guest reset 101 --yes
bash <pve-skill-dir>/scripts/run.sh guest clone 9000 --auto-id --name app-01 --full --wait
bash <pve-skill-dir>/scripts/run.sh guest delete 105 --purge --destroy-unreferenced-disks --yes

bash <pve-skill-dir>/scripts/run.sh vm create --node pve1 --auto-id --name web-01 \
  --cores 2 --memory 2048 --scsihw virtio-scsi-single --net0 virtio,bridge=vmbr0 \
  --disk local-lvm:32 --iso local:iso/ubuntu-24.04.iso --agent enabled=1

bash <pve-skill-dir>/scripts/run.sh lxc create --node pve1 --auto-id --hostname ct-01 \
  --ostemplate local:vztmpl/debian-12-standard.tar.zst --cores 2 --memory 1024 \
  --rootfs local-lvm:8 --net0 name=eth0,bridge=vmbr0,ip=dhcp --unprivileged
```

For advanced PVE keys (Cloud-Init, PCI passthrough, mount points, CPU flags), combine first-class flags with repeatable `--param key=value` or `--json` / `--json-file` (precedence: `--json-file` < `--json` < named flags < `--param`).

### Snapshots & Backups

```bash
bash <pve-skill-dir>/scripts/run.sh snapshot list 101
bash <pve-skill-dir>/scripts/run.sh snapshot create 101 --name pre-upgrade --description "Before apt upgrade"
bash <pve-skill-dir>/scripts/run.sh snapshot rollback 101 --name pre-upgrade --yes
bash <pve-skill-dir>/scripts/run.sh snapshot delete 101 --name pre-upgrade --yes

bash <pve-skill-dir>/scripts/run.sh backup list --vmid 101
bash <pve-skill-dir>/scripts/run.sh backup create 101 --storage local --mode snapshot --compress zstd
bash <pve-skill-dir>/scripts/run.sh backup delete --node pve1 --storage local --volid "local:backup/vzdump-qemu-101-..." --yes
```

### QEMU Guest Agent

```bash
bash <pve-skill-dir>/scripts/run.sh agent ping 101
bash <pve-skill-dir>/scripts/run.sh agent info 101
bash <pve-skill-dir>/scripts/run.sh agent network 101
bash <pve-skill-dir>/scripts/run.sh agent exec 101 -- uname -a
bash <pve-skill-dir>/scripts/run.sh agent exec 101 --no-wait -- sh -lc 'apt-get update'
bash <pve-skill-dir>/scripts/run.sh agent exec-status 101 --pid 1234
```

### QEMU Console Screenshot & Keystrokes (VNC / `sendkey`)

Use when operating a VM without Guest Agent or SSH (BIOS/UEFI, OS ISO installer, Windows setup, boot recovery):

```bash
bash <pve-skill-dir>/scripts/run.sh console screenshot 101 --output ./screen.png
bash <pve-skill-dir>/scripts/run.sh console sendkey 101 down ret
bash <pve-skill-dir>/scripts/run.sh console type 101 --text "ubuntu" --enter
```

> Note: Requires `VM.Console` permission on the API token and the QEMU VM must be running. After `console screenshot`, inspect the saved PNG image to verify the current screen state before sending further keystrokes.

### Storage, ISOs, and Templates

```bash
bash <pve-skill-dir>/scripts/run.sh storage list --content iso
bash <pve-skill-dir>/scripts/run.sh storage content --node pve1 --storage local --content iso
bash <pve-skill-dir>/scripts/run.sh storage download-url --node pve1 --storage local \
  --content iso --url https://example.org/image.iso --filename image.iso
bash <pve-skill-dir>/scripts/run.sh storage upload --node pve1 --storage local \
  --content iso --file ./image.iso
bash <pve-skill-dir>/scripts/run.sh storage delete --node pve1 --storage local \
  --volid "local:iso/image.iso" --yes
```

### Generic Raw API Passthrough

Use `raw` for PVE endpoints without a dedicated subcommand (firewall, SDN, HA, pools, ACLs, replication, cluster options):

```bash
bash <pve-skill-dir>/scripts/run.sh raw GET /cluster/firewall/rules
bash <pve-skill-dir>/scripts/run.sh raw GET /nodes/pve1/network
bash <pve-skill-dir>/scripts/run.sh raw POST /pools --param poolid=dev --param comment="Dev pool" --yes
```

## Async UPID Task Semantics

- **Wait by default** (short operations): `guest start/shutdown/reboot/stop/reset/suspend/resume`, `guest config set/delete`, `guest delete`, `vm create`, `lxc create`, `snapshot create/rollback/delete`, `backup delete`, `storage delete`.
- **Return UPID immediately by default** (long operations): `guest clone`, `backup create`, `storage download-url`, `storage upload`, `raw`.
- Override any task command with `--wait`, `--no-wait`, `--timeout <seconds>`, and `--poll-interval <seconds>`.
- When a waited task fails, the CLI automatically attaches the trailing lines of the PVE task log (`task_log_tail`).
- When a waited task times out (`error_type: "task_timeout"`), the PVE task is still running in the background — inspect it with `task status <upid>` or `task wait <upid>` instead of blindly retrying.

## Safety Guardrails & Boundaries

1. **CLI-enforced `--yes` confirmation** is required for all high-risk/destructive or raw mutating operations:
   - `guest stop`, `guest reset`, `guest shutdown --force-stop`, `guest delete`, `guest config delete`
   - `snapshot rollback`, `snapshot delete`
   - `backup delete`, `storage delete`, `task stop`, `profile remove`
   - `raw POST`, `raw PUT`, `raw DELETE`
2. **Pre-confirmation verification**: Before executing any destructive operation (or destructive `agent exec` command inside a VM), first perform read-only checks (`guest status`, `snapshot list`, `storage content`) to verify exact `vmid`, `name`, `node`, and impact, and obtain explicit user approval covering that target and effect.
3. **Never blindly retry ambiguous mutations**: After a network disconnect or task timeout, inspect `task list` / `guest status` / `storage content` first to reconcile state.
4. **Never expose secrets**: Do not print or log API token secrets, and do not copy `~/.config/pve-skill/profiles.json` into chat or repositories.

## Completion Verification

Verify requested changes using both the task exit status (`task_status == "OK"`) and a follow-up read-only check when appropriate (for example, `guest status` after `start`/`shutdown`, `snapshot list` after creating/deleting a snapshot, or `agent network` after booting a VM). Report the exact profile, node, VMID/name, UPID (if any), and verified post-change state.
