# Deploy & upgrade OCI-based LXC containers on Proxmox

Deploy & upgrade OCI-based LXC containers on Proxmox VE 9.1+, no Docker needed.

Two ways to deploy:
- **YAML file** (recommended) — declare all containers in one file, deploy with `pve-oci apply`
- **CLI flags** — deploy a single container with `pve-oci deploy`

## Install

```bash
pip install -e .
```

This installs the `pve-oci` command globally. You can also run it directly with `python pve_oci_upgrade.py`.

## Setup

Create an API token in Proxmox: Datacenter → Permissions → API Tokens.
The token needs `VM.Allocate`, `VM.Audit`, `Datastore.AllocateTemplate`, `Datastore.Allocate` privileges,
plus `Sys.Audit` and `Sys.Modify` on `/` (required for pulling OCI images and vzdump backups).

## Authentication

Auth is resolved in this order (first wins): CLI flags → environment variables → credentials file.

### Credentials file (recommended)

```bash
pve-oci init
pve-oci init --profile staging   # named profile
```

This creates an INI-style file at `~/.pve/credentials`:

```ini
[default]
host = 192.168.1.10
token_id = user@pam!mytoken
token_secret = xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
node = mynode          # optional
verify_ssl = false     # optional

[staging]
host = 10.0.0.5
token_id = admin@pam!ci
token_secret = yyyyyyyy-yyyy-yyyy-yyyy-yyyyyyyyyyyy
```

Use `--profile staging` on any command to select a non-default profile.

### Environment variables

```bash
export PVE_HOST=192.168.1.10
export PVE_TOKEN_ID=user@pam!mytoken
export PVE_TOKEN_SECRET=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
```

These override values from the credentials file.

## YAML Deployment (recommended)

Define your containers in a YAML file, similar to docker-compose:

```yaml
# containers.yml
defaults:
  storage: local
  rootfs_storage: local-lvm
  memory: 512

containers:
  - vmid: 100
    image: docker.io/library/nginx:latest
    hostname: web1
    memory: 1024
    cores: 2
    net:
      - name=eth0,bridge=vmbr0,ip=dhcp
    mp:
      - /mnt/data/web1,mp=/var/www/html
    environment:
      NGINX_HOST: example.com

  - vmid: 101
    image: docker.io/library/redis:7
    hostname: cache1
    net:
      - name=eth0,bridge=vmbr0,ip=dhcp
```

### Apply (deploy/upgrade)

```bash
pve-oci apply containers.yml
```

Creates containers that don't exist, upgrades those that do.

### Validate

```bash
pve-oci validate containers.yml
```

Check YAML syntax and schema without deploying.

### Destroy all

```bash
pve-oci destroy -f containers.yml --purge
```

### YAML reference

| Field | Default | Description |
|-------|---------|-------------|
| `vmid` | required | Container VMID |
| `image` | required | OCI image reference |
| `hostname` | — | Container hostname |
| `memory` | 512 | Memory in MB |
| `swap` | 256 | Swap in MB |
| `cores` | 1 | CPU cores |
| `rootfs_size` | 8 | Root disk size in GB |
| `storage` | — | Template storage |
| `rootfs_storage` | — | Container rootfs storage |
| `net` | — | List of network configs |
| `mp` | — | List of mount points |
| `privileged` | false | Run as privileged container |
| `purge_on_upgrade` | false | Purge volumes on upgrade |
| `backup_mode` | snapshot | Pre-upgrade backup: `snapshot` (keeps running) or `stop` |
| `health_check` | — | URL that must answer after an upgrade |
| `health_timeout` | 300 | Seconds to wait for `health_check` |
| `environment` | — | Key-value environment variables |

Top-level `defaults` section applies to all containers unless overridden.
Optional `auth` section can set `profile`, `host`, and `node`.

See `examples/containers.yml` for a full example.

## CLI Usage (single container)


### First deploy (creates the container)

```bash
pve-oci deploy \
    --vmid 100 \
    --image docker.io/library/nginx:1.0 \
    --hostname my-nginx \
    --memory 512 \
    --cores 2 \
    --net0 "name=eth0,bridge=vmbr0,ip=dhcp" \
    --mp0 "/mnt/data,mp=/app/data"
```

### Upgrade to a new version (same command)

```bash
pve-oci deploy \
    --vmid 100 \
    --image docker.io/library/nginx:2.0
```

On upgrade, the tool:
1. Saves the existing config to `pve-ct-<vmid>-config-backup.json`
2. Creates a vzdump backup **while the old version is still running**
3. Stops and removes the old container
4. Recreates it with the new image and the saved config, environment included
5. Starts it, and checks that it stays up and passes the health check, if there is one
6. Deletes the backup

**A failed upgrade leaves the old version running.** If the backup fails or takes too long,
nothing has been touched; a slow backup is left to finish by itself. If a later step fails, or
the job is cancelled, the old container is started again or restored from the backup, and the
command exits with an error. The backup is kept, and if the restore fails too, the tool prints
the command to restore it by hand.

