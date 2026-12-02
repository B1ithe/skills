# Proxmox VE API Cheat Sheet

Quick reference for common PVE REST API paths (for `raw`) and high-frequency QEMU/LXC parameters (for `--param` / `--json`).

## Useful `raw` Endpoints

All paths are relative to `/api2/json` (the CLI accepts both `/nodes/...` and `/api2/json/nodes/...`).

| Domain | Method & Path | Purpose |
|---|---|---|
| Version | `GET /version` | PVE version, release, repoid |
| Cluster options | `GET /cluster/options` | Cluster-wide keyboard, migration, tag style |
| HA status | `GET /cluster/ha/status/current` | HA manager/LRM/service states |
| HA resources | `GET /cluster/ha/resources` | HA-managed VMs/CTs |
| Pools | `GET /pools` / `POST /pools` | List or create resource pools |
| Firewall (cluster) | `GET /cluster/firewall/rules` | Cluster firewall rules |
| Firewall (guest) | `GET /nodes/{node}/{type}/{vmid}/firewall/rules` | Guest-level firewall rules |
| Node network | `GET /nodes/{node}/network` | Bridges (`vmbr0`), VLANs, bonds |
| Node disks | `GET /nodes/{node}/disks/list` | Physical block devices & SMART health |
| Node RRD metrics | `GET /nodes/{node}/rrddata?timeframe=hour` | CPU/RAM/net/disk time-series metrics |
| Guest RRD metrics | `GET /nodes/{node}/{type}/{vmid}/rrddata?timeframe=hour` | Guest CPU/RAM/IO metrics |
| Guest pending config | `GET /nodes/{node}/{type}/{vmid}/pending` | Current vs pending (needs reboot) config |
| SDN zones/vnets | `GET /cluster/sdn/zones`, `GET /cluster/sdn/vnets` | Software-Defined Networking config |
| Replication | `GET /cluster/replication` | ZFS storage replication jobs |
| ACLs | `GET /access/acl` | Effective RBAC permissions |

## Common QEMU VM Parameters (`vm create` / `guest config set`)

| Key | Example Value | Notes |
|---|---|---|
| `cpu` | `host` or `x86-64-v2-AES` | CPU model |
| `cores` / `sockets` | `4` / `1` | vCPU topology |
| `memory` / `balloon` | `4096` / `2048` | RAM in MiB (`balloon=0` disables ballooning) |
| `machine` | `q35` | Machine type (required for PCIe/UEFI modern setups) |
| `bios` | `ovmf` | UEFI firmware (pair with `efidisk0`) |
| `efidisk0` | `local-lvm:1,efitype=4m,pre-enrolled-keys=1` | EFI variables disk |
| `scsihw` | `virtio-scsi-single` | Recommended SCSI controller |
| `scsi0` | `local-lvm:32,discard=on,iothread=1,ssd=1` | Primary disk |
| `ide2` | `local:iso/ubuntu.iso,media=cdrom` | CD-ROM / Cloud-Init drive (`local-lvm:cloudinit`) |
| `net0` | `virtio,bridge=vmbr0,firewall=1,tag=10` | VirtIO NIC with optional VLAN tag |
| `agent` | `enabled=1,fstrim_cloned_disks=1` | Enable QEMU Guest Agent |
| `serial0` / `vga` | `socket` / `serial0` | Serial console (common for cloud images) |
| `onboot` | `1` or `0` | Start automatically on node boot |
| `protection` | `1` or `0` | Prevent accidental deletion |

### Cloud-Init Parameters (QEMU)

| Key | Example Value | Notes |
|---|---|---|
| `ide2` | `local-lvm:cloudinit` | Attach Cloud-Init config drive |
| `ciuser` | `ubuntu` | Default login user |
| `cipassword` | `<secret>` | Prefer SSH keys over plaintext passwords |
| `sshkeys` | URL-encoded public key string | PVE requires URL-encoding for `sshkeys` |
| `ipconfig0` | `ip=dhcp` or `ip=192.168.1.50/24,gw=192.168.1.1` | Static or DHCP IPv4 config |
| `nameserver` | `1.1.1.1 8.8.8.8` | DNS servers |
| `searchdomain` | `lab.local` | DNS search domain |

## Common LXC Parameters (`lxc create` / `guest config set`)

| Key | Example Value | Notes |
|---|---|---|
| `ostemplate` | `local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst` | Required for `lxc create` |
| `rootfs` | `local-lvm:8` | Root disk size in GiB |
| `net0` | `name=eth0,bridge=vmbr0,ip=dhcp,firewall=1` | Container NIC |
| `unprivileged` | `1` | Recommended default for isolation |
| `features` | `nesting=1,keyctl=1` | Common for Docker/systemd inside LXC |
| `mp0` | `/mnt/data,mp=/data` or `local-lvm:50,mp=/data` | Additional mount points |
| `onboot` | `1` or `0` | Start on boot |
