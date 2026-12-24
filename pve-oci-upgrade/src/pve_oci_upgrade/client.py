"""Proxmox VE API client wrapper for OCI container operations."""

import time

from proxmoxer import ProxmoxAPI
from proxmoxer.core import ResourceException

from .config import DeployConfig
from .environment import (
    Environment, container_env, environment_for_deploy, environment_for_rollback, format_env,
    parse_env, read_record, write_record)
from .firewall import FirewallMixin
from .network import NET_KEY, NetworkMixin
from .storage import StorageMixin
from .backup import BackupMixin
from .tasks import TaskMixin
from .template import TemplateMixin


def connect(host: str, token_id: str, token_secret: str, verify_ssl: bool) -> ProxmoxAPI:
    """Open an API connection with an API token (user@realm!tokenname)."""
    user, token_name = token_id.split("!", 1)
    return ProxmoxAPI(host, user=user, token_name=token_name, token_value=token_secret,
                      verify_ssl=verify_ssl, timeout=30)


class PVEClient(StorageMixin, BackupMixin, FirewallMixin, NetworkMixin, TaskMixin, TemplateMixin):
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

    def stop(self, label: str = "Stop"):
        """Stop the container, and return once Proxmox counts it as stopped.

        That matters for a container that crashed: Proxmox is still cleaning it up. It can be
        gone before our request arrives, or still count as running for a moment after the stop
        task has ended, and Proxmox refuses to destroy it until then.
        """
        print(f"  Stopping container {self.cfg.vmid} ...")
        try:
            upid = self.api.nodes(self.node).lxc(self.cfg.vmid).status.shutdown.post(
                forceStop=1, timeout=30)
        except ResourceException as e:
            if "not running" not in str(e):
                raise
            print("  It has already stopped by itself.")
            return
        self.wait_for_task(upid, label=label)
        deadline = time.monotonic() + self.cfg.poll_timeout
        while self.is_running():
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Container {self.cfg.vmid} still counts as running {self.cfg.poll_timeout}s "
                    f"after it was stopped")
            time.sleep(self.cfg.poll_interval)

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
            **self.dns_from_manifest(),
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

        `old_config` is the container it replaces, on an upgrade. See environment.py for which
        value wins.
        """
        old_config = old_config or {}
        config = self.get_config()  # right after the create, "env" is exactly the image's
        new = environment_for_deploy(parse_env(config.get("env", "")), parse_env(self.cfg.env), old_config)

        print(f"  Setting environment variables ...")
        if container_env(old_config) and read_record(old_config) is None:
            print("  NOTE: unknown which variables came from the old image, so all are kept.")
        if new.kept:
            print(f"  NOTE: kept, although the YAML file or the image has another value: {', '.join(new.kept)}")
        if new.unknown:
            print(f"  If you didn't set {', '.join(new.unknown)} yourself, remove them from the container's "
                  f"environment before the next upgrade.")
        if new.removed:
            print(f"  NOTE: not set, because they were removed from the container: {', '.join(new.removed)}")
        if new.left_out:
            print(f"  NOTE: kept, although the YAML file no longer has them: {', '.join(new.left_out)}")
        self._set_env(config, new)

    def restore_env(self, saved_config: dict, current_config: dict):
        """Set the env vars of an old version, for a rollback from `current_config`."""
        new = environment_for_rollback(saved_config, current_config)
        print(f"  Restoring environment variables ...")
        if new.kept:
            print(f"  NOTE: kept, because they were changed after the upgrade: {', '.join(new.kept)}")
        if new.removed:
            print(f"  NOTE: not set, because they were removed after the upgrade: {', '.join(new.removed)}")
        self._set_env(self.get_config(), new)

    def _set_env(self, config: dict, new: Environment):
        """`config` is what the container has now."""
        params = {}
        if new.variables != parse_env(config.get("env", "")):
            if new.variables:
                params["env"] = format_env(new.variables)
            else:
                params["delete"] = "env"
        if new.record is not None and new.record != read_record(config):
            description = write_record(config.get("description", ""), new.record)
            if len(description.encode()) <= 8192:  # the limit of Proxmox
                params["description"] = description
            else:
                print("  NOTE: the container's notes are too long to record who set the variables. "
                      "The next upgrade keeps their current values.")
        if params:
            self.api.nodes(self.node).lxc(self.cfg.vmid).config.put(**params)

    def _config_to_create_params(self, config: dict) -> dict:
        params = {}
        skip = self.SKIP_KEYS | self.READONLY_KEYS | self.POST_CREATE_KEYS
        for k, v in config.items():
            if k in skip:
                continue
            params[k] = self._net_param(v) if NET_KEY.fullmatch(k) else v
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
        """Put back exactly the env vars of `config`, after it was restored from a backup."""
        env = container_env(config)
        if not env:
            return
        print(f"  Re-applying env vars ...")
        self.api.nodes(self.node).lxc(self.cfg.vmid).config.put(env=format_env(env))