A container that was stopped before the upgrade is left stopped. The new version has not been
tried in that case, so its backup is kept.

Expect a pause of a few seconds while the backup takes its snapshot, and then a downtime of
under a minute, or about two minutes if the old version has to be restored. That is for a small
container; it depends on your storage.

Proxmox limits what an API token may restore:

- Containers with **bind mounts** can't be restored by the tool. It prints the command to run as root.
- Raw `lxc.*` options (`lxc.init.cwd`, `lxc.signal.halt`) are dropped. The tool lists them, so you
  can add them back if the old version needs them. The next successful upgrade sets them again.

### Health check

By default a container counts as working if it is still running 10 seconds after its start. Give
the tool a URL to check the application itself:

```yaml
containers:
  - vmid: 100
    image: docker.io/library/nginx:latest
    health_check: http://web1.lan/
    health_timeout: 120
```

If the URL doesn't answer with a 2xx or 3xx status in time, the old version is restored. Allow
enough time for a slow first start, and keep in mind that the restore covers the container only:
an external database that the new version has already migrated stays migrated.

### Backup mode

`backup_mode: snapshot` (default) backs up without stopping the container. Changes made to the
root disk after the snapshot are lost if the old version has to be restored. If the container
keeps data on its root disk, `backup_mode: stop` shuts it down for the backup, at the cost of a
longer downtime.

### Upgrade with full purge

For OCI containers where the rootfs is disposable, use `--purge-on-upgrade`
to let Proxmox clean up all PVE-managed volumes, replication jobs, and firewall
references during the destroy step. Bind mounts (host paths) are not affected.

```bash
pve-oci deploy \
    --vmid 100 \
    --image docker.io/library/nginx:2.0 \
    --purge-on-upgrade
```

Without `--purge-on-upgrade`, only the old rootfs volume is cleaned up after
a successful upgrade.

### Rollback

Every upgrade saves a config backup as `pve-ct-<vmid>-config-backup.json`.

```bash
pve-oci rollback \
    --vmid 100 \
    --backup-file pve-ct-100-config-backup.json \
    --template local:vztmpl/nginx-1.0.tar.zst
```

Use `--no-start` to restore the container without starting it:

```bash
pve-oci rollback \
    --vmid 100 \
    --backup-file pve-ct-100-config-backup.json \
    --template local:vztmpl/nginx-1.0.tar.zst \
    --no-start
```

### Destroy

```bash
pve-oci destroy --vmid 100 --purge
```

If destroy fails due to missing volumes (e.g. orphaned RBD references),
the tool prints the `rm /etc/pve/lxc/<vmid>.conf` command to run on the node.

## Deploy options

| Flag | Default | Description |
|------|---------|-------------|
| `--storage` | interactive | Storage for OCI image / templates / vzdump backups |
| `--rootfs-storage` | interactive | Storage for container rootfs |
| `--hostname` | image name | Container hostname |
| `--memory` | 512 | Memory in MB |
| `--swap` | 256 | Swap in MB |
| `--cores` | 1 | CPU cores |
| `--rootfs-size` | 8 | Root disk size in GB |
| `--net0` | — | Network config |
| `--mp0..mp2` | — | Mount points for persistent data |
| `--privileged` | false | Run as privileged container |
| `--no-start` | false | Don't auto-start after create |
| `--no-backup` | false | Skip config backup on upgrade |
| `--purge-on-upgrade` | false | Purge all PVE-managed volumes/refs on upgrade destroy |
| `--poll-timeout` | 300 | Seconds to wait for each ordinary step (also on `apply`) |
| `--backup-timeout` | 1800 | Seconds to wait for the backup, or for restoring it (also on `apply`) |
| `--backup-mode` | snapshot | Pre-upgrade backup: `snapshot` (keeps running) or `stop` |
| `--health-check` | — | URL that must answer after an upgrade |
| `--health-timeout` | 300 | Seconds to wait for `--health-check` |
| `--profile` | default | Credentials profile to use |

## Rollback options

| Flag | Default | Description |
|------|---------|-------------|
| `--backup-file` | required | Path to the config backup JSON |
| `--template` | required | Old template volid, e.g. `local:vztmpl/nginx-1.0.tar.zst` |
| `--no-start` | false | Don't start the container after rollback |

## Important

- Always use bind mount points (`--mp0`) for persistent data — the rootfs gets replaced on upgrade.
  Proxmox-managed volumes (e.g. `local-lvm:8`) are destroyed along with the container.
  Only host bind mounts (e.g. `/mnt/data,mp=/app/data`) survive a destroy/recreate cycle.
- The pulled template is deleted after each run. For `rollback`, pull the old image again first.
- Node is auto-detected. Use `--node` to override.
- Template file extension is auto-detected after pull (handles `.tar`, `.tar.zst`, `.tar.gz`).
- Upgrades create a temporary vzdump backup for safe recovery. It's automatically deleted on success.
  The storage's retention setting is not applied to it, so your own backups are never pruned.
- `pve-ct-<vmid>-config-backup.json` contains the container's environment, secrets included. Don't commit it.
