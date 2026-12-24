"""Integration tests: the real pve-oci command against a real, throwaway Proxmox VE.

The tests act through pve-oci, and check the result as root on the node, without pve-oci.
They need two settings, see .github/workflows/integration.yml:

  PVE_TEST_HOST  address of the API, for example 127.0.0.1:18001
  PVE_TEST_SSH   ssh command for root on the node, for example "ssh -i key root@127.0.0.1"

Only use a Proxmox VE that you can throw away: the tests add a user, change the firewall of the
datacenter, and create and delete containers from ID 900 on.
"""

import itertools
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import time
from pathlib import Path

import pytest
import yaml
from proxmoxer import ProxmoxAPI

README = Path(__file__).parents[1] / "README.md"
VMIDS = itertools.count(900)


def wait_until(condition, timeout: int = 60):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"still not the case after {timeout}s"
        time.sleep(1)


class Node:
    """The Proxmox VE node, as root."""

    def __init__(self, ssh: list[str]):
        self.ssh = ssh
        self.name = self.run("hostname").strip()

    def run(self, *command: str, check: bool = True) -> str:
        result = subprocess.run([*self.ssh, shlex.join(command)], capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, timeout=300)
        if check and result.returncode:
            raise RuntimeError(f"{shlex.join(command)} failed: {result.stdout}{result.stderr}")
        return result.stdout + result.stderr

    def get(self, path: str):
        return json.loads(self.run("pvesh", "get", f"/nodes/{self.name}/{path}", "--output-format", "json"))

    def files(self, content: str) -> list[str]:
        """The volumes on the storage that the tests use for templates and backups."""
        return [volume["volid"] for volume in self.get("storage/local/content") if volume["content"] == content]


