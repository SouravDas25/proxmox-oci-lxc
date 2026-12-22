"""Waiting for Proxmox background tasks."""

import time

import requests
from proxmoxer.core import ResourceException


class TaskMixin:
    """Mixin providing task-related methods for PVEClient.

    We never cancel a task. Proxmox gives a cancelled task 5 seconds to clean up
    and then kills it, which can leave the container locked for good, or frozen
    if that happens while a backup takes its snapshot.
    """

    unfinished_task: str | None = None  # the task we stopped waiting for, if any

    def wait_for_task(self, upid: str, label: str = "task", timeout: int | None = None):
        """Wait until a task finishes.

        Raises RuntimeError if it fails, and TimeoutError if it takes longer than
        `timeout` seconds (default: cfg.poll_timeout). The task itself goes on then:
        call wait_for_unfinished_task() before doing anything else to the container.
        """
        timeout = timeout or self.cfg.poll_timeout
        self.unfinished_task = upid
        exitstatus = self._poll_task(upid, timeout)
        if exitstatus is None:
            raise TimeoutError(f"{label} is not done after {timeout}s")
        self.unfinished_task = None
        if exitstatus != "OK" and not exitstatus.startswith("WARNINGS"):
            raise RuntimeError(f"{label} failed: {exitstatus}")
        if exitstatus == "OK":
            print(f"  {label} completed OK.")
        else:
            print(f"  {label} completed with warnings: {exitstatus}")

    def wait_for_unfinished_task(self, timeout: int):
        """Let the task we stopped waiting for come to its end, whatever the outcome."""
        if self.unfinished_task is None:
            return
        print("  Waiting for the running Proxmox task to end ...")
        if self._poll_task(self.unfinished_task, timeout) is None:
            raise TimeoutError(f"The Proxmox task is still running after {timeout}s")
        self.unfinished_task = None

    def _poll_task(self, upid: str, timeout: int) -> str | None:
        """Return the exit status of a task, or None if it is still running after `timeout`."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                task = self.api.nodes(self.node).tasks(upid).status.get()
            except (requests.RequestException, ResourceException) as e:
                if isinstance(e, ResourceException) and e.status_code < 500:
                    raise
                # The task runs on the Proxmox host: losing the connection for a
                # moment doesn't stop it, and must not abort an upgrade halfway.
                print(f"  Warning: could not read the task status, retrying: {e}")
                task = {}
            if task.get("status") == "stopped":
                return task.get("exitstatus", "")
            if time.monotonic() >= deadline:
                return None
            time.sleep(self.cfg.poll_interval)
