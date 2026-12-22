"""Proxmox VE API client wrapper for OCI container operations."""

import hashlib
import re

from proxmoxer import ProxmoxAPI

from .config import DeployConfig
from .firewall import FirewallMixin
from .storage import StorageMixin
from .backup import BackupMixin
from .tasks import TaskMixin
from .template import TemplateMixin


# The image's env vars as "NAME=hash ...", hidden in the container's notes. Notes are readable by
# more users than the environment is, so they never get the values.
IMAGE_ENV_RECORD = re.compile(r"\n*<!-- pve-oci, for the next upgrade: (.*?) -->", re.S)


def _parse_env(env: str) -> dict[str, str]:
    """Parse the NUL-separated env format of Proxmox."""
    return dict(entry.split("=", 1) for entry in env.split("\0") if "=" in entry)


def _short_hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def _read_image_env_record(description: str) -> dict[str, str]:
    record = IMAGE_ENV_RECORD.search(description)
    return _parse_env("\0".join(record.group(1).split())) if record else {}


def _write_image_env_record(description: str, image_env: dict[str, str]) -> str:
    record = " ".join(f"{k}={_short_hash(v)}" for k, v in image_env.items())
    notes = IMAGE_ENV_RECORD.sub("", description).rstrip("\n")
    return f"{notes}\n\n<!-- pve-oci, for the next upgrade: {record} -->".lstrip("\n")


def connect(host: str, token_id: str, token_secret: str, verify_ssl: bool) -> ProxmoxAPI:
    """Open an API connection with an API token (user@realm!tokenname)."""
    user, token_name = token_id.split("!", 1)
    return ProxmoxAPI(host, user=user, token_name=token_name, token_value=token_secret,
                      verify_ssl=verify_ssl, timeout=30)


