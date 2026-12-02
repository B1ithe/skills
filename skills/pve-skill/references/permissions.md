# Proxmox VE API Token & Least-Privilege RBAC Guide

`pve-skill` authenticates exclusively with **PVE API Tokens** (`user@realm!tokenname` + UUID secret).

## Creating an API Token

### Via Proxmox Web UI

1. Navigate to **Datacenter -> Permissions -> API Tokens -> Add**.
2. Choose **User** (for example `agent@pve` or `root@pam`) and a **Token ID** (for example `pve-skill`).
3. Keep **Privilege Separation** checked (`privsep=1`) for least-privilege tokens so the token only gets permissions explicitly granted to it.
4. Copy the generated secret once (PVE never displays it again).
5. Navigate to **Datacenter -> Permissions -> Add -> API Token Permission** and assign a role on `/` or a scoped path (such as `/vms/101` or `/pool/dev`).

### Via PVE Node Shell (`pveum`)

```bash
# 1. Optional: create a dedicated user
pveum user add agent@pve --comment "Automation agent"

# 2. Create a privilege-separated token (prints the secret once)
pveum user token add agent@pve pve-skill --privsep 1

# 3a. Read-only monitoring / inspection role
pveum aclmod / -token 'agent@pve!pve-skill' -role PVEAuditor

# 3b. Or VM/CT operator role scoped to a resource pool
pveum aclmod /pool/lab -token 'agent@pve!pve-skill' -role PVEVMUser
```

## Common Built-In Roles

| Role | Typical Use Case | Key Capabilities |
|---|---|---|
| `PVEAuditor` | Strictly read-only inspection | Read cluster, node, VM/LXC status/config, storage content, task logs |
| `PVEVMUser` | Daily VM/LXC operations | Power control, console, snapshots, guest agent, backup on permitted VMs |
| `PVEVMAdmin` | Full VM/LXC lifecycle | Create, clone, configure, snapshot, migrate, destroy VMs/CTs |
| `PVEDatastoreUser` / `PVEDatastoreAdmin` | ISO/template & storage ops | Allocate space, upload/download/delete ISO, CT templates, backups |
| `PVESDNUser` | Network bridge/VNet usage (PVE 8.1+/9+) | Required (`SDN.Use`) to create/clone VMs or CTs attached to a bridge/VNet when `privsep=1` |
| `Administrator` | Full cluster admin | All permissions (use sparingly; prefer scoped pools + `privsep=1`) |

## Minimum Permissions by `pve-skill` Feature

- `cluster` / `node` / `task list|status|log` / `guest list|status|config get` / `storage list|content`: `Sys.Audit`, `VM.Audit`, `Datastore.Audit` (all included in `PVEAuditor`).
- `vm create` / `lxc create` / `guest clone` (with network bridge): `VM.Allocate`, `VM.Clone`, `Datastore.AllocateSpace`, plus `SDN.Use` (`PVESDNUser`) on PVE 8.1+/9.x.
- `guest start/shutdown/reboot/stop/reset`: `VM.PowerMgmt`.
- `guest config set/delete`: `VM.Config.*` (CPU, Memory, Disk, Network, Options).
- `snapshot create/rollback/delete`: `VM.Snapshot` (and `VM.Snapshot.Rollback` for rollback).
- `backup create`: `VM.Backup` + `Datastore.AllocateSpace`.
- `agent ping/info/network/exec`: `VM.Monitor` (and `VM.Audit` for status; Guest Agent must also be enabled in VM options and running inside the guest OS).
- `storage download-url` / `upload`: `Datastore.AllocateTemplate`.
- `storage delete` / `backup delete`: `Datastore.Allocate`.
