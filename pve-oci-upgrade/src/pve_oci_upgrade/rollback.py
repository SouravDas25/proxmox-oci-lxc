"""Rollback a container to a previous config and template."""

import json
from dataclasses import replace
from pathlib import Path

from .client import PVEClient
from .config import DeployConfig
from .deploy_upgrade import Upgrade
from .network import with_network_of


def rollback(cfg: DeployConfig, backup_file: str, old_template: str, no_start: bool = False):
    """Rollback to a previous config + template."""
    cfg = replace(
        cfg,
        backup_storage=cfg.backup_storage or old_template.split(":")[0],
        backup_config=False,  # it would overwrite backup_file, which has the same name
    )
    client = PVEClient(cfg)
    print(f"[1] Checking {backup_file} and {old_template} ...")
    old_config = json.loads(Path(backup_file).read_text())
    if not client.template_exists(old_template):
        raise RuntimeError(
            f"Template {old_template} does not exist. The tool deletes templates after each run, so "
            f"pull the old image again first. Nothing was changed.")

    if client.container_exists():
        print(f"\n[2] Container {cfg.vmid} exists — rolling back ...")
        Rollback(client, cfg, old_template, old_config, no_start).run()
    else:
        print(f"\n[2] Container {cfg.vmid} does not exist — creating it ...")
        _create_old_version(client, old_template, old_config, current_config=old_config)
        if no_start:
            print("  --no-start specified, skipping start.")
        else:
            client.wait_for_task(client.start(), label="Start")

    print(f"\nRollback complete. Container {cfg.vmid} restored.")


class Rollback(Upgrade):
    """An upgrade to the old image, but with the config and environment saved back then.

    Only the network, the DNS server, and variables that were changed by hand since then stay as
    they are now.
    """

    def __init__(self, client: PVEClient, cfg: DeployConfig, old_template: str, old_config: dict,
                 no_start: bool):
        super().__init__(client, cfg, old_template)
        self.old_config = old_config
        self.start_new = self.was_running and not no_start

    def _create(self):
        _create_old_version(self.client, self.ostemplate, self.old_config, self.config)


def _create_old_version(client: PVEClient, old_template: str, old_config: dict, current_config: dict):
    config = with_network_of(current_config, old_config)
    client.wait_for_task(client.create(old_template, config), label="Create")
    client.restore_env(old_config, current_config)
