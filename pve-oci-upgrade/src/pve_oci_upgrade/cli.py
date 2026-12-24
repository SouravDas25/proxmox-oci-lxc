"""CLI entry point for pve-oci command."""

import argparse
import os
import signal
import sys

from .apply import apply_manifest, destroy_from_manifest
from .client import connect
from .config import BACKUP_MODES, DeployConfig
from .credentials import load_credentials, init_credentials
from .deploy import deploy
from .destroy import destroy_container
from .generate import generate_yaml, manifest_to_yaml
from .manifest import AuthConfig, DeploymentManifest, load_manifest
from .network import dns_errors
from .rollback import rollback
from .validate import validate_manifest


# -- Arguments shared by several commands -----------------------------------

def _add_auth_args(parser):
    """Auth/connection args. Unset ones fall back as described in _resolve_auth."""
    parser.add_argument("--profile", default=None,
                        help="Credentials profile from ~/.pve/credentials "
                             "(default: auth.profile in the YAML file, or 'default')")
    parser.add_argument("--host", default=None,
                        help="Proxmox host (or PVE_HOST env, YAML auth.host, or ~/.pve/credentials)")
    parser.add_argument("--token-id", default=None,
                        help="API token ID, e.g. user@pam!tokenname (or PVE_TOKEN_ID env)")
    parser.add_argument("--token-secret", default=None,
                        help="API token secret (or PVE_TOKEN_SECRET env)")
    parser.add_argument("--node", default=None,
                        help="Proxmox node (auto-detected if omitted)")
    parser.add_argument("--verify-ssl", action="store_true", default=None,
                        help="Verify SSL certificate")


def _add_backup_mode_arg(parser):
    parser.add_argument("--backup-mode", choices=BACKUP_MODES, default=DeployConfig.backup_mode,
                        help="snapshot: back up while the container runs; stop: shut it down for the "
                             "whole backup (default: %(default)s)")


def _add_timeout_args(parser):
    parser.add_argument("--poll-timeout", type=int, default=DeployConfig.poll_timeout,
                        help="Seconds to wait for each ordinary step (default: %(default)s)")
    parser.add_argument("--backup-timeout", type=int, default=DeployConfig.backup_timeout,
                        help="Seconds to wait for the backup, or for restoring it (default: %(default)s)")


# -- Resolving settings -----------------------------------------------------

def _resolve_auth(args, auth: AuthConfig | None = None) -> dict:
    """Resolve the connection settings as DeployConfig keyword arguments.

    Priority: CLI flag > env var > YAML auth section > credentials file."""
    auth = auth or AuthConfig()
    creds = load_credentials(args.profile or auth.profile or "default")

    host = args.host or os.environ.get("PVE_HOST") or auth.host or creds.get("host")
    token_id = args.token_id or os.environ.get("PVE_TOKEN_ID") or creds.get("token_id")
    token_secret = args.token_secret or os.environ.get("PVE_TOKEN_SECRET") or creds.get("token_secret")
    node = args.node or os.environ.get("PVE_NODE") or auth.node or creds.get("node")

    if not host:
        sys.exit("Error: --host, PVE_HOST env, YAML auth.host, or 'host' in ~/.pve/credentials is required.")
    if not token_id:
        sys.exit("Error: --token-id, PVE_TOKEN_ID env, or 'token_id' in ~/.pve/credentials is required.")
    if not token_secret:
        sys.exit("Error: --token-secret, PVE_TOKEN_SECRET env, or 'token_secret' in ~/.pve/credentials is required.")

    verify_ssl = bool(
        args.verify_ssl
        or os.environ.get("PVE_VERIFY_SSL", "").lower() == "true"
        or creds.get("verify_ssl") == "true"
    )
    return {"host": host, "token_id": token_id, "token_secret": token_secret,
            "node": node or None, "verify_ssl": verify_ssl}


def _load_manifest(path: str) -> DeploymentManifest:
    try:
        return load_manifest(path)
    except FileNotFoundError as e:
        sys.exit(f"Error: {e}")


def _numbered(args, name: str, count: int) -> dict[str, str]:
    """Collect --net0, --net1, ... into {"net0": ..., "net1": ...}."""
    values = {f"{name}{i}": getattr(args, f"{name}{i}") for i in range(count)}
    return {key: value for key, value in values.items() if value}


# -- Commands ---------------------------------------------------------------

def _apply(args):
    manifest = _load_manifest(args.file)
    apply_manifest(manifest, **_resolve_auth(args, manifest.auth),
                   poll_timeout=args.poll_timeout, backup_timeout=args.backup_timeout)


