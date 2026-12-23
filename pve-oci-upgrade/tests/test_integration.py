"""What pve-oci promises, checked on a real Proxmox VE. See conftest.py for the setup."""

import pytest
import yaml

from conftest import wait_until

# From Amazon's copy of Docker Hub, which has no strict limit on pulls from shared addresses.
# Apache and not nginx: nginx overwrites the memory that process_env() reads.
REGISTRY = "public.ecr.aws/docker/library"
OLD = f"{REGISTRY}/httpd:2.4.65-alpine"
NEW = f"{REGISTRY}/httpd:2.4.66-alpine"
CANNOT_RUN = f"{REGISTRY}/hello-world:latest"  # exits right after its start

ENVIRONMENT = {"GREETING": "hello world", "MODE": "test"}
FIREWALL = {
    "options": {"policy_in": "DROP", "dhcp": True},
    "rules": [
        {"type": "in", "action": "ACCEPT", "proto": "tcp", "dport": "80,443"},
        {"type": "in", "action": "ACCEPT", "macro": "SSH", "source": "10.0.0.0/8", "comment": "LAN only"},
    ],
}


@pytest.fixture
def deployed(container):
    """A running container with the old version, and a file on its root disk."""
    result = container.apply(OLD, environment=ENVIRONMENT, firewall=FIREWALL)
    assert result.returncode == 0
    container.exec("touch", "/marker")
    return container


def assert_put_back(container, before: dict):
    """The old version runs as if nothing had happened, and its backup is still there."""
    assert container.state() == before
    assert container.version() == "2.4.65"
    assert container.process_env().items() >= ENVIRONMENT.items()
    assert len(container.backups()) == 1


def test_first_deploy(deployed):
    assert deployed.is_running()
    assert deployed.version() == "2.4.65"
    assert deployed.process_env().items() >= ENVIRONMENT.items()

    firewall = deployed.firewall()
    assert firewall["options"] == {"enable": 1, "policy_in": "DROP", "dhcp": 1}
    assert [(r["enable"], r.get("dport"), r.get("macro")) for r in firewall["rules"]] == [
        (1, "80,443", None), (1, None, "SSH")]
    assert "firewall=1" in deployed.config()["net0"]
    assert deployed.node.files("vztmpl") == []  # the pulled image was cleaned up


def test_upgrade(container, forward):
    """The health check has to pass, and what was set on the container has to stay."""
    settings = {"net": ["name=eth0,bridge=vmbr0,ip=10.0.2.50/24,gw=10.0.2.2"], "firewall": FIREWALL}
    assert container.apply(OLD, environment=ENVIRONMENT, **settings).returncode == 0
    container.exec("touch", "/marker")
    before = container.state()

    result = container.apply(NEW, health_check=forward("10.0.2.50"), health_timeout=60, **settings)

    assert result.returncode == 0
    assert "Health check passed" in result.stdout
    assert container.is_running()
    assert container.version() == "2.4.66"
    assert container.process_env().items() >= ENVIRONMENT.items()
    assert container.firewall() == before["firewall"]
    for key in ("hostname", "memory", "swap", "cores", "net0", "rootfs", "unprivileged"):
        assert container.settings()[key] == before["config"][key]
    assert "marker" not in container.exec("ls", "/")  # a new root disk
    assert container.backups() == []
    assert container.node.files("vztmpl") == []


def test_upgrade_fails_its_health_check(deployed):
    before = deployed.state()
    result = deployed.apply(NEW, health_check="http://127.0.0.1:9/", health_timeout=5)
    assert result.returncode != 0
    assert_put_back(deployed, before)


def test_upgrade_to_an_image_that_cannot_run(deployed):
    before = deployed.state()
    assert deployed.apply(CANNOT_RUN).returncode != 0
    assert_put_back(deployed, before)


def test_upgrade_is_cancelled(deployed):
    """As when a CI job is cancelled at the worst moment: the old container is already gone."""
    before = deployed.state()
    assert deployed.cancel_apply(NEW, once="Creating container") != 0
    assert_put_back(deployed, before)


def test_upgrade_with_a_firewall_rule_that_proxmox_rejects(deployed):
    before = deployed.state()
    rule = {"type": "in", "action": "ACCEPT", "macro": "NoSuchMacro"}
    assert deployed.apply(NEW, firewall={"rules": [rule]}).returncode != 0
    assert_put_back(deployed, before)


def test_upgrade_without_a_place_for_the_backup(deployed):
    before = deployed.state()
    result = deployed.apply(NEW, backup_storage="local-zfs")
    assert result.returncode != 0
    assert deployed.state() == before
    assert deployed.backups() == []


def test_upgrade_of_a_stopped_container(deployed):
    deployed.node.run("pct", "stop", str(deployed.vmid))
    assert deployed.apply(NEW).returncode == 0
    assert not deployed.is_running()
    assert len(deployed.backups()) == 1  # the new version has never run
    deployed.node.run("pct", "start", str(deployed.vmid))
    assert deployed.version() == "2.4.66"


def test_rollback(deployed):
    firewall = deployed.firewall()
    assert deployed.apply(NEW).returncode == 0
    template = deployed.pull(OLD)

    result = deployed.pve_oci("rollback", "--vmid", str(deployed.vmid), "--template", template,
                              "--backup-file", f"pve-ct-{deployed.vmid}-config-backup.json")

    assert result.returncode == 0
    assert deployed.is_running()
    assert deployed.version() == "2.4.65"
    assert deployed.firewall() == firewall


def test_firewall_blocks_traffic(container, datacenter_firewall):
    ip = "10.0.2.51"
    rule = {"type": "in", "action": "ACCEPT", "proto": "tcp", "dport": "443"}
    result = container.apply(OLD, net=[f"name=eth0,bridge=vmbr0,ip={ip}/24,gw=10.0.2.2"],
                             firewall={"rules": [rule]})
    assert result.returncode == 0

    def reachable() -> bool:
        return "It works" in container.node.run("curl", "-s", "-m", "3", f"http://{ip}/", check=False)

    assert "It works" in container.exec("wget", "-qO-", "http://127.0.0.1/")  # it does answer
    wait_until(lambda: not reachable())
    container.node.run("pvesh", "create", f"/nodes/{container.node.name}/lxc/{container.vmid}/firewall/rules",
                       "--type", "in", "--action", "ACCEPT", "--proto", "tcp", "--dport", "80", "--enable", "1")
    wait_until(reachable)


def test_generate(deployed):
    result = deployed.pve_oci("generate", "-o", "generated.yml", "--vmid", str(deployed.vmid))
    assert result.returncode == 0
    assert deployed.pve_oci("validate", "generated.yml").returncode == 0
    [generated] = yaml.safe_load((deployed.directory / "generated.yml").read_text())["containers"]
    assert generated["vmid"] == deployed.vmid
    assert generated["memory"] == 128
    assert generated["firewall"]["options"]["policy_in"] == "DROP"
    assert len(generated["firewall"]["rules"]) == 2


def test_destroy(deployed):
    assert deployed.pve_oci("destroy", "--vmid", str(deployed.vmid)).returncode == 0
    assert not deployed.exists()
