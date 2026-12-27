"""Light stdlib stdio connector; all RenderDoc work belongs to the shared Hub."""

import http.client
import json
import math
import queue
import select
import socket
import sys
import threading
import uuid

from .config import Config
from .shared_service import ensure_service, update_connector, record_liveness


MAX_LINE = 4 * 1024 * 1024
MAX_RESPONSE = 8 * 1024 * 1024


def _valid_id(value):
    return isinstance(value, (str, int)) and not isinstance(value, bool)


def _key(value):
    return type(value), value


def _reject_constant(value):
    raise ValueError("Non-finite JSON number: " + value)


class _HubStaleError(ConnectionError):
    pass


class Relay:
    def __init__(self, config, *, request_timeout=300):
        if not math.isfinite(request_timeout) or request_timeout <= 0:
            raise ValueError("request_timeout must be positive and finite")
        self.config = config
        self.client_id = uuid.uuid4().hex
        self.request_timeout = request_timeout
        self.protocol = "2025-11-25"
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self._requests = {}
        self._connections = {}
        self._sockets = {}
        self._queued = set()
        self._cancelled_queued = set()
        # Keep ensure and record publication in the same order across workers;
        # otherwise a delayed old instance could replace a restarted Hub.
        self._startup_lock = threading.Lock()
        self._record = None
        self._pool = {}

    def queue_request(self, message):
        if isinstance(message, dict) and "id" in message and _valid_id(message["id"]):
            with self._lock:
                self._queued.add(_key(message["id"]))

    def abandon_queued(self, message):
        if isinstance(message, dict) and "id" in message and _valid_id(message["id"]):
            with self._lock:
                key = _key(message["id"])
                self._queued.discard(key)
                self._cancelled_queued.discard(key)

    def cancel(self, request_id):
        if not _valid_id(request_id):
            return
        key = _key(request_id)
        with self._lock:
            cancelled = self._requests.get(key)
            if cancelled is not None:
                cancelled.set()
            elif key in self._queued:
                self._cancelled_queued.add(key)
            active = self._sockets.get(key)
            connection = self._connections.get(key)
        if active is not None:
            try:
                active.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if connection is not None:
            if connection.sock is not None:
                try:
                    connection.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            connection.close()

    def close(self):
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()
            requests = [key[1] for key in self._requests]
            self._queued.clear()
            self._cancelled_queued.clear()
        for request_id in requests:
            self.cancel(request_id)
        with self._lock:
            pooled = [c for bucket in self._pool.values() for c in bucket]
            self._pool.clear()
            record, self._record = self._record, None
        for connection in pooled:
            connection.close()
        if record is not None:
            self._release(record)

    def _release(self, record):
        try:
            update_connector(record, self.client_id, release=True)
        except (OSError, ValueError, RuntimeError, http.client.HTTPException):
            # If the Hub is still running, it also observes process exit.
            pass

    def _remember_service(self, record):
        with self._lock:
            if not self._closed.is_set():
                self._record = record
                return
        # A slow registration can finish after close has already run.
        self._release(record)

    def _forward(self, message, record, cancelled):
        port, token = record.get("port"), record.get("token")
        if (isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535
                or not isinstance(token, str) or not token):
            raise ValueError("Invalid private Hub connection record")
        relay = self
        key = _key(message["id"])

        class Connection(http.client.HTTPConnection):
            def connect(self):
                try:
                    super().connect()
                except ConnectionRefusedError as exc:
                    # No bytes were sent. It is safe to find a replacement Hub.
                    raise _HubStaleError(str(exc)) from exc
                self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                with relay._lock:
                    relay._sockets[key] = self.sock
                    aborted = relay._closed.is_set() or cancelled.is_set()
                if aborted:
                    self.close()
                    raise RuntimeError("Request cancelled before transmission")

        pool_key = (port, token)
        with self._lock:
            if self._closed.is_set() or cancelled.is_set():
                raise RuntimeError("Request cancelled before transmission")
            bucket = self._pool.get(pool_key, [])
            # An idle HTTP connection with readable bytes is no longer clean
            # (typically EOF). Discard it *before* sending an operation.
            while bucket:
                connection = bucket.pop()
                sock = connection.sock
                if sock is not None and not select.select([sock], [], [], 0)[0]:
                    break
                connection.close()
            else:
                connection = Connection("127.0.0.1", port, timeout=self.request_timeout)
            self._connections[key] = connection
        connection._pool_key = pool_key
        response = None
        stale = False
        try:
            body = json.dumps(message, ensure_ascii=False, allow_nan=False).encode("utf-8")
            connection.request("POST", "/mcp", body=body, headers={
                "Connection": "keep-alive", "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": self.protocol, "Authorization": "Bearer " + token,
                "X-Fusion-Client": self.client_id,
            })
            response = connection.getresponse()
            payload = response.read(MAX_RESPONSE + 1)
            if len(payload) > MAX_RESPONSE:
                raise RuntimeError("Shared MCP response exceeded 8 MiB")
            if response.status in (403, 409):
                stale = True
                raise _HubStaleError("Shared MCP Hub connection is stale")
            if response.status != 200:
                raise RuntimeError("Shared MCP Hub returned HTTP " + str(response.status))
            result = json.loads(payload, parse_constant=_reject_constant)
            if (not isinstance(result, dict) or result.get("jsonrpc") != "2.0"
                    or ("result" in result) == ("error" in result)
                    or type(result.get("id")) is not type(message["id"]) or result.get("id") != message["id"]):
                raise RuntimeError("Shared MCP returned an invalid or mismatched response")
            return result
        finally:
            with self._lock:
                if self._connections.get(key) is connection:
                    self._connections.pop(key, None)
                    self._sockets.pop(key, None)
            reusable = (response is not None and response.status == 200 and not stale
                        and not response.will_close and not cancelled.is_set() and not self._closed.is_set())
            if response is not None:
                response.close()
            if reusable:
                with self._lock:
                    bucket = self._pool.setdefault(connection._pool_key, [])
                    if len(bucket) < 4:
                        bucket.append(connection)
                    else:
                        connection.close()
            else:
                connection.close()

    def handle(self, message):
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)
                or "id" in message and not _valid_id(message["id"])):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid JSON-RPC request"}}
        if not isinstance(message.get("params", {}), dict):
            return ({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32602, "message": "params must be an object"}}
                    if "id" in message else None)
        if "id" not in message:
            if message["method"] == "notifications/cancelled":
                self.cancel(message.get("params", {}).get("requestId"))
            # The Hub uses stateless requests, so initialized/other session
            # notifications have no process-wide side effects to forward.
            return None
        request_id = message["id"]
        key = _key(request_id)
        cancelled = threading.Event()
        with self._lock:
            self._queued.discard(key)
            if key in self._cancelled_queued:
                self._cancelled_queued.discard(key)
                return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32800, "message": "Request cancelled before execution"}}
            if self._closed.is_set():
                return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32000, "message": "Connector is closing"}}
            if key in self._requests:
                return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32600, "message": "Request ID is already in flight"}}
            self._requests[key] = cancelled
        try:
            with self._lock:
                record = self._record
            if record is None:
                with self._startup_lock:
                    if self._closed.is_set() or cancelled.is_set():
                        raise RuntimeError("Request cancelled before Hub startup")
                    record = self._record
                    if record is None:
                        record = ensure_service(self.config, client_id=self.client_id)
                        self._remember_service(record)
            if self._closed.is_set() or cancelled.is_set():
                raise RuntimeError("Request cancelled before transmission")
            try:
                result = self._forward(message, record, cancelled)
            except _HubStaleError:
                if cancelled.is_set() or self._closed.is_set():
                    raise
                stale_key = (record.get("port"), record.get("token"))
                with self._lock:
                    stale_connections = self._pool.pop(stale_key, [])
                for connection in stale_connections: connection.close()
                with self._startup_lock:
                    record = ensure_service(self.config, client_id=self.client_id)
                    self._remember_service(record)
                result = self._forward(message, record, cancelled)
            except (OSError, http.client.HTTPException):
                # A lost response is ambiguous, even on a reused socket. Never
                # replay an export. Rediscover on the next caller request.
                if record_liveness(self.config, record) == "dead":
                    with self._lock:
                        if self._record is record:
                            self._record = None
                raise
            if message["method"] == "initialize" and isinstance(result.get("result"), dict):
                protocol = result["result"].get("protocolVersion")
                if isinstance(protocol, str):
                    self.protocol = protocol
            return result
        except (OSError, ValueError, RuntimeError, http.client.HTTPException) as exc:
            aborted = cancelled.is_set() or self._closed.is_set()
            # Do not include local filesystem paths, tokens or backend internals
            # in a wire failure; detailed Hub startup errors go to local stderr.
            if not aborted:
                print("Fusion connector: " + str(exc), file=sys.stderr)
            return {"jsonrpc": "2.0", "id": request_id, "error": {
                "code": -32800 if aborted else -32000,
                "message": "Request cancelled" if aborted else "Shared Hub connection lost; check any export destination before retrying",
            }}
        finally:
            with self._lock:
                self._requests.pop(key, None)


