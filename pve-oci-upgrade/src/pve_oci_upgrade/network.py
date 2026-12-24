"""The network and DNS settings of a container.

They belong to the container: an upgrade or rollback keeps what it has at that moment, also if the
YAML file says otherwise. The YAML file only sets a DNS server if the container has none.
"""

import re
from ipaddress import ip_address, ip_interface

from proxmoxer.core import ResourceException

from .config import DeployConfig

DNS_KEYS = ("nameserver", "searchdomain")
NET_KEY = re.compile(r"net\d+")
_LABEL = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?"
DNS_NAME = re.compile(rf"{_LABEL}(\.{_LABEL})*", re.I)


def parse_net(net: str) -> dict[str, str]:
    """Parse a network interface like "name=eth0,bridge=vmbr0,ip=dhcp"."""
    return dict(entry.split("=", 1) for entry in net.split(",") if "=" in entry)


def format_net(net: dict[str, str]) -> str:
    return ",".join(f"{name}={value}" for name, value in net.items())


def _split(value) -> list[str]:
    """Proxmox accepts several DNS servers or domains, separated by any of these."""
    return re.split(r"[\s,;]+", str(value).strip())


def _is_ip(value: str) -> bool:
    try:
        ip_address(value)
        return True
    except ValueError:
        return False


def dns_errors(nameserver, searchdomain) -> list[str]:
    """Check the DNS settings. A mistake that only Proxmox finds costs a failed upgrade."""
    errors = []
    if nameserver and not all(_is_ip(server) for server in _split(nameserver)):
        errors.append(f"'nameserver' must be one or more IP addresses, separated by spaces, got '{nameserver}'")
    if searchdomain and not all(DNS_NAME.fullmatch(domain) for domain in _split(searchdomain)):
        errors.append(f"'searchdomain' must be one or more domains, separated by spaces, got '{searchdomain}'")
    return errors


def with_network_of(current: dict, config: dict) -> dict:
    """`config`, but with the network and DNS settings of `current`."""
    def is_network(key: str) -> bool:
        return key in DNS_KEYS or bool(NET_KEY.fullmatch(key))

    return {**{key: value for key, value in config.items() if not is_network(key)},
            **{key: value for key, value in current.items() if is_network(key)}}


def _differences(config: dict, cfg: DeployConfig) -> list[str]:
    """The settings that the container has otherwise than the YAML file says."""
    differences = [key for key in DNS_KEYS
                   if getattr(cfg, key) and _split(config[key]) != _split(getattr(cfg, key))]
    for key, wanted in cfg.net.items():
        has = parse_net(config.get(key, ""))
        names = [name for name, value in parse_net(wanted).items()
                 if has.get(name, "").lower() != value.lower()
                 and not (cfg.keep_ip and name == "ip" and value == "dhcp")]
        if names:
            differences.append(f"{key} ({', '.join(names)})")
    return differences


class NetworkMixin:
    """Mixin providing network-related methods for PVEClient."""

    def dns_from_manifest(self) -> dict[str, str]:
        return {key: " ".join(_split(getattr(self.cfg, key))) for key in DNS_KEYS if getattr(self.cfg, key)}

    def get_ips(self) -> dict[str, str]:
        """The IPv4 address of each interface of a running container: {"eth0": "10.0.0.5/24"}."""
        interfaces = self.api.nodes(self.node).lxc(self.cfg.vmid).interfaces.get() or []
        return {interface["name"]: f"{ip['ip-address']}/{ip['prefix']}"
                for interface in interfaces for ip in interface.get("ip-addresses", [])
                if ip["ip-address-type"] == "inet"}

    def config_for_upgrade(self, old_config: dict, ips: dict[str, str]) -> dict:
        """The config for the container that replaces the one with `old_config` and `ips`."""
        config = {**self.dns_from_manifest(), **old_config}
        if self.cfg.keep_ip:
            self._fix_ips(config, ips)
        differences = _differences(config, self.cfg)
        if differences:
            print(f"  NOTE: kept, although the YAML file has another value: {', '.join(differences)}. "
                  f"To change it, change it on the container.")
        return config

    def _fix_ips(self, config: dict, ips: dict[str, str]):
        """Replace DHCP by the address that the container got from it."""
        nets = {key: parse_net(config[key]) for key in sorted(config) if NET_KEY.fullmatch(key)}
        for key, net in nets.items():
            if net.get("ip") != "dhcp":
                continue
            ip = ips.get(net.get("name"))
            if not ip:
                print(f"  NOTE: {key} stays on DHCP, because the container has no IP address to keep right now.")
                continue
            if not any("gw" in other for other in nets.values()):  # a container can only have one
                gateway = self._gateway_of(net.get("bridge"))
                if not gateway or ip_address(gateway) not in ip_interface(ip).network:
                    print(f"  NOTE: {key} stays on DHCP, because the gateway for {ip} is unknown. "
                          f"Set the fixed IP on the container by hand.")
                    continue
                net["gw"] = gateway
            net["ip"] = ip
            config[key] = format_net(net)
            print(f"  NOTE: {key} gets the fixed IP {ip}. Reserve it in your DHCP server, so that no "
                  f"other device gets it.")

    def _gateway_of(self, bridge: str | None) -> str | None:
        """The gateway that the node itself uses on this bridge."""
        try:
            return self.api.nodes(self.node).network(bridge).get().get("gateway")
        except ResourceException:  # for example a bridge from SDN
            return None

    def warn_if_dhcp_sets_dns(self):
        """The DHCP client that Proxmox runs for the container overwrites its DNS settings."""
        config = self.get_config()
        dns = [key for key in DNS_KEYS if config.get(key)]
        nets = {key: parse_net(config[key]) for key in sorted(config) if NET_KEY.fullmatch(key)}
        dhcp = [key for key, net in nets.items()
                if net.get("host-managed") == "1" and "dhcp" in (net.get("ip"), net.get("ip6"))]
        if dns and dhcp:
            print(f"  WARNING: {' and '.join(dns)} may have no effect, because DHCP on {', '.join(dhcp)} "
                  f"sets its own.")
            print("  Give the container a fixed IP ('keep_ip' does that on the next upgrade), or change the "
                  "DNS server in your DHCP server.")
