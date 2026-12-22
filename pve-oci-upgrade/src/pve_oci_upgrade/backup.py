"""Vzdump backup and restore utilities."""

import re


class BackupMixin:
    """Mixin providing backup-related methods for PVEClient."""

    def vzdump_backup(self, storage: str, mode: str = "snapshot") -> str:
        """Create a vzdump backup of the container. Returns UPID.

        "snapshot" backs up a running container without stopping it; Proxmox
        falls back to a short suspend on storages that have no snapshots.
        """
        print(f"  Backing up container {self.cfg.vmid} to '{storage}' ({mode} mode) ...")
        return self.api.nodes(self.node).vzdump.create(
            vmid=self.cfg.vmid, mode=mode, compress="zstd", storage=storage,
            remove=0)  # or the storage's retention would delete the user's own backups

    def backup_from_task(self, upid: str, storage: str) -> str | None:
        """Return the volid of the backup that a finished vzdump task created.

        Taken from the task's own log: the newest backup of the container could
        be another one, such as last night's scheduled backup.
        """
        log = self.api.nodes(self.node).tasks(upid).log.get(limit=1000)
        for line in log:
            # A file path, or "ct/<vmid>/<time>" on a Proxmox Backup Server
            match = re.search(r"creating .*archive '([^']+)'", line.get("t", ""))
            if match:
                backups = self.api.nodes(self.node).storage(storage).content.get(
                    content="backup", vmid=self.cfg.vmid)
                for volid in (b.get("volid", "") for b in backups):
                    if f"/{match.group(1)}".endswith("/" + volid.partition(":backup/")[2]):
                        return volid
                return None
        return None

    def restore_backup(self, backup_volid: str, storage: str) -> str:
        """Restore a container from a vzdump backup, replacing what is there. Returns UPID.

        `storage` is where its disks go. Without it Proxmox uses "local", which
        often can't hold container disks.
        """
        return self.api.nodes(self.node).lxc.create(
            vmid=self.cfg.vmid, ostemplate=backup_volid, storage=storage, restore=1, force=1)

    def delete_backup(self, backup_volid: str):
        """Delete a vzdump backup file from storage."""
        if not backup_volid:
            return
        try:
            storage_name = backup_volid.split(":")[0]
            print(f"  Cleaning up vzdump backup: {backup_volid}")
            self.api.nodes(self.node).storage(storage_name).content(backup_volid).delete()
        except Exception as e:
            print(f"  Warning: could not remove backup {backup_volid}: {e}")
