"""Process-backed connector registrations. Owned by the Hub event loop."""
import logging
import math
import re
import time


_CLIENT_ID = re.compile(r"[0-9a-f]{32}")


def _validate_client_id(client_id):
    if not isinstance(client_id, str) or _CLIENT_ID.fullmatch(client_id) is None:
        raise ValueError("Connector client ID must be 32 lowercase hexadecimal characters")


class ConnectorLeases:
    """Each registration lasts until explicit release or confirmed process exit."""

    def __init__(self, open_process, clock=time.monotonic, grace_period=60.0):
        if not math.isfinite(grace_period) or grace_period < 0:
            raise ValueError("Shutdown grace period must be nonnegative and finite")
        self._open_process = open_process
        self._clock = clock
        self._grace_period = grace_period
        self._processes = {}
        self.on_disconnect = None
        self._empty_since = clock()
        self._closed = False

    def registered(self, client_id):
        _validate_client_id(client_id)
        return client_id in self._processes

    def register_legacy(self, client_id, pid):
        # The PID belongs to the client endpoint; confirm its creation identity
        # when opening the persistent handle, just as for a new connector.
        with self._open_process(pid, None) as ref:
            self.register(client_id, pid, ref.creation_token)

    def register(self, client_id, pid, process_token):
        if self._closed:
            raise RuntimeError("Connector registry is closed")
        _validate_client_id(client_id)
        if type(pid) is not int or not 0 < pid <= 0xFFFFFFFF:
            raise ValueError("Invalid connector PID")
        if not isinstance(process_token, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", process_token):
            raise ValueError("Invalid connector creation token")
        current = self._processes.get(client_id)
        if current is not None:
            if (current.pid, current.creation_token) != (pid, process_token):
                raise ValueError("Connector identity changed")
            return
        process = self._open_process(pid, process_token)
        try:
            if process.exited():
                raise ValueError("Connector already exited")
        except BaseException:
            process.close()
            raise
        self._processes[client_id] = process
        self._empty_since = None

    def unregister(self, client_id):
        """Repeated removal never restarts the shutdown countdown."""
        _validate_client_id(client_id)
        process = self._processes.pop(client_id, None)
        if process is None:
            return
        if not self._processes:
            self._empty_since = self._clock()
        try:
            process.close()
        finally:
            if self.on_disconnect:
                self.on_disconnect(client_id)

    def poll(self):
        """Non-blocking kernel waits, from the existing Hub supervisor only."""
        for client_id, process in list(self._processes.items()):
            try:
                exited = process.exited()
            except OSError:
                # Failure to inspect a held handle is not evidence of death.
                continue
            if exited:
                self.unregister(client_id)

    @property
    def should_exit(self):
        return self._closed or (not self._processes and
                                self._clock() >= self._empty_since + self._grace_period)

    def status(self):
        remaining = None
        if self._closed:
            remaining = 0.0
        elif not self._processes:
            remaining = max(0.0, self._empty_since + self._grace_period - self._clock())
        return {
            "lifetime": "mcp_connectors",
            "connector_count": len(self._processes),
            "connector_watch": "process",
            "lease_timeout_seconds": None,
            "shutdown_grace_seconds": self._grace_period,
            "shutdown_in_seconds": remaining,
        }

    def close(self):
        self._closed = True
        for client_id in list(self._processes):
            try:
                self.unregister(client_id)
            except Exception:
                logging.getLogger(__name__).exception("Failed to release a connector registration")
