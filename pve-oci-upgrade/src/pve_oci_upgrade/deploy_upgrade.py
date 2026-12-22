"""Upgrade existing container deployment."""

import json
from pathlib import Path

from .client import PVEClient
from .config import DeployConfig
from .health import wait_until_healthy


def deploy_upgrade(client: PVEClient, cfg: DeployConfig, ostemplate: str):
    """Upgrade an existing container to a new OCI image."""
    Upgrade(client, cfg, ostemplate).run()


class Upgrade:
    """One upgrade of an existing container.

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
        self.backup_volid: str | None = None
        self.old_container_removed = False
        self.new_container_requested = False

    def run(self):
        print(f"\n[2] Container {self.cfg.vmid} exists — upgrading ...")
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
            print(f"\n  ERROR during upgrade: {error or type(error).__name__}")
            self._recover()
            raise
        self._clean_up()
        print(f"\nDone. Container {self.cfg.vmid} upgraded to {self.cfg.image}")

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
                print("  Not upgrading. Proxmox finishes the backup by itself; the container is "
                      "locked until then.")
            raise
        self.backup_volid = self.client.backup_from_task(upid, storage)
        if not self.backup_volid:
            raise RuntimeError(
                "The backup finished but could not be found on the storage. "
                "Not upgrading without it; nothing was changed.")
        print(f"  Backup saved: {self.backup_volid}")

    def _replace(self):
        client, cfg = self.client, self.cfg

        print(f"\n[4] Replacing the container with the new image ...")
        if self.was_running:
            client.wait_for_task(client.stop(), label="Stop")
        self.old_container_removed = True  # from the request on: it may be half gone
        client.wait_for_task(client.destroy(purge=cfg.purge_on_upgrade), label="Destroy")
        self.new_container_requested = True
        client.wait_for_task(client.create(self.ostemplate, self.config), label="Create")
        client.reapply_post_create_config(self.config)
        client.apply_env()
        client.apply_firewall(self.firewall)

        if self.was_running:
            print(f"\n[5] Starting the new version ...")
            client.wait_for_task(client.start(), label="Start")
            wait_until_healthy(client, cfg)

    def _recover(self):
        """Put the old container back into the state it was in before the upgrade."""
        client, cfg = self.client, self.cfg
        try:
            client.wait_for_unfinished_task(timeout=cfg.backup_timeout)
            if self.old_container_removed:
                print(f"  Restoring the old container from {self.backup_volid} ...")
                if self.new_container_requested and client.container_exists():
                    # Removed first: its firewall must not stay behind, and Proxmox refuses
                    # to restore a backup over a container other than the one it is from.
                    if client.is_running():
                        client.wait_for_task(client.stop(), label="Stop (new version)")
                    client.wait_for_task(client.destroy(), label="Destroy (new version)")
                upid = client.restore_backup(self.backup_volid, storage=self._rootfs_storage())
                client.wait_for_task(upid, label="Restore", timeout=cfg.backup_timeout)
                client.reapply_post_create_config(self.config)
                self._report_lost_options()
            if self.was_running and not client.is_running():
                client.wait_for_task(client.start(), label="Start (old version)")
            print(f"  The old version is back. Its backup is kept: {self.backup_volid}")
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
                if [key, value] not in restored and not key.startswith("lxc.environment")]
        if lost:
            print("  NOTE: Proxmox could not restore these options. The next upgrade sets them again.")
            print(f"  If the old version needs them, add them to /etc/pve/lxc/{self.cfg.vmid}.conf "
                  f"and restart it:")
            for line in lost:
                print(f"    {line}")

    def _rootfs_storage(self) -> str:
        return self.config["rootfs"].split(":")[0]

    def _clean_up(self):
        print(f"\n[6] Cleaning up ...")
        if not self.cfg.purge_on_upgrade:
            self.client.cleanup_old_rootfs(self.config)
        if self.was_running:
            self.client.delete_backup(self.backup_volid)
        else:
            print(f"  NOTE: container {self.cfg.vmid} was stopped before the upgrade, so it was left stopped")
            print(f"  and the new version has never run. Its backup is kept: {self.backup_volid}")
