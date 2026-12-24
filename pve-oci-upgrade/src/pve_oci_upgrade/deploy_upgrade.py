"""Upgrade existing container deployment."""

import json
from pathlib import Path

from .client import PVEClient
from .config import DeployConfig
from .environment import RAW_KEYS
from .health import wait_until_healthy


def deploy_upgrade(client: PVEClient, cfg: DeployConfig, ostemplate: str):
    """Upgrade an existing container to a new OCI image."""
    print(f"\n[2] Container {cfg.vmid} exists — upgrading ...")
    Upgrade(client, cfg, ostemplate).run()
    print(f"\nDone. Container {cfg.vmid} upgraded to {cfg.image}")


class Upgrade:
    """One upgrade of an existing container. A rollback works the same way, see rollback.py.

    The rule it follows: a failed upgrade leaves the old version running.

    1. Back up while the old container is still running. This is the slow step,
       and if it fails nothing has been touched yet.
    2. Replace the container. If anything fails from here on, put the old one
       back: start it again, or restore it from the backup once it was removed.
    3. Delete the backup only after the new container has proven to work.
    """

    def __init__(self, client: PVEClient, cfg: DeployConfig, ostemplate: str):
        self.client = client
        self.cfg = cfg
        self.ostemplate = ostemplate
        self.config = client.get_config()
        self.firewall = client.get_firewall()
        self.was_running = client.is_running()
        self.ips = client.get_ips() if cfg.keep_ip and self.was_running else {}
        self.start_new = self.was_running
        self.backup_volid: str | None = None
        self.old_container_removed = False
        self.new_container_requested = False

    def run(self):
        if self.config.get("lock"):
            raise RuntimeError(
                f"Container {self.cfg.vmid} is locked ({self.config['lock']}), another task is "
                f"using it. Nothing was changed.")
        if self.cfg.backup_config:
            self._save_config()

        self._back_up()
        try:
            self._replace()
        except BaseException as error:  # also Ctrl-C and SIGTERM: never leave it half done
            print(f"\n  ERROR: {error or type(error).__name__}")
            self._recover()
            raise
        self._clean_up()

    def _save_config(self):
        path = Path(f"pve-ct-{self.cfg.vmid}-config-backup.json")
        path.touch(mode=0o600)
        path.chmod(0o600)  # it contains the container's environment, secrets included
        path.write_text(json.dumps(self.config, indent=2))
        print(f"  Config backed up to {path}")

    def _back_up(self):
        print(f"\n[3] Creating backup (the container keeps its current state until this is done) ...")
        storage = self.cfg.backup_storage or self.cfg.storage
        upid = self.client.vzdump_backup(storage=storage, mode=self.cfg.backup_mode)
        try:
            self.client.wait_for_task(upid, label="Backup", timeout=self.cfg.backup_timeout)
        except BaseException:  # also Ctrl-C and SIGTERM
            if self.client.unfinished_task:
                print("  Stopping here. Proxmox finishes the backup by itself; the container is "
                      "locked until then.")
            raise
        self.backup_volid = self.client.backup_from_task(upid, storage)
        if not self.backup_volid:
            raise RuntimeError(
                "The backup finished but could not be found on the storage. "
                "Not going on without it; nothing was changed.")
        print(f"  Backup saved: {self.backup_volid}")

    def _replace(self):
        client, cfg = self.client, self.cfg

        print(f"\n[4] Replacing the container ...")
        if self.was_running:
            client.stop()
        # Read again: somebody may have changed something while the backup was running.
        self.config = client.get_config()
        self.firewall = client.get_firewall()
        self.old_container_removed = True  # from the request on: it may be half gone
        client.wait_for_task(client.destroy(purge=cfg.purge_on_upgrade), label="Destroy")
        self.new_container_requested = True
        self._create()
        client.apply_firewall(self.firewall)
        client.warn_if_dhcp_sets_dns()

        if self.start_new:
            print(f"\n[5] Starting the container ...")
            client.wait_for_task(client.start(), label="Start")
            wait_until_healthy(client, cfg)

    def _create(self):
        """Create the new container, with its environment."""
        config = self.client.config_for_upgrade(self.config, self.ips)
        self.client.wait_for_task(self.client.create(self.ostemplate, config), label="Create")
        self.client.apply_env(self.config)

    def _recover(self):
        """Put the old container back into the state it was in before."""
        client, cfg = self.client, self.cfg
        try:
            client.wait_for_unfinished_task(timeout=cfg.backup_timeout)
            if self.old_container_removed:
                print(f"  Restoring container {cfg.vmid} from {self.backup_volid} ...")
                if self.new_container_requested and client.container_exists():
                    # Removed first: its firewall must not stay behind, and Proxmox refuses
                    # to restore a backup over a container other than the one it is from.
                    if client.is_running():
                        client.stop(label="Stop (failed version)")
                    client.wait_for_task(client.destroy(), label="Destroy (failed version)")
                upid = client.restore_backup(self.backup_volid, storage=self._rootfs_storage())
                client.wait_for_task(upid, label="Restore", timeout=cfg.backup_timeout)
                client.reapply_post_create_config(self.config)
                self._report_lost_options()
            if self.was_running and not client.is_running():
                client.wait_for_task(client.start(), label="Start (as before)")
            print(f"  Container {cfg.vmid} is back as it was. Its backup is kept: {self.backup_volid}")
        except BaseException as error:
            print(f"\n  RECOVERY FAILED: {error or type(error).__name__}")
            print(f"  Container {cfg.vmid} needs attention. Its backup is kept: {self.backup_volid}")
            print(f"  To restore it by hand, run on node '{client.node}':")
            print(f"    pct restore {cfg.vmid} {self.backup_volid} "
                  f"--storage {self._rootfs_storage()} --force --start")
            if not isinstance(error, Exception):
                raise  # cancelled: stop here instead of going on to the next container

    def _report_lost_options(self):
        """Proxmox only lets root@pam itself restore raw lxc.* options, not an API token."""
        restored = self.client.get_config().get("lxc", [])
        lost = [f"{key}: {value}" for key, value in self.config.get("lxc", [])
                if [key, value] not in restored and key not in RAW_KEYS]
        if lost:
            print("  NOTE: Proxmox could not restore these options. The next upgrade sets them again.")
            print(f"  If the container needs them, add them to /etc/pve/lxc/{self.cfg.vmid}.conf "
                  f"and restart it:")
            for line in lost:
                print(f"    {line}")

    def _rootfs_storage(self) -> str:
        return self.config["rootfs"].split(":")[0]

    def _clean_up(self):
        print(f"\n[6] Cleaning up ...")
        if not self.cfg.purge_on_upgrade:
            self.client.cleanup_old_rootfs(self.config)
        if self.start_new:
            self.client.delete_backup(self.backup_volid)
        else:
            reason = "you used --no-start" if self.was_running else "it was stopped before"
            print(f"  NOTE: container {self.cfg.vmid} was not started, because {reason}. This version has")
            print(f"  not been tried yet, so the backup of the one before is kept: {self.backup_volid}")
