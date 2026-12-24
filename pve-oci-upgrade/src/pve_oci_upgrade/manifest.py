"""YAML manifest parsing, data structures, and conversion for declarative deployments."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field, fields
from typing import Any

import yaml

from .config import DeployConfig


@dataclass
class AuthConfig:
    """Authentication settings from YAML (optional)."""
    profile: str = "default"
    host: str | None = None
    node: str | None = None


@dataclass
class ContainerSpec:
    """Single container definition from YAML."""
    vmid: int
    image: str
    hostname: str | None = None
    memory: int = 512
    swap: int = 256
    cores: int = 1
    rootfs_size: str = "8"
    storage: str | None = None
    rootfs_storage: str | None = None
    backup_storage: str | None = None
    net: list[str] = field(default_factory=list)
    nameserver: str | None = None
    searchdomain: str | None = None
    keep_ip: bool = False
    mp: list[str] = field(default_factory=list)
    privileged: bool = False
    purge_on_upgrade: bool = False
    environment: dict[str, str] = field(default_factory=dict)
    backup_mode: str = DeployConfig.backup_mode
    health_check: str | None = None
    health_timeout: int = DeployConfig.health_timeout
    firewall: dict[str, Any] | None = None


@dataclass
class DeploymentManifest:
    """Parsed YAML deployment file."""
    auth: AuthConfig
    defaults: dict[str, Any]
    containers: list[ContainerSpec]
    unknown_keys: list[str] = field(default_factory=list)  # as error messages


def _unknown_keys(where: str, given: dict, known: list[str]) -> list[str]:
    return [f"{where}: unknown key '{key}'. Valid keys: {', '.join(known)}" for key in given if key not in known]


def load_manifest(path: str) -> DeploymentManifest:
    """Parse a YAML deployment file into a DeploymentManifest.

    Raises FileNotFoundError if the file doesn't exist.
    Prints a warning and returns an empty manifest if no containers are defined.
    """
    try:
        with open(path) as f:
            raw = yaml.safe_load(f)
    except FileNotFoundError:
        raise FileNotFoundError(f"Manifest file not found: {path}")

    if not raw or not isinstance(raw, dict):
        print(f"Warning: {path} is empty or invalid — no containers to process.")
        return DeploymentManifest(auth=AuthConfig(), defaults={}, containers=[])

    # Parse auth section
    auth_raw = raw.get("auth") or {}
    auth = AuthConfig(
        profile=auth_raw.get("profile", "default"),
        host=auth_raw.get("host"),
        node=auth_raw.get("node"),
    )

    defaults = raw.get("defaults") or {}
    raw_containers = raw.get("containers") or []

    container_keys = [f.name for f in fields(ContainerSpec)]
    unknown_keys = [
        *_unknown_keys("Top level", raw, ["auth", "defaults", "containers"]),
        *_unknown_keys("auth", auth_raw, [f.name for f in fields(AuthConfig)]),
        *_unknown_keys("defaults", defaults, container_keys),
    ]

    if not raw_containers:
        print(f"Warning: {path} has no containers defined.")
        return DeploymentManifest(auth=auth, defaults=defaults, containers=[], unknown_keys=unknown_keys)

    containers = []
    for i, c in enumerate(raw_containers):
        if not isinstance(c, dict):
            sys.exit(f"Error: container at index {i} is not a mapping.")
        unknown_keys += _unknown_keys(f"Container at index {i}", c, container_keys)
        # Merge defaults under container values
        merged = {**defaults, **c}
        containers.append(ContainerSpec(
            vmid=merged.get("vmid"),  # validate_manifest() reports it if it is missing
            image=merged.get("image"),
            hostname=merged.get("hostname"),
            memory=int(merged.get("memory", 512)),
            swap=int(merged.get("swap", 256)),
            cores=int(merged.get("cores", 1)),
            rootfs_size=str(merged.get("rootfs_size", "8")),
            storage=merged.get("storage"),
            rootfs_storage=merged.get("rootfs_storage"),
            backup_storage=merged.get("backup_storage"),
            net=merged.get("net") or [],
            nameserver=merged.get("nameserver"),
            searchdomain=merged.get("searchdomain"),
            keep_ip=bool(merged.get("keep_ip", False)),
            mp=merged.get("mp") or [],
            privileged=bool(merged.get("privileged", False)),
            purge_on_upgrade=bool(merged.get("purge_on_upgrade", False)),
            environment=merged.get("environment") or {},
            backup_mode=merged.get("backup_mode", DeployConfig.backup_mode),
            health_check=merged.get("health_check"),
            health_timeout=int(merged.get("health_timeout", DeployConfig.health_timeout)),
            firewall=merged.get("firewall"),
        ))

    return DeploymentManifest(auth=auth, defaults=defaults, containers=containers, unknown_keys=unknown_keys)


def env_dict_to_proxmox(env: dict[str, str]) -> str:
    """Convert environment dict to Proxmox comma-separated format."""
    return "\0".join(f"{k}={v}" for k, v in env.items())


def container_spec_to_deploy_config(
    spec: ContainerSpec,
    host: str,
    token_id: str,
    token_secret: str,
    node: str | None,
    verify_ssl: bool,
    poll_timeout: int = DeployConfig.poll_timeout,
    backup_timeout: int = DeployConfig.backup_timeout,
) -> DeployConfig:
    """Convert a ContainerSpec + auth into a DeployConfig for the existing deploy pipeline."""
    net = {f"net{i}": v for i, v in enumerate(spec.net)}
    mp = {f"mp{i}": v for i, v in enumerate(spec.mp)}
    env = env_dict_to_proxmox(spec.environment) if spec.environment else ""

    return DeployConfig(
        host=host,
        token_id=token_id,
        token_secret=token_secret,
        vmid=spec.vmid,
        image=spec.image,
        node=node,
        storage=spec.storage,
        rootfs_storage=spec.rootfs_storage,
        backup_storage=spec.backup_storage,
        verify_ssl=verify_ssl,
        poll_timeout=poll_timeout,
        backup_timeout=backup_timeout,
        backup_mode=spec.backup_mode,
        health_check=spec.health_check,
        health_timeout=spec.health_timeout,
        hostname=spec.hostname,
        memory=spec.memory,
        swap=spec.swap,
        cores=spec.cores,
        rootfs_size=spec.rootfs_size,
        net=net,
        nameserver=spec.nameserver,
        searchdomain=spec.searchdomain,
        keep_ip=spec.keep_ip,
        mp=mp,
        unprivileged=not spec.privileged,
        purge_on_upgrade=spec.purge_on_upgrade,
        env=env,
        firewall=spec.firewall,
    )
