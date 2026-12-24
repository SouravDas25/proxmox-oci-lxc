"""Configuration dataclass for PVE OCI deployments."""

from dataclasses import dataclass, field


# How the pre-upgrade backup treats a running container (vzdump modes)
BACKUP_MODES = ("snapshot", "stop")


@dataclass
class DeployConfig:
    host: str
    token_id: str
    token_secret: str
    vmid: int
    image: str
    node: str | None = None
    storage: str | None = None
    rootfs_storage: str | None = None
    backup_storage: str | None = None  # default: storage
    verify_ssl: bool = False
    backup_config: bool = True
    poll_interval: int = 2
    poll_timeout: int = 300  # seconds per ordinary step
    # Upgrade safety
    backup_timeout: int = 1800  # backups and restores: minutes on slow storage
    backup_mode: str = "snapshot"
    health_check: str | None = None  # URL that must answer after an upgrade
    health_timeout: int = 300
    keep_ip: bool = False  # on an upgrade, turn the IP from DHCP into a fixed one
    # Create-specific defaults (used only for fresh deploys)
    hostname: str | None = None
    memory: int = 512
    swap: int = 256
    cores: int = 1
    rootfs_size: str = "8"
    net: dict[str, str] = field(default_factory=dict)
    nameserver: str | None = None  # also set on an upgrade, if the container has none
    searchdomain: str | None = None  # the same
    mp: dict[str, str] = field(default_factory=dict)
    start_after_create: bool = True
    unprivileged: bool = True
    purge_on_upgrade: bool = False
    env: str = ""  # Proxmox env format: "KEY=val,KEY2=val2"
    firewall: dict | None = None  # {"options": {...}, "rules": [...]}, None: leave it alone
