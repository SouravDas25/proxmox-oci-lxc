"""YAML manifest schema validation and error collection."""

from __future__ import annotations

from .config import BACKUP_MODES
from .firewall import ACTIONS, OPTIONS, RULE_KEYS, RULE_TYPES
from .manifest import DeploymentManifest
from .network import dns_errors


def validate_manifest(manifest: DeploymentManifest) -> list[str]:
    """Validate a parsed manifest and return a list of error strings.

    Returns an empty list if valid.
    """
    errors = list(manifest.unknown_keys)

    # Check each container
    seen_vmids: dict[int, int] = {}
    for i, c in enumerate(manifest.containers):
        # Required fields
        if not c.vmid:
            errors.append(f"Container at index {i}: missing required field 'vmid'")
        if not c.image:
            errors.append(f"Container at index {i}: missing required field 'image'")

        # Type checks
        if not isinstance(c.vmid, int) or c.vmid <= 0:
            errors.append(f"Container at index {i}: 'vmid' must be a positive integer, got '{c.vmid}'")
        if not isinstance(c.memory, int) or c.memory <= 0:
            errors.append(f"Container at index {i}: 'memory' must be a positive integer, got '{c.memory}'")
        if not isinstance(c.swap, int) or c.swap < 0:
            errors.append(f"Container at index {i}: 'swap' must be a non-negative integer, got '{c.swap}'")
        if not isinstance(c.cores, int) or c.cores <= 0:
            errors.append(f"Container at index {i}: 'cores' must be a positive integer, got '{c.cores}'")

        if c.backup_mode not in BACKUP_MODES:
            errors.append(
                f"Container at index {i}: 'backup_mode' must be one of {', '.join(BACKUP_MODES)}, "
                f"got '{c.backup_mode}'")
        if c.health_check and not str(c.health_check).startswith(("http://", "https://")):
            errors.append(
                f"Container at index {i}: 'health_check' must be an http(s) URL, got '{c.health_check}'")

        errors.extend(f"Container at index {i}: {e}" for e in dns_errors(c.nameserver, c.searchdomain))
        if c.firewall:
            errors.extend(f"Container at index {i}: {e}" for e in _firewall_errors(c.firewall))

        # Duplicate VMID detection
        if c.vmid in seen_vmids:
            errors.append(
                f"Container at index {i}: duplicate vmid {c.vmid} (also at index {seen_vmids[c.vmid]})"
            )
        else:
            seen_vmids[c.vmid] = i

    return errors


def _firewall_errors(firewall) -> list[str]:
    """Check a firewall section. A mistake that only Proxmox finds costs a failed upgrade."""
    if not isinstance(firewall, dict) or not set(firewall) <= {"options", "rules"}:
        return ["'firewall' must be a mapping with 'options' and 'rules'"]
    options, rules = firewall.get("options") or {}, firewall.get("rules") or []
    if not isinstance(options, dict):
        return ["firewall 'options' must be a mapping"]
    if not isinstance(rules, list) or not all(isinstance(rule, dict) for rule in rules):
        return ["firewall 'rules' must be a list of mappings"]

    errors = []
    for name, value in options.items():
        if name not in OPTIONS:
            errors.append(f"unknown firewall option '{name}'. Valid options: {', '.join(OPTIONS)}")
        elif value not in OPTIONS[name]:
            errors.append(f"firewall option '{name}' must be one of "
                          f"{', '.join(str(v) for v in OPTIONS[name])}, got '{value}'")
    for n, rule in enumerate(rules, 1):
        unknown = [str(key) for key in rule if key not in RULE_KEYS]
        if unknown:
            errors.append(f"firewall rule {n}: unknown key '{unknown[0]}'. Valid keys: {', '.join(RULE_KEYS)}")
        if rule.get("type") not in RULE_TYPES:
            errors.append(f"firewall rule {n}: 'type' must be one of {', '.join(RULE_TYPES)}, "
                          f"got '{rule.get('type')}'")
        elif rule["type"] == "group" and not rule.get("action"):
            errors.append(f"firewall rule {n}: 'action' must be the name of the security group")
        elif rule["type"] != "group" and rule.get("action") not in ACTIONS:
            errors.append(f"firewall rule {n}: 'action' must be one of {', '.join(ACTIONS)}, "
                          f"got '{rule.get('action')}'")
        if (rule.get("dport") or rule.get("sport")) and not rule.get("proto"):
            errors.append(f"firewall rule {n}: a port needs 'proto', for example tcp")
    return errors


def validate_storage(api, node: str, manifest: DeploymentManifest) -> list[str]:
    """Validate storage references against Proxmox and return errors with suggestions."""
    errors = []
    storages = api.nodes(node).storage.get()

    storage_map = {}
    for s in storages:
        content = s.get("content", "")
        storage_map[s["storage"]] = content.split(",") if content else []

    template_stores = [n for n, c in storage_map.items() if "vztmpl" in c]
    rootdir_stores = [n for n, c in storage_map.items() if "rootdir" in c]
    backup_stores = [n for n, c in storage_map.items() if "backup" in c]

    for i, c in enumerate(manifest.containers):
        label = c.hostname or f"vmid-{c.vmid}"

        if c.storage:
            if c.storage not in storage_map:
                errors.append(
                    f"Container {label}: storage '{c.storage}' not found. "
                    f"Available: {', '.join(storage_map.keys())}")
            elif "vztmpl" not in storage_map[c.storage]:
                errors.append(
                    f"Container {label}: storage '{c.storage}' does not support templates (vztmpl). "
                    f"Valid options: {', '.join(template_stores)}")

        if c.rootfs_storage:
            if c.rootfs_storage not in storage_map:
                errors.append(
                    f"Container {label}: rootfs_storage '{c.rootfs_storage}' not found. "
                    f"Available: {', '.join(storage_map.keys())}")
            elif "rootdir" not in storage_map[c.rootfs_storage]:
                errors.append(
                    f"Container {label}: rootfs_storage '{c.rootfs_storage}' does not support "
                    f"container directories (rootdir). Valid options: {', '.join(rootdir_stores)}")

        if c.backup_storage:
            if c.backup_storage not in storage_map:
                errors.append(
                    f"Container {label}: backup_storage '{c.backup_storage}' not found. "
                    f"Available: {', '.join(storage_map.keys())}")
            elif "backup" not in storage_map[c.backup_storage]:
                errors.append(
                    f"Container {label}: backup_storage '{c.backup_storage}' does not support backups. "
                    f"Valid options: {', '.join(backup_stores)}")

    return errors
