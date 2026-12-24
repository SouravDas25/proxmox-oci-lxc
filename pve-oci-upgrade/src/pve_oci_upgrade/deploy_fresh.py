"""Fresh container deployment."""

from .client import PVEClient
from .config import DeployConfig
from .prompt import choose_storage


def deploy_fresh(client: PVEClient, cfg: DeployConfig, ostemplate: str):
    """Create a brand new container."""
    if not cfg.rootfs_storage:
        cfg.rootfs_storage = choose_storage(
            client.list_rootfs_storages(), "container disks", "--rootfs-storage")

    print(f"\n[2] Container {cfg.vmid} does not exist — creating fresh ...")
    client.wait_for_task(client.create_fresh(ostemplate), label="Create")
    try:
        client.apply_env()
        client.apply_firewall()
        client.warn_if_dhcp_sets_dns()
    except Exception:
        print(f"  Container {cfg.vmid} was created but not started. Before you try again, remove it "
              f"with 'pve-oci destroy --vmid {cfg.vmid}'.")
        raise

    # Started only now, so the first boot already has its environment variables.
    if cfg.start_after_create:
        print(f"\n[3] Starting container ...")
        client.wait_for_task(client.start(), label="Start")

    print(f"\nDone. Container {cfg.vmid} created from {cfg.image}")