def _validate(args):
    manifest = _load_manifest(args.file)
    errors = validate_manifest(manifest)
    if errors:
        print(f"Invalid: {args.file}\n")
        print("Errors:")
        for e in errors:
            print(f"  - {e}")
        sys.exit(2)
    vmids = ", ".join(str(c.vmid) for c in manifest.containers)
    print(f"Valid: {args.file}")
    print(f"  {len(manifest.containers)} containers defined")
    if vmids:
        print(f"  VMIDs: {vmids}")


def _generate(args):
    auth = _resolve_auth(args)
    node = auth.pop("node")
    manifest = generate_yaml(connect(**auth), node=node, vmids=args.vmid)
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(manifest_to_yaml(manifest))
    print(f"Generated {args.output} with {len(manifest.containers)} container(s).")


def _deploy(args):
    errors = dns_errors(args.nameserver, args.searchdomain)
    if errors:
        sys.exit(f"Error: {'; '.join(errors)}")
    deploy(DeployConfig(
        **_resolve_auth(args),
        vmid=args.vmid,
        image=args.image,
        storage=args.storage,
        rootfs_storage=args.rootfs_storage,
        backup_storage=args.backup_storage,
        backup_config=not args.no_backup,
        poll_timeout=args.poll_timeout,
        backup_timeout=args.backup_timeout,
        backup_mode=args.backup_mode,
        health_check=args.health_check,
        health_timeout=args.health_timeout,
        hostname=args.hostname,
        memory=args.memory,
        swap=args.swap,
        cores=args.cores,
        rootfs_size=args.rootfs_size,
        net=_numbered(args, "net", 2),
        nameserver=args.nameserver,
        searchdomain=args.searchdomain,
        keep_ip=args.keep_ip,
        mp=_numbered(args, "mp", 3),
        start_after_create=not args.no_start,
        unprivileged=not args.privileged,
        purge_on_upgrade=args.purge_on_upgrade,
    ))


def _rollback(args):
    cfg = DeployConfig(
        **_resolve_auth(args),
        vmid=args.vmid,
        image="",
        backup_storage=args.backup_storage,
        poll_timeout=args.poll_timeout,
        backup_timeout=args.backup_timeout,
        backup_mode=args.backup_mode,
    )
    rollback(cfg, args.backup_file, args.template, no_start=args.no_start)


def _destroy(args):
    if args.file and args.vmid:
        sys.exit("Error: -f/--file and --vmid are mutually exclusive.")
    if args.file:
        manifest = _load_manifest(args.file)
        destroy_from_manifest(manifest, **_resolve_auth(args, manifest.auth), purge=args.purge)
    elif args.vmid:
        destroy_container(DeployConfig(**_resolve_auth(args), vmid=args.vmid, image=""), purge=args.purge)
    else:
        sys.exit("Error: either --vmid or -f/--file is required.")


def _init(args):
    init_credentials(args.profile)


# -- Parser -----------------------------------------------------------------

