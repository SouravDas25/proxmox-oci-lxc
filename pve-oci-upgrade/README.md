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
Then create a role with the privileges below and give it to the token, on the Proxmox host:

```bash
pveum role add OciDeploy --privs "VM.Allocate VM.Audit VM.Backup VM.PowerMgmt VM.Config.CPU VM.Config.Disk VM.Config.Memory VM.Config.Network VM.Config.Options Datastore.Allocate Datastore.AllocateSpace Datastore.AllocateTemplate SDN.Use Sys.AccessNetwork Sys.Audit"
pveum acl modify / --tokens 'user@pam!mytoken' --roles OciDeploy
```

If the token was created with *Privilege Separation*, its user needs these privileges too.

| Privilege | Needed for |
|-----------|------------|
| `VM.Audit` | Reading containers and their firewall |
| `VM.Config.Options` | Reading and setting environment variables, and the container's notes. `generate` needs it as well: some Proxmox versions refuse to show a container's config without it |
| `VM.Allocate`, `VM.Config.CPU`, `VM.Config.Disk`, `VM.Config.Memory` | Creating, replacing and destroying containers |
| `VM.Config.Network` | Network, hostname and firewall |
| `SDN.Use` | Connecting containers to a bridge such as `vmbr0` |
| `VM.PowerMgmt` | Starting and stopping containers |
| `VM.Backup` | The backup before an upgrade or rollback |
| `Datastore.AllocateSpace` | Container disks and backups |
| `Datastore.AllocateTemplate`, `Datastore.Allocate` | Storing the pulled image, and deleting it afterwards |
| `Sys.AccessNetwork` | Pulling images from a registry |
| `Sys.Audit` | Checking whether the datacenter firewall is on |
| `Sys.Modify` | Only for `privileged: true` |

`generate` alone needs just `VM.Audit` and `VM.Config.Options`. If you grant the `VM.*` privileges
more narrowly than on `/`, use `/vms` or a pool. Proxmox deletes the permissions on a single
container (`/vms/100`) when an upgrade replaces it.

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

