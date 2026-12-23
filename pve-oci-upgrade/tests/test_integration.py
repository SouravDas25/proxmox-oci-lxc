"""What pve-oci promises, checked on a real Proxmox VE. See conftest.py for the setup."""

import re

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
RECORD = "<!-- pve-oci, for the next upgrade:"  # in the notes: where each variable came from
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
    """The version from before runs as if nothing had happened, and its backup is still there."""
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

    notes = deployed.config()["description"]
    assert RECORD in notes and "HTTPD_VERSION=" in notes and "GREETING=yaml:" in notes
    assert "2.4.65" not in notes and "hello" not in notes  # more people can read them than the environment


def test_upgrade(container, forward):
    """The health check has to pass, and what was set on the container has to stay."""
    settings = {"net": ["name=eth0,bridge=vmbr0,ip=10.0.2.50/24,gw=10.0.2.2"], "firewall": FIREWALL}
    assert container.apply(OLD, environment=ENVIRONMENT, **settings).returncode == 0
    container.exec("touch", "/marker")
    container.set_notes("Ask Kim before a restart.\n\n" + container.config()["description"])
    before = container.state()

    result = container.apply(NEW, health_check=forward("10.0.2.50"), health_timeout=60, **settings)

    assert result.returncode == 0
    assert "Health check passed" in result.stdout
    assert container.is_running()
    assert container.version() == "2.4.66"
    assert container.process_env().items() >= ENVIRONMENT.items()
    assert container.process_env()["HTTPD_VERSION"] == "2.4.66"  # from the new image
    assert container.config()["description"].startswith("Ask Kim before a restart.")
    assert container.config()["description"].count(RECORD) == 1
    assert container.firewall() == before["firewall"]
    for key in ("hostname", "memory", "swap", "cores", "net0", "rootfs", "unprivileged"):
        assert container.settings()[key] == before["config"][key]
    assert "marker" not in container.exec("ls", "/")  # a new root disk
    assert container.backups() == []
    assert container.node.files("vztmpl") == []


def test_upgrades_keep_what_was_changed_by_hand(deployed):
    """Also if the YAML file or the image says otherwise. The rest follows the two of them."""
    by_hand = {
        "MODE": "by hand", "ADDED": "by hand", "FROM_FILE": "by hand",
        "HTTPD_VERSION": "2.4.66",  # by chance what NEW has
    }
    deployed.change_env(MODE="by hand", ADDED="by hand", HTTPD_VERSION="2.4.66", HTTPD_SHA256=None)
    deployed.add_config_line("lxc.environment: FROM_FILE=by hand")

    for image, version in ((NEW, "2.4.66"), (OLD, "2.4.65")):
        from_yaml = {"GREETING": f"hello {version}", "MODE": f"test {version}", "NEW_IN_YAML": "yes"}
        result = deployed.apply(image, environment=from_yaml)
        assert result.returncode == 0
        assert re.search("another value: .*MODE", result.stdout)
        assert deployed.version() == version
        environment = deployed.process_env()
        assert environment.items() >= {**from_yaml, **by_hand}.items()
        assert "HTTPD_SHA256" not in environment


def test_upgrade_keeps_an_image_variable_that_was_changed(container):
    """On the first deploy the YAML file wins over the image, and an upgrade does not undo that."""
    assert container.apply(OLD, environment={"HTTPD_VERSION": "mine"}).returncode == 0
    assert container.process_env()["HTTPD_VERSION"] == "mine"
    assert container.apply(NEW).returncode == 0
    assert container.version() == "2.4.66"
    assert container.process_env()["HTTPD_VERSION"] == "mine"