def parse_args():
    p = argparse.ArgumentParser(
        description="Deploy & upgrade OCI-based LXC containers on Proxmox VE 9.1+",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="command", required=True)

    # -- apply subcommand ---------------------------------------------------
    ap = sub.add_parser("apply", help="Deploy/upgrade containers from a YAML file")
    ap.set_defaults(run=_apply)
    ap.add_argument("file", help="Path to YAML configuration file")
    _add_auth_args(ap)
    _add_timeout_args(ap)

    # -- validate subcommand ------------------------------------------------
    vp = sub.add_parser("validate", help="Validate a YAML configuration file")
    vp.set_defaults(run=_validate)
    vp.add_argument("file", help="Path to YAML configuration file")

    # -- generate subcommand ------------------------------------------------
    gp = sub.add_parser("generate", help="Generate YAML from existing Proxmox containers")
    gp.set_defaults(run=_generate)
    gp.add_argument("-o", "--output", default="pve-containers.yml",
                    help="Output file path (default: pve-containers.yml)")
    gp.add_argument("--vmid", type=int, nargs="+", default=None,
                    help="Filter by VMID(s)")
    _add_auth_args(gp)

    # -- deploy subcommand --------------------------------------------------
    dp = sub.add_parser("deploy", help="Create or upgrade a container from an OCI image")
    dp.set_defaults(run=_deploy)
    _add_auth_args(dp)
    dp.add_argument("--vmid", type=int, required=True, help="Container VMID")
    dp.add_argument("--image", required=True,
                    help="OCI image reference, e.g. docker.io/library/nginx:2.0")
    dp.add_argument("--storage", default=None,
                    help="Storage for OCI image / templates (interactive if omitted)")
    dp.add_argument("--rootfs-storage", default=None,
                    help="Storage for container rootfs (interactive if omitted)")
    dp.add_argument("--backup-storage", default=None,
                    help="Storage for the pre-upgrade backup (default: same as --storage)")
    dp.add_argument("--no-backup", action="store_true", help="Skip config backup on upgrade")
    _add_timeout_args(dp)
    _add_backup_mode_arg(dp)
    dp.add_argument("--health-check", default=None, metavar="URL",
                    help="URL that must answer after an upgrade; if it doesn't, the old version is restored. "
                         "localhost is the container")
    dp.add_argument("--health-timeout", type=int, default=DeployConfig.health_timeout,
                    help="Seconds to wait for --health-check (default: %(default)s)")
    dp.add_argument("--nameserver", help="DNS server, unless the container already has one")
    dp.add_argument("--searchdomain", help="DNS search domain, unless the container already has one")
    dp.add_argument("--keep-ip", action="store_true",
                    help="On an upgrade, turn the IP that the container got from DHCP into a fixed one")
    # Create-specific options (only used for fresh deploys)
    dp.add_argument("--hostname", help="Container hostname (defaults to image name)")
    dp.add_argument("--memory", type=int, default=512, help="Memory in MB (default: 512)")
    dp.add_argument("--swap", type=int, default=256, help="Swap in MB (default: 256)")
    dp.add_argument("--cores", type=int, default=1, help="CPU cores (default: 1)")
    dp.add_argument("--rootfs-size", default="8", help="Root disk size in GB (default: 8)")
    dp.add_argument("--net0", help="Network config, e.g. name=eth0,bridge=vmbr0,ip=dhcp")
    dp.add_argument("--net1", help="Second network interface (optional)")
    dp.add_argument("--mp0", help="Mount point 0, e.g. /data,mp=/app/data")
    dp.add_argument("--mp1", help="Mount point 1 (optional)")
    dp.add_argument("--mp2", help="Mount point 2 (optional)")
    dp.add_argument("--privileged", action="store_true",
                    help="Create as privileged container")
    dp.add_argument("--no-start", action="store_true",
                    help="Don't start after fresh create")
    dp.add_argument("--purge-on-upgrade", action="store_true",
                    help="Purge volumes, firewall refs, and replication jobs when destroying "
                         "during upgrade (safe for OCI containers; bind mounts unaffected)")

    # -- rollback subcommand ------------------------------------------------
    rb = sub.add_parser("rollback", help="Rollback a container to a previous config")
    rb.set_defaults(run=_rollback)
    _add_auth_args(rb)
    rb.add_argument("--vmid", type=int, required=True, help="Container VMID")
    rb.add_argument("--backup-file", required=True,
                    help="Path to the config backup JSON")
    rb.add_argument("--template", required=True,
                    help="Old template volid, e.g. local:vztmpl/nginx-1.0.tar.zst")
    rb.add_argument("--no-start", action="store_true",
                    help="Don't start the container after rollback")
    rb.add_argument("--backup-storage", default=None,
                    help="Storage for the backup of the current version (default: the storage of --template)")
    _add_backup_mode_arg(rb)
    _add_timeout_args(rb)

    # -- destroy subcommand -------------------------------------------------
    ds = sub.add_parser("destroy", help="Stop and destroy a container")
    ds.set_defaults(run=_destroy)
    ds.add_argument("-f", "--file", default=None,
                    help="YAML file with containers to destroy (mutually exclusive with --vmid)")
    ds.add_argument("--vmid", type=int, default=None, help="Container VMID")
    ds.add_argument("--purge", action="store_true",
                    help="Also remove replication jobs and firewall refs")
    _add_auth_args(ds)

    # -- init subcommand ----------------------------------------------------
    ip = sub.add_parser("init", help="Create ~/.pve/credentials file interactively")
    ip.set_defaults(run=_init)
    ip.add_argument("--profile", default="default",
                    help="Profile name to create (default: default)")

    return p.parse_args()


def main():
    args = parse_args()
    # A CI job that is cancelled sends SIGTERM. Turn it into an exception, so an
    # upgrade in progress puts the old container back before exiting.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("Terminated"))
    args.run(args)


if __name__ == "__main__":
    main()