Check YAML syntax and schema without deploying. `apply` and `destroy -f` do the same check first, and
stop before anything happens if there is a mistake, such as an unknown key.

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
| `backup_storage` | `storage` | Storage for the backup before an upgrade |
| `net` | — | List of network configs, for a new container. See [Network and DNS server](#network-and-dns-server) |
| `nameserver` | — | DNS server, or several separated by spaces, if the container has none yet |
| `searchdomain` | — | DNS search domain, the same way |
| `keep_ip` | false | On an upgrade, turn the IP from DHCP into a fixed one |
| `mp` | — | List of mount points |
| `privileged` | false | Run as privileged container |
| `purge_on_upgrade` | false | Purge volumes on upgrade |
| `backup_mode` | snapshot | Pre-upgrade backup: `snapshot` (keeps running) or `stop` |
| `health_check` | — | URL that must answer after an upgrade; `localhost` is the container, see [Health check](#health-check) |
| `health_timeout` | 300 | Seconds to wait for `health_check` |
| `environment` | — | Key-value environment variables, see [Environment variables of a container](#environment-variables-of-a-container) |
| `firewall` | — | [Firewall](#firewall) options and rules |

Top-level `defaults` section applies to all containers unless overridden.
Optional `auth` section can set `profile`, `host`, and `node`.

See `examples/containers.yml` for a full example.

### Network and DNS server

```yaml
containers:
  - vmid: 100
    image: docker.io/library/nginx:latest
    net:
      - name=eth0,bridge=vmbr0,ip=dhcp
    nameserver: 192.168.1.53
    searchdomain: home.lan
    keep_ip: true
```

**An upgrade keeps the network and the DNS server that the container has at that moment**, also if
you set them by hand. If the YAML file has another value, the tool says so. To change it, change it on
the container. Only if the container has no `nameserver` or `searchdomain`, it gets the one from the
YAML file. A rollback keeps them as well.

**A DNS server needs a fixed IP.** With `ip=dhcp`, the DHCP client that Proxmox runs for OCI containers
replaces it with the one from your DHCP server. The tool warns about that. There are two ways out:

- `keep_ip: true`. The first deploy gets any IP from DHCP, and the next one makes that IP fixed. The
  DNS server works from then on. Reserve the IP in your DHCP server, or take it out of its range.
  Otherwise another device can get the same one.
- Let your DHCP server hand out the DNS server that you want.

`keep_ip` is for IPv4. It needs a running container, and takes the gateway that the node uses on the
same bridge. If that one doesn't fit, for example in a VLAN, the container stays on DHCP and the tool
says so. Set the fixed IP by hand in that case.

### Firewall

```yaml
containers:
  - vmid: 100
    image: docker.io/library/nginx:latest
    net:
      - name=eth0,bridge=vmbr0,ip=dhcp
    firewall:
      options:
        policy_in: DROP
        dhcp: true
      rules:
        - {type: in, action: ACCEPT, proto: tcp, dport: "80,443"}
        - {type: in, action: ACCEPT, macro: SSH, source: 192.168.1.0/24, comment: LAN only}
        - {type: group, action: my-security-group}
```

The firewall is in place before the container starts for the first time. The names and values are
those of Proxmox:

- **Options:** `enable`, `policy_in`, `policy_out`, `dhcp`, `ndp`, `radv`, `macfilter`, `ipfilter`,
  `log_level_in`, `log_level_out`
- **Rules:** `type` (`in`, `out` or `group`) and `action` are required. Optional: `enable`, `macro`,
  `proto`, `source`, `sport`, `dest`, `dport`, `icmp-type`, `iface`, `log`, `comment`

Good to know:

- **The datacenter firewall has to be on**, under Datacenter → Firewall → Options. It is off in a new
  Proxmox installation, and then no rule has any effect. `apply` warns about it.
- A `firewall` section enables the firewall, and each rule in it, unless it says `enable: false`.
  It also adds `firewall=1` to the container's network interfaces, except those with `firewall=0`.
- Proxmox applies the first rule that matches, from top to bottom.
- On an upgrade, the options and rules in the YAML file replace those of the container. Without a
  `firewall` section, the container keeps the firewall it has.
- Put port ranges in quotes: `dport: "20:21"`. Without them YAML reads some ranges as a single number.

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
4. Recreates it with the new image and the settings it had right before, environment, network and
   firewall included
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
    health_check: http://localhost/
    health_timeout: 120
```

`localhost` in the URL is the container, not the machine that runs the tool: the tool asks Proxmox
for the container's IP address and sends the request there. So the YAML file needs no address, and
DHCP works as well. The tool must be able to reach that address, and the application has to listen on
it, not only on `127.0.0.1` inside the container. Any other URL is requested as it is.

If the URL doesn't answer with a 2xx or 3xx status in time, the old version is restored. Allow
enough time for a slow first start, and keep in mind that the restore covers the container only:
an external database that the new version has already migrated stays migrated.

### Environment variables of a container

A container gets the image's own variables, and those under `environment` in the YAML file, which
win over the image's. **What you change on the container by hand wins over both**, for example under
Options → Environment in the web interface. On an upgrade:

- Variables that you changed or added on the container keep their value. If the YAML file or the new
  image has another one, the tool says so.
- Variables that you removed from the container stay removed.
- All others get the value from the YAML file or the new image. Those of the old image are removed
  if the new one no longer has them.
- Variables that you removed from the YAML file stay on the container. Remove them there as well.

To let a variable that you changed follow the YAML file again, put the value it has on the container
in the YAML file, and upgrade once. From then on, the YAML file is in charge of it.

If a variable must not change with the image, such as the path of a data directory, put it in the
YAML file. The same goes for every other setting that the application needs: what you set by hand is
only on the container and in its backups, so a new container would start without it. Passwords are
better set by hand if others can read the YAML file; keep a copy of them somewhere safe.

`lxc.environment` lines in the container's config file count as set by hand. An API token can't
write them, so they become ordinary variables.

To know what was changed by hand, the tool records in a comment in the container's notes where each
variable came from, with a hash of its value. It is only visible when you edit the notes; leave it
there. If it is missing or doesn't know a variable, because an older version of the tool deployed
the container, the variable is kept. The tool then lists those with another value than the YAML file
or the new image. If you didn't set them yourself, remove them from the container's environment before
the next upgrade.

One change can't be recognized: a variable that you set to the value it already had. It keeps
following the YAML file or the image.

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

The template has to be there already. The tool deletes it after each run, so pull the old image
again first.

A rollback works like an upgrade: it backs up the current version, replaces it with the old one,
and checks that the old one stays up. The environment is restored as it was before that upgrade,
except for variables that you changed by hand since then: those stay as they are now, and so do the
network and the DNS server. **If anything fails, the current version is put back**, within the same
[limits](#upgrade-to-a-new-version-same-command), and the command exits with an error.

The backup goes to the storage of `--template`. If that one can't hold backups, name another with
`--backup-storage`. The backup is deleted once the old version runs, and kept if the container was
not started. If the current version is too broken to be backed up, remove it with
`pve-oci destroy` and run the rollback again; the container's firewall is lost in that case.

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
| `--storage` | interactive | Storage for OCI image / templates |
| `--rootfs-storage` | interactive | Storage for container rootfs |
| `--backup-storage` | same as `--storage` | Storage for the backup before an upgrade |
| `--hostname` | image name | Container hostname |
| `--memory` | 512 | Memory in MB |
| `--swap` | 256 | Swap in MB |
| `--cores` | 1 | CPU cores |
| `--rootfs-size` | 8 | Root disk size in GB |
| `--net0` | — | Network config |
| `--nameserver` | — | DNS server, if the container has none yet |
| `--searchdomain` | — | DNS search domain, if the container has none yet |
| `--keep-ip` | false | On an upgrade, turn the IP from DHCP into a fixed one |
| `--mp0..mp2` | — | Mount points for persistent data |
| `--privileged` | false | Run as privileged container |
| `--no-start` | false | Don't auto-start after create |
| `--no-backup` | false | Skip config backup on upgrade |
| `--purge-on-upgrade` | false | Purge all PVE-managed volumes/refs on upgrade destroy |
| `--poll-timeout` | 300 | Seconds to wait for each ordinary step (also on `apply`) |
| `--backup-timeout` | 1800 | Seconds to wait for the backup, or for restoring it (also on `apply`) |
| `--backup-mode` | snapshot | Pre-upgrade backup: `snapshot` (keeps running) or `stop` |
| `--health-check` | — | URL that must answer after an upgrade; `localhost` is the container |
| `--health-timeout` | 300 | Seconds to wait for `--health-check` |
| `--profile` | default | Credentials profile to use |

## Rollback options

| Flag | Default | Description |
|------|---------|-------------|
| `--backup-file` | required | Path to the config backup JSON |
| `--template` | required | Old template volid, e.g. `local:vztmpl/nginx-1.0.tar.zst` |
| `--no-start` | false | Don't start the container after rollback |
| `--backup-storage` | storage of `--template` | Storage for the backup of the current version |
| `--backup-mode` | snapshot | Backup of the current version: `snapshot` (keeps running) or `stop` |
| `--poll-timeout` | 300 | Seconds to wait for each ordinary step |
| `--backup-timeout` | 1800 | Seconds to wait for the backup, or for restoring it |

## Important

- Always use bind mount points (`--mp0`) for persistent data — the rootfs gets replaced on upgrade.
  Proxmox-managed volumes (e.g. `local-lvm:8`) are destroyed along with the container.
  Only host bind mounts (e.g. `/mnt/data,mp=/app/data`) survive a destroy/recreate cycle.
- The pulled template is deleted after each run. For `rollback`, pull the old image again first.
- Node is auto-detected. Use `--node` to override.
- Template file extension is auto-detected after pull (handles `.tar`, `.tar.zst`, `.tar.gz`).
- Upgrades and rollbacks create a temporary vzdump backup for safe recovery. It's automatically deleted on success.
  The storage's retention setting is not applied to it, so your own backups are never pruned.
- `pve-ct-<vmid>-config-backup.json` contains the container's environment, secrets included. Don't commit it.

## Tests

Every pull request runs `pve-oci` against a real Proxmox VE, which is installed on GitHub's runner
and thrown away afterwards. The tests are in `tests/`; `tests/conftest.py` says what they need.
Never run them against a Proxmox VE that you care about.