class PVEClient(StorageMixin, BackupMixin, FirewallMixin, TaskMixin, TemplateMixin):
    """Thin wrapper around proxmoxer for OCI deploy/upgrade workflow."""

    SKIP_KEYS = {"digest", "lxc", "status"}
    READONLY_KEYS = {"lock", "meta"}
    POST_CREATE_KEYS = {"env"}

    def __init__(self, cfg: DeployConfig):
        self.cfg = cfg
        self.api = connect(cfg.host, cfg.token_id, cfg.token_secret, cfg.verify_ssl)
        self.node = cfg.node or self._detect_node()

    def _detect_node(self) -> str:
        """Auto-detect the node the VMID lives on."""
        from proxmoxer.core import ResourceException
        nodes = self.api.nodes.get()
        for node in nodes:
            try:
                self.api.nodes(node["node"]).lxc(self.cfg.vmid).status.current.get()
                return node["node"]
            except ResourceException as e:
                if e.status_code == 404:
                    continue
                if e.status_code == 500 and "does not exist" in str(e):
                    continue
                print(f"  Warning: could not query node '{node['node']}': {e}")
            except Exception as e:
                print(f"  Warning: could not query node '{node['node']}': {e}")
        online_nodes = [n["node"] for n in nodes if n.get("status") == "online"]
        if not online_nodes:
            raise RuntimeError("No online Proxmox node found")
        if len(online_nodes) == 1:
            return online_nodes[0]
        raise RuntimeError(
            f"Container {self.cfg.vmid} not found and cluster has multiple nodes "
            f"({', '.join(online_nodes)}). Use --node to specify the target node.")

    def container_exists(self) -> bool:
        """Check if the VMID already exists on this node."""
        from proxmoxer.core import ResourceException
        try:
            self.api.nodes(self.node).lxc(self.cfg.vmid).status.current.get()
            return True
        except ResourceException as e:
            if e.status_code == 404:
                return False
            if e.status_code == 500 and "does not exist" in str(e):
                return False
            raise

    def get_config(self) -> dict:
        return self.api.nodes(self.node).lxc(self.cfg.vmid).config.get()

    def get_status(self) -> dict:
        return self.api.nodes(self.node).lxc(self.cfg.vmid).status.current.get()

    def is_running(self) -> bool:
        return self.get_status().get("status") == "running"

    def stop(self) -> str:
        print(f"  Stopping container {self.cfg.vmid} ...")
        return self.api.nodes(self.node).lxc(self.cfg.vmid).status.shutdown.post(
            forceStop=1, timeout=30)

    def destroy(self, purge: bool = False) -> str:
        print(f"  Destroying container {self.cfg.vmid} (purge={purge}) ...")
        return self.api.nodes(self.node).lxc(self.cfg.vmid).delete(purge=int(purge))

    def start(self) -> str:
        print(f"  Starting container {self.cfg.vmid} ...")
        return self.api.nodes(self.node).lxc(self.cfg.vmid).status.start.post()

    def create(self, ostemplate: str, config: dict) -> str:
        """Recreate container from saved config."""
        print(f"  Creating container {self.cfg.vmid} from {ostemplate} ...")
        params = self._config_to_create_params(config)
        params["vmid"] = self.cfg.vmid
        params["ostemplate"] = ostemplate
        return self.api.nodes(self.node).lxc.create(**params)

    def create_fresh(self, ostemplate: str) -> str:
        """Create a brand new container from CLI-provided settings, without starting it."""
        print(f"  Creating new container {self.cfg.vmid} from {ostemplate} ...")
        params = {
            "vmid": self.cfg.vmid, "ostemplate": ostemplate,
            "memory": self.cfg.memory, "swap": self.cfg.swap, "cores": self.cfg.cores,
            "rootfs": f"{self.cfg.rootfs_storage}:{self.cfg.rootfs_size}",
            "unprivileged": int(self.cfg.unprivileged),
        }
        if self.cfg.hostname:
            params["hostname"] = self.cfg.hostname
        for key, val in self.cfg.net.items():
            params[key] = self._net_param(val)
        for key, val in self.cfg.mp.items():
            params[key] = val
        return self.api.nodes(self.node).lxc.create(**params)

    def apply_env(self, old_config: dict | None = None):
        """Set the env vars of a container that was just created from its image.

        Each of these wins over the ones before it: the image's defaults, the
        manifest, and what was set on the old container (`old_config`, on an upgrade).

        A variable that still has the old image's default was not set by anyone, so
        it is not kept: it would stay at the first version ever deployed. To know
        them, the image's defaults are recorded for the next upgrade. Without such a
        record (containers from before it existed) every old variable is kept.
        """
        config = self.get_config()  # right after the create, "env" is exactly the image's
        image = _parse_env(config.get("env", ""))
        manifest = _parse_env(self.cfg.env)
        old_config = old_config or {}
        recorded = _read_image_env_record(old_config.get("description", ""))
        kept = {k: v for k, v in _parse_env(old_config.get("env", "")).items()
                if recorded.get(k) != _short_hash(v)}
        env = {**image, **manifest, **kept}

        print(f"  Setting environment variables ...")
        if kept and not recorded:
            print("  NOTE: unknown which variables came from the old image, so all are kept.")
        differing = [k for k in kept if k in image and k not in manifest and kept[k] != image[k]]
        if differing:
            print(f"  NOTE: kept, although the new image has another value: {', '.join(differing)}")
            print("  If you didn't set them yourself, remove them from the container's environment "
                  "just before the next upgrade.")

        params = {}
        if env != image:
            params["env"] = "\0".join(f"{k}={v}" for k, v in env.items())
        description = _write_image_env_record(config.get("description", ""), image)
        if len(description.encode()) <= 8192:  # the limit of Proxmox
            params["description"] = description
        else:
            print("  NOTE: the container's notes are too long to record the image's variables. "
                  "The next upgrade keeps their current values.")
        if params:
            self.api.nodes(self.node).lxc(self.cfg.vmid).config.put(**params)

    def _config_to_create_params(self, config: dict) -> dict:
        params = {}
        skip = self.SKIP_KEYS | self.READONLY_KEYS | self.POST_CREATE_KEYS
        for k, v in config.items():
            if k in skip:
                continue
            params[k] = self._net_param(v) if re.fullmatch(r"net\d+", k) else v
        params.pop("ostype", None)
        rootfs = params.get("rootfs", "")
        if rootfs:
            parts = rootfs.split(",")
            storage_vol = parts[0]
            size = None
            for p in parts[1:]:
                if p.startswith("size="):
                    size = p.split("=")[1].rstrip("GgMm")
                    break
            if size is None:
                size = self.cfg.rootfs_size
                print(f"  Warning: original rootfs had no size= parameter, using {size}G as fallback.")
            storage_name = storage_vol.split(":")[0]
            params["rootfs"] = f"{storage_name}:{size}"
        return params

    def _net_param(self, net: str) -> str:
        """Turn the firewall on for a network interface, if the manifest has one.

        Proxmox ignores all rules on interfaces without firewall=1. An interface
        that says firewall=0 is left out on purpose.
        """
        if self.firewall_enabled() and "firewall=" not in net:
            return f"{net},firewall=1"
        return net

    def reapply_post_create_config(self, config: dict):
        """Put back exactly the env vars of `config`, for going back to an old version."""
        if "env" not in config:
            return
        print(f"  Re-applying env vars ...")
        self.api.nodes(self.node).lxc(self.cfg.vmid).config.put(env=config["env"])