def test_upgrade_of_a_container_without_a_record(deployed):
    """As deployed by an older pve-oci: nobody knows who set a variable, so all are kept."""
    deployed.set_notes("no record here")
    result = deployed.apply(NEW)
    assert result.returncode == 0
    assert deployed.version() == "2.4.66"
    assert deployed.process_env().items() >= {**ENVIRONMENT, "HTTPD_VERSION": "2.4.65"}.items()
    assert re.search("another value: .*HTTPD_VERSION", result.stdout)
    assert RECORD in deployed.config()["description"]

    deployed.change_env(HTTPD_VERSION=None)  # as the tool says, for one that nobody has set
    assert deployed.apply(NEW).returncode == 0
    assert deployed.process_env().items() >= {**ENVIRONMENT, "HTTPD_VERSION": "2.4.66"}.items()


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
    deployed.write_yaml(NEW)
    assert deployed.cancel("apply", "containers.yml", once="Creating container") != 0
    assert_put_back(deployed, before)


def test_upgrade_with_a_firewall_rule_that_proxmox_rejects(deployed):
    before = deployed.state()
    rule = {"type": "in", "action": "ACCEPT", "macro": "NoSuchMacro"}
    assert deployed.apply(NEW, firewall={"rules": [rule]}).returncode != 0
    assert_put_back(deployed, before)


def test_failed_upgrade_keeps_variables_from_the_config_file(deployed):
    """Proxmox does not restore such lines for an API token."""
    deployed.add_config_line("lxc.environment: FROM_FILE=by hand")
    assert deployed.apply(CANNOT_RUN).returncode != 0
    assert deployed.version() == "2.4.65"
    assert deployed.process_env().items() >= {**ENVIRONMENT, "FROM_FILE": "by hand"}.items()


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
    before, environment = deployed.state(), deployed.process_env()
    assert deployed.apply(NEW).returncode == 0
    template = deployed.pull(OLD)

    result = deployed.pve_oci("rollback", "--vmid", str(deployed.vmid), "--template", template,
                              "--backup-file", f"pve-ct-{deployed.vmid}-config-backup.json")

    assert result.returncode == 0
    assert deployed.is_running()
    assert deployed.version() == "2.4.65"
    assert deployed.settings() == before["config"]
    assert deployed.process_env() == environment
    assert deployed.firewall() == before["firewall"]
    assert deployed.backups() == []


def test_rollback_keeps_what_was_changed_since_the_upgrade(deployed):
    assert deployed.apply(NEW).returncode == 0
    deployed.change_env(MODE="by hand", ADDED="by hand", GREETING=None)

    result = deployed.pve_oci("rollback", "--vmid", str(deployed.vmid), "--template", deployed.pull(OLD),
                              "--backup-file", f"pve-ct-{deployed.vmid}-config-backup.json")

    assert result.returncode == 0
    assert deployed.version() == "2.4.65"
    environment = deployed.process_env()
    assert environment.items() >= {"MODE": "by hand", "ADDED": "by hand", "HTTPD_VERSION": "2.4.65"}.items()
    assert "GREETING" not in environment


def test_rollback_without_its_template(deployed):
    """The most likely mistake, because the tool deletes the template after each run."""
    before = deployed.state()
    result = deployed.pve_oci("rollback", "--vmid", str(deployed.vmid), "--backup-file", deployed.save_config(),
                              "--template", "local:vztmpl/gone.tar")
    assert result.returncode != 0
    assert "Nothing was changed" in result.stdout
    assert deployed.state() == before
    assert deployed.backups() == []


def test_rollback_to_an_image_that_cannot_run(deployed):
    before = deployed.state()
    result = deployed.pve_oci("rollback", "--vmid", str(deployed.vmid), "--backup-file", deployed.save_config(),
                              "--template", deployed.pull(CANNOT_RUN))
    assert result.returncode != 0
    assert_put_back(deployed, before)


def test_rollback_is_cancelled(deployed):
    before = deployed.state()
    status = deployed.cancel("rollback", "--vmid", str(deployed.vmid), "--backup-file", deployed.save_config(),
                             "--template", deployed.pull(NEW), once="Creating container")
    assert status != 0
    assert_put_back(deployed, before)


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
