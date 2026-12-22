"""Waiting for Proxmox background tasks."""

import time

import requests
from proxmoxer.core import ResourceException

CANCEL_TIMEOUT = 30


class TaskMixin:
    """Mixin providing task-related methods for PVEClient."""

    def wait_for_task(self, upid: str, label: str = "task", timeout: int | None = None):
        """Wait until a task finishes.

        Raises RuntimeError if it fails, and TimeoutError if it takes longer than
        `timeout` seconds (default: cfg.poll_timeout). If we stop waiting before
        it is done, the task is cancelled: left alone it would keep the container
        locked, and block putting the old one back.
        """
        timeout = timeout or self.cfg.poll_timeout
        try:
            exitstatus = self._poll_task(upid, timeout)
        except BaseException:  # also Ctrl-C and SIGTERM
            print(f"  {label} was interrupted, cancelling it ...")
            self._cancel_task(upid)
            raise
        if exitstatus is None:
            print(f"  {label} took longer than {timeout}s, cancelling it ...")
            exitstatus = self._cancel_task(upid)
            if not _succeeded(exitstatus):
                raise TimeoutError(f"{label} timed out after {timeout}s")
        if not _succeeded(exitstatus):
            raise RuntimeError(f"{label} failed: {exitstatus}")
        if exitstatus == "OK":
            print(f"  {label} completed OK.")
        else:
            print(f"  {label} completed with warnings: {exitstatus}")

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

    def _cancel_task(self, upid: str) -> str | None:
        """Cancel a task and return its exit status: "OK" if it had just finished after all."""
        try:
            self.api.nodes(self.node).tasks(upid).delete()
            return self._poll_task(upid, CANCEL_TIMEOUT)
        except Exception as e:
            print(f"  Warning: could not cancel the task: {e}")
            return None


def _succeeded(exitstatus: str | None) -> bool:
    return exitstatus is not None and (exitstatus == "OK" or exitstatus.startswith("WARNINGS"))