def main():
    relay = Relay(Config.from_environment())
    incoming = queue.Queue(maxsize=64)
    output_lock = threading.Lock()
    output_closed = threading.Event()

    def write(result):
        if result is None or output_closed.is_set():
            return
        try:
            with output_lock:
                # MCP stdio is UTF-8, independent of the Windows pipe encoding.
                sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))
                sys.stdout.buffer.flush()
        except (OSError, ValueError):
            output_closed.set()
            relay.close()

    def worker():
        while True:
            message = incoming.get()
            try:
                if message is None:
                    return
                write(relay.handle(message))
            finally:
                incoming.task_done()

    workers = [threading.Thread(target=worker, daemon=True, name="fusion-connector") for _ in range(4)]
    for thread in workers:
        thread.start()
    try:
        while not output_closed.is_set():
            line = sys.stdin.buffer.readline(MAX_LINE + 1)
            if not line:
                break
            if len(line) > MAX_LINE:
                write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "MCP input exceeds 4 MiB"}})
                # Finish this oversized line before parsing the next request.
                while line and not line.endswith(b"\n"):
                    line = sys.stdin.buffer.readline(MAX_LINE + 1)
                continue
            try:
                message = json.loads(line, parse_constant=_reject_constant)
            except (ValueError, UnicodeError):
                write({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON"}})
                continue
            if isinstance(message, dict) and "id" not in message:
                write(relay.handle(message))
                continue
            relay.queue_request(message)
            try:
                incoming.put_nowait(message)
            except queue.Full:
                relay.abandon_queued(message)
                write({"jsonrpc": "2.0", "id": message.get("id") if isinstance(message, dict) else None,
                       "error": {"code": -32000, "message": "Connector request queue is full"}})
    finally:
        relay.close()
        # Workers are daemon threads; bounded socket cancellation does not keep
        # this lightweight process alive after the host closes its pipe.
        for _ in workers:
            try:
                incoming.put_nowait(None)
            except queue.Full:
                break


if __name__ == "__main__":
    main()
