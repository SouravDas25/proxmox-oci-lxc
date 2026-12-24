"""Checking that an upgraded container works."""

import re
import time
from ipaddress import ip_interface
from urllib.parse import urlsplit, urlunsplit

import requests
from proxmoxer.core import ResourceException

from .client import PVEClient
from .config import DeployConfig

# Without a health check URL: how long the container has to stay up
SETTLE_SECONDS = 10


def wait_until_healthy(client: PVEClient, cfg: DeployConfig):
    """Return once the started container works, or raise.

    It has to stay running and, if cfg.health_check is set, answer that URL with
    a 2xx or 3xx status within cfg.health_timeout seconds. `localhost` in the URL
    is the container itself.
    """
    if cfg.health_check:
        print(f"  Waiting for {cfg.health_check} to answer ...")
    timeout = cfg.health_timeout if cfg.health_check else SETTLE_SECONDS
    deadline = time.monotonic() + timeout
    problem = None
    while time.monotonic() < deadline:
        if not client.is_running():
            raise RuntimeError("The container stopped again after it was started")
        if cfg.health_check:
            problem = _health_problem(client, cfg.health_check)
            if problem is None:
                print("  Health check passed.")
                return
        time.sleep(cfg.poll_interval)
    if cfg.health_check:
        raise TimeoutError(f"Health check failed for {timeout}s, last result: {problem}")
    print("  Container is running.")


def _health_problem(client: PVEClient, url: str) -> str | None:
    """Request the URL, with the container's IP address in place of `localhost`."""
    parts = urlsplit(url)
    if parts.hostname != "localhost":
        return _request_problem(url)
    # Read each time: a container that uses DHCP gets its address some time after its start.
    ip = _ip_of(client)
    if ip is None:
        return "the container has no IP address yet"
    netloc = re.sub(r"localhost(?=(:\d*)?$)", ip, parts.netloc, flags=re.IGNORECASE)
    url = urlunsplit(parts._replace(netloc=netloc))
    problem = _request_problem(url)
    return problem and f"{problem} from {url}"


def _ip_of(client: PVEClient) -> str | None:
    """The container's IPv4 address, or None while it has none."""
    try:
        ips = [ip_interface(ip).ip for ip in client.get_ips().values()]
    except ResourceException:  # Proxmox can't look into a container that is just starting
        return None
    return next((str(ip) for ip in ips if not ip.is_loopback), None)


def _request_problem(url: str) -> str | None:
    """Request the URL; return what is wrong with the answer, or None if it is fine."""
    try:
        status = requests.get(url, timeout=5).status_code
    except requests.RequestException as e:
        return type(e).__name__
    return None if status < 400 else f"HTTP {status}"