class Container:
    """One container, deployed with pve-oci."""

    def __init__(self, node: Node, env: dict[str, str], directory: Path):
        self.node = node
        self.env = env
        self.directory = directory
        self.vmid = next(VMIDS)

    # -- Acting, through pve-oci --------------------------------------------

    def pve_oci(self, *args: str) -> subprocess.CompletedProcess:
        result = subprocess.run(["pve-oci", *args], cwd=self.directory, env=self.env, text=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=600)
        print(f"$ pve-oci {shlex.join(args)}\n{result.stdout}\n(exit status {result.returncode})\n")
        return result

    def write_yaml(self, image: str, **settings):
        container = {
            "vmid": self.vmid, "image": image, "hostname": f"test-{self.vmid}",
            "memory": 128, "swap": 128, "rootfs_size": "1",
            "storage": "local", "rootfs_storage": "local-zfs",
            "net": ["name=eth0,bridge=vmbr0,ip=dhcp"], **settings,
        }
        (self.directory / "containers.yml").write_text(yaml.safe_dump({"containers": [container]}))

    def apply(self, image: str, **settings) -> subprocess.CompletedProcess:
        self.write_yaml(image, **settings)
        return self.pve_oci("apply", "containers.yml")

    def interrupt(self, *args: str, once: str, action) -> int:
        """Start pve-oci, and call action(process) once it prints `once`. Returns its exit status."""
        process = subprocess.Popen(["pve-oci", *args], cwd=self.directory, env=self.env, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        done = False
        for line in process.stdout:
            print(line, end="")
            if once in line and not done:
                action(process)
                done = True
        assert done, f"'{once}' was never printed"
        return process.wait(timeout=60)

    def cancel(self, *args: str, once: str) -> int:
        """Cancel pve-oci like a CI job, with SIGTERM."""
        return self.interrupt(*args, once=once, action=lambda process: process.send_signal(signal.SIGTERM))

    def pull(self, image: str) -> str:
        """Pull an image for `rollback`, as the README asks for. Returns the template."""
        self.node.run("pvesh", "create", f"/nodes/{self.node.name}/storage/local/oci-registry-pull",
                      "--reference", image, "--filename", f"rollback-{self.vmid}")
        [template] = [volid for volid in self.node.files("vztmpl") if f"rollback-{self.vmid}" in volid]
        return template

    def save_config(self) -> str:
        """Save the config like an upgrade does, for `rollback`. Returns the file."""
        (self.directory / "saved.json").write_text(json.dumps(self.config()))
        return "saved.json"

    def change(self, **settings: str):
        """Change settings like someone does in the web interface."""
        options = [argument for name, value in settings.items() for argument in (f"--{name}", value)]
        self.node.run("pvesh", "set", f"/nodes/{self.node.name}/lxc/{self.vmid}/config", *options)

    def fix_ip(self, ip: str):
        self.change(net0=self.config()["net0"].replace("ip=dhcp", f"ip={ip},gw=10.0.2.2"))

    def change_env(self, **changes: str | None):
        """Change variables like someone does in the web interface. None removes a variable."""
        user, token_name = self.env["PVE_TOKEN_ID"].split("!")
        api = ProxmoxAPI(self.env["PVE_HOST"], user=user, token_name=token_name,
                         token_value=self.env["PVE_TOKEN_SECRET"], verify_ssl=False)
        variables = dict(entry.split("=", 1) for entry in self.config()["env"].split("\0")) | changes
        api.nodes(self.node.name).lxc(self.vmid).config.put(
            env="\0".join(f"{name}={value}" for name, value in variables.items() if value is not None))

    def add_config_line(self, line: str):
        """Add a line to the container's config file, like someone does in an editor."""
        self.node.run("sed", "-i", f"1i {line}", f"/etc/pve/lxc/{self.vmid}.conf")

    # -- Checking, as root on the node --------------------------------------

    def exists(self) -> bool:
        return any(int(container["vmid"]) == self.vmid for container in self.node.get("lxc"))

    def is_running(self) -> bool:
        return self.node.get(f"lxc/{self.vmid}/status/current")["status"] == "running"

    def config(self) -> dict:
        return self.node.get(f"lxc/{self.vmid}/config")

    def exec(self, *command: str) -> str:
        return self.node.run("pct", "exec", str(self.vmid), "--", *command)

    def version(self) -> str:
        return re.search(r"Apache/([\d.]+)", self.exec("httpd", "-v"))[1]

    def process_env(self) -> dict[str, str]:
        """The environment that the container's main process was really started with."""
        entries = self.exec("cat", "/proc/1/environ").split("\0")
        return dict(entry.split("=", 1) for entry in entries if "=" in entry)

    def ip(self) -> str:
        """The address that the container really has, like "10.0.2.15/24"."""
        [eth0] = [i for i in self.node.get(f"lxc/{self.vmid}/interfaces") if i["name"] == "eth0"]
        [ip] = [ip for ip in eth0["ip-addresses"] if ip["ip-address-type"] == "inet"]
        return f"{ip['ip-address']}/{ip['prefix']}"

    def dns(self) -> dict[str, list[str]]:
        """The DNS settings that the container really uses."""
        lines = [line.split() for line in self.exec("cat", "/etc/resolv.conf").splitlines()]
        return {name: [value for line in lines if line[:1] == [name] for value in line[1:]]
                for name in ("nameserver", "search")}

    def firewall(self) -> dict:
        options = self.node.get(f"lxc/{self.vmid}/firewall/options")
        rules = self.node.get(f"lxc/{self.vmid}/firewall/rules")
        return {"options": {k: v for k, v in options.items() if k != "digest"},
                "rules": [{k: v for k, v in rule.items() if k != "digest"} for rule in rules]}

    def settings(self) -> dict:
        """The container's config, without what may differ after it was restored."""
        config = self.config()
        # An API token can't restore raw lxc options, see the README. "meta" is from Proxmox itself.
        for key in ("digest", "lxc", "meta"):
            config.pop(key, None)
        config["rootfs"] = config["rootfs"].split(",", 1)[1]  # the volume can get another name
        return config

    def state(self) -> dict:
        """Everything that has to be the same again after a failed upgrade."""
        return {"running": self.is_running(), "config": self.settings(), "firewall": self.firewall(),
                "root disk": self.exec("ls", "/marker")}

    def backups(self) -> list[str]:
        return [volid for volid in self.node.files("backup") if f"-lxc-{self.vmid}-" in volid]

    def remove(self):
        if self.exists():
            self.node.run("pct", "unlock", str(self.vmid), check=False)
            self.node.run("pct", "destroy", str(self.vmid), "--force", "1", "--purge", "1", check=False)
        for volid in self.backups() + self.node.files("vztmpl"):
            self.node.run("pvesm", "free", volid, check=False)


@pytest.fixture(scope="session")
def node() -> Node:
    return Node(shlex.split(os.environ["PVE_TEST_SSH"]))


@pytest.fixture(scope="session")
def tool_env(node, tmp_path_factory) -> dict[str, str]:
    """Settings for pve-oci, with a token that has exactly the privileges the README asks for."""
    privileges = re.search(r'pveum role add OciDeploy --privs "([^"]+)"', README.read_text(encoding="utf-8"))[1]
    node.run("pveum", "role", "add", "OciDeploy", "--privs", privileges)
    node.run("pveum", "user", "add", "ci@pve")
    token = json.loads(node.run("pveum", "user", "token", "add", "ci@pve", "test", "--privsep", "1",
                                "--output-format", "json"))
    for who in (["--users", "ci@pve"], ["--tokens", "ci@pve!test"]):
        node.run("pveum", "acl", "modify", "/", *who, "--roles", "OciDeploy")
    return {
        **os.environ,
        "HOME": str(tmp_path_factory.mktemp("home")),  # not the credentials of whoever runs this
        "PYTHONUNBUFFERED": "1",
        "PYTHONWARNINGS": "ignore",  # the certificate of the throwaway Proxmox is self-signed
        "PVE_HOST": os.environ["PVE_TEST_HOST"],
        "PVE_TOKEN_ID": "ci@pve!test",
        "PVE_TOKEN_SECRET": token["value"],
    }


@pytest.fixture
def container(node, tool_env, tmp_path):
    container = Container(node, tool_env, tmp_path)
    yield container
    container.remove()


@pytest.fixture
def datacenter_firewall(node):
    """Turn on the firewall for containers. The node itself stays open, or we would lock ourselves out."""
    node.run("pvesh", "set", f"/nodes/{node.name}/firewall/options", "--enable", "0")
    node.run("pvesh", "set", "/cluster/firewall/options", "--enable", "1")
    yield
    node.run("pvesh", "set", "/cluster/firewall/options", "--enable", "0")


@pytest.fixture
def forward(node):
    """Make a port of a container reachable from here, for health checks. Returns its URL."""
    tunnels = []

    def start(ip: str, port: int = 80) -> str:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            local = s.getsockname()[1]
        command = [node.ssh[0], "-N", "-L", f"127.0.0.1:{local}:{ip}:{port}", *node.ssh[1:]]
        tunnels.append(subprocess.Popen(command, stdin=subprocess.DEVNULL))
        return f"http://127.0.0.1:{local}/"

    yield start
    for tunnel in tunnels:
        tunnel.terminate()
