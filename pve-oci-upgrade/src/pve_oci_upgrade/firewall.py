"""Firewall options and rules of a container."""

from proxmoxer.core import ResourceException

# What the manifest accepts. The names and values are those of the Proxmox API.
_BOOL = (True, False)
_LOG_LEVELS = ("emerg", "alert", "crit", "err", "warning", "notice", "info", "debug", "nolog")
ACTIONS = ("ACCEPT", "DROP", "REJECT")
OPTIONS = {
    "enable": _BOOL, "dhcp": _BOOL, "ipfilter": _BOOL, "macfilter": _BOOL, "ndp": _BOOL, "radv": _BOOL,
    "policy_in": ACTIONS, "policy_out": ACTIONS,
    "log_level_in": _LOG_LEVELS, "log_level_out": _LOG_LEVELS,
}
RULE_TYPES = ("in", "out", "group")
RULE_KEYS = ("type", "action", "enable", "macro", "proto", "source", "sport", "dest", "dport",
             "icmp-type", "iface", "log", "comment")


def read_firewall(container) -> dict:
    """Return the firewall config of `container`, an api.nodes(...).lxc(...) resource."""
    firewall = container.firewall
    options = firewall.options.get()
    options.pop("digest", None)
    return {
        "options": options,
        "rules": [_pick(rule, RULE_KEYS) for rule in firewall.rules.get()],
        "aliases": [_pick(alias, ("name", "cidr", "comment")) for alias in firewall.aliases.get()],
        "ipsets": [
            {**_pick(ipset, ("name", "comment")),
             "entries": [_pick(entry, ("cidr", "nomatch", "comment"))
                         for entry in firewall.ipset(ipset["name"]).get()]}
            for ipset in firewall.ipset.get()
        ],
    }


class FirewallMixin:
    """Mixin providing firewall-related methods for PVEClient."""

    def get_firewall(self) -> dict:
        return read_firewall(self.api.nodes(self.node).lxc(self.cfg.vmid))

    def firewall_enabled(self) -> bool:
        """Whether the manifest asks for a firewall. It is on unless it says `enable: false`."""
        return bool(self.cfg.firewall) and bool(_from_manifest(self.cfg.firewall)["options"]["enable"])

    def apply_firewall(self, existing: dict | None = None):
        """Set up the firewall of a container that was just created.

        `existing` is the firewall of the container it replaces, which Proxmox
        deleted together with that container. The manifest's options and rules
        replace the existing ones; without any, the existing ones are kept.
        """
        wanted = dict(existing or {})
        if self.cfg.firewall:
            wanted.update(_from_manifest(self.cfg.firewall))
        if not any(wanted.values()):
            return

        print(f"  Setting firewall ({len(wanted['rules'])} rules) ...")
        firewall = self.api.nodes(self.node).lxc(self.cfg.vmid).firewall
        # Rules can refer to aliases and IP sets, so those come first.
        for alias in wanted.get("aliases", []):
            firewall.aliases.post(**alias)
        for ipset in wanted.get("ipsets", []):
            firewall.ipset.post(**_pick(ipset, ("name", "comment")))
            for entry in ipset["entries"]:
                firewall.ipset(ipset["name"]).post(**entry)
        for rule in reversed(wanted["rules"]):  # Proxmox adds each new rule at the top
            firewall.rules.post(**rule)
        if wanted["options"]:
            firewall.options.put(**wanted["options"])
        if wanted["options"].get("enable"):
            self._warn_if_datacenter_firewall_is_off()

    def _warn_if_datacenter_firewall_is_off(self):
        try:
            options = self.api.cluster.firewall.options.get()
        except ResourceException:  # not allowed to read it
            return
        if not options.get("enable"):
            print("  WARNING: the firewall is off for the whole datacenter, so nothing is filtered yet.")
            print("  Turn it on under Datacenter > Firewall > Options.")


def _from_manifest(firewall: dict) -> dict:
    """Convert the manifest's firewall section to API parameters.

    Proxmox leaves a new firewall, and each new rule, disabled unless told
    otherwise. Here, writing them down is enough to enable them.
    """
    return {
        "options": _bools_to_int({"enable": True, **(firewall.get("options") or {})}),
        "rules": [_bools_to_int({"enable": True, **rule}) for rule in firewall.get("rules") or []],
    }


def _bools_to_int(params: dict) -> dict:
    return {k: int(v) if isinstance(v, bool) else v for k, v in params.items()}


def _pick(data: dict, keys: tuple[str, ...]) -> dict:
    return {k: data[k] for k in keys if k in data}
