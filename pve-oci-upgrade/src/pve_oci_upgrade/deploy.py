"""Deploy orchestrator: routes to fresh or upgrade deployment."""

from .client import PVEClient
from .config import DeployConfig
from .deploy_fresh import deploy_fresh
from .deploy_upgrade import deploy_upgrade
from .prompt import choose_storage


def deploy(cfg: DeployConfig):
    """Unified deploy: creates if new, upgrades if existing."""
    client = PVEClient(cfg)
    print(f"Node: {client.node}")

    if not cfg.storage:
        cfg.storage = choose_storage(client.list_template_storages(), "container templates", "--storage")

    # Pull image
    print(f"\n[1] Pulling OCI image: {cfg.image} to storage '{cfg.storage}' ...")
    upid = client.pull_oci_image()
    client.wait_for_task(upid, label="Image pull")
    ostemplate = client.template_volid()

    try:
        if client.container_exists():
            deploy_upgrade(client, cfg, ostemplate)
        else:
            deploy_fresh(client, cfg, ostemplate)
    finally:
        # Only needed while the container is created; the next run pulls again.
        client.delete_template(ostemplate)
