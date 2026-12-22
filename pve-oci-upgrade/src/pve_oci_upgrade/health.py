"""Checking that an upgraded container works."""

import time

import requests

from .client import PVEClient
from .config import DeployConfig

# Without a health check URL: how long the container has to stay up
SETTLE_SECONDS = 10


def wait_until_healthy(client: PVEClient, cfg: DeployConfig):
    """Return once the started container works, or raise.

    It has to stay running and, if cfg.health_check is set, answer that URL with
    a 2xx or 3xx status within cfg.health_timeout seconds.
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
            problem = _request_problem(cfg.health_check)
            if problem is None:
                print("  Health check passed.")
                return
        time.sleep(cfg.poll_interval)
    if cfg.health_check:
        raise TimeoutError(f"Health check failed for {timeout}s, last result: {problem}")
    print("  Container is running.")


def _request_problem(url: str) -> str | None:
    """Request the URL; return what is wrong with the answer, or None if it is fine."""
    try:
        status = requests.get(url, timeout=5).status_code
    except requests.RequestException as e:
        return type(e).__name__
    return None if status < 400 else f"HTTP {status}"
