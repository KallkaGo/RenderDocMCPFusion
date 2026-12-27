"""File-based client for the qrenderdoc live bridge."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import tempfile
import time
import uuid
import socket
import struct
import threading
from typing import Any


HEARTBEAT_STALE_SECONDS = 2.0


class LiveBridgeError(RuntimeError):
    """Raised when the live qrenderdoc bridge cannot be reached."""

class _TcpTransportError(LiveBridgeError):
    pass


@dataclass(frozen=True, slots=True)
class LiveBridgeInstance:
    bridge_id: str
    ipc_dir: Path
    requests_dir: Path
    responses_dir: Path
    heartbeat_file: Path
    info_file: Path
    heartbeat_age: float
    info: dict[str, Any]

    @property
    def supports_inline_capture_check(self) -> bool:
        return bool(self.info.get("inline_capture_check") or (self.info.get("transport") or {}).get("protocol", 0) >= 2)


class LiveBridgeClient:
    def __init__(self, timeout: float = 20.0, bridge_id: str | None = None) -> None:
        self.timeout = timeout
        self.bridge_id = (
            bridge_id
            or os.environ.get("RENDERDOC_FUSION_WINDOW_ID")
            or os.environ.get("RENDERDOC_FUSION_BRIDGE_ID")
        )
        self.ipc_dir = Path(os.environ.get("RENDERDOC_FUSION_IPC_DIR") or (Path(tempfile.gettempdir()) / "renderdoc_mcp_fusion"))
        self.requests_dir = self.ipc_dir / "requests"
        self.responses_dir = self.ipc_dir / "responses"
        self.heartbeat_file = self.ipc_dir / "heartbeat"
        self._tcp = {}
        self._tcp_lock = threading.Lock()
        self._instance_cache: dict[str, LiveBridgeInstance] = {}
        self._instance_lock = threading.Lock()

    @property
    def instances_dir(self) -> Path:
        return self.ipc_dir / "instances"

    def available(self, bridge_id: str | None = None) -> bool:
        try:
            if bridge_id or self.bridge_id:
                self._select_instance(bridge_id)
                return True
            return bool(self.list_instances())
        except LiveBridgeError:
            return False

    def list_instances(self) -> list[LiveBridgeInstance]:
        instances: list[LiveBridgeInstance] = []

        legacy = self._instance_from_paths(
            bridge_id="legacy",
            ipc_dir=self.ipc_dir,
            requests_dir=self.requests_dir,
            responses_dir=self.responses_dir,
            heartbeat_file=self.heartbeat_file,
            info_file=self.ipc_dir / "info.json",
        )
        if legacy is not None:
            instances.append(legacy)

        try:
            children = list(self.instances_dir.iterdir())
        except OSError:
            children = []

        for child in children:
            if not child.is_dir():
                continue
            instance = self._instance_from_paths(
                bridge_id=child.name,
                ipc_dir=child,
                requests_dir=child / "requests",
                responses_dir=child / "responses",
                heartbeat_file=child / "heartbeat",
                info_file=child / "info.json",
            )
            if instance is not None:
                instances.append(instance)

        instances.sort(key=lambda item: float(item.info.get("updated_at") or 0.0), reverse=True)
        return instances

    def list_session_instances(self) -> list[LiveBridgeInstance]:
        """Find bridges left in private session directories by earlier Hubs."""
        try:
            sessions = list((self.ipc_dir / "sessions").iterdir())
        except OSError:
            return []
        instances: list[LiveBridgeInstance] = []
        for session in sessions:
            if not session.is_dir():
                continue
            try:
                children = list((session / "instances").iterdir())
            except OSError:
                continue
            for child in children:
                if not child.is_dir():
                    continue
                instance = self._instance_from_paths(
                    bridge_id=child.name, ipc_dir=child,
                    requests_dir=child / "requests", responses_dir=child / "responses",
                    heartbeat_file=child / "heartbeat", info_file=child / "info.json")
                if instance is not None:
                    instances.append(instance)
        return instances

    def list_windows(self) -> dict[str, Any]:
        windows = [self._window_summary(instance) for instance in self.list_instances()]
        return {
            "ok": True,
            "mode": "summary",
            "data": {
                "count": len(windows),
                "windows": windows,
            },
            "err": None,
            "meta": {"cap": None, "truncated": False},
        }

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        bridge_id: str | None = None,
        window_id: str | None = None,
        process_exited=None,
        expected_capture_path=None,
        *,
        bound_instance: LiveBridgeInstance | None = None,
    ) -> Any:
        requested = window_id or bridge_id or self.bridge_id
        instance = bound_instance
        if instance is None:
            with self._instance_lock:
                instance = self._instance_cache.get(requested) if requested else None
        elif (window_id or bridge_id) not in (None, instance.bridge_id):
            raise LiveBridgeError("The bound GUI window does not match the requested ID")
        if instance is not None and process_exited is not None:
            try:
                if process_exited():
                    if bound_instance is None:
                        with self._instance_lock:
                            self._instance_cache.pop(requested, None)
                    raise LiveBridgeError("The selected qrenderdoc process exited")
            except OSError:
                pass
        if instance is None:
            instance = self._select_instance(requested)
            with self._instance_lock:
                self._instance_cache[requested or instance.bridge_id] = instance

        request_id = str(uuid.uuid4())
        request_file = self._request_file(request_id, instance)
        response_file = self._response_file(request_id, instance)

        payload = {
            "id": request_id,
            "method": method,
            "params": params or {},
        }
        if expected_capture_path is not None:
            payload["expected_capture_path"] = expected_capture_path

        transport = instance.info.get("transport")
        if isinstance(transport, dict):
            try:
                host, port, token = transport.get("host"), int(transport.get("port")), transport.get("token")
                if host != "127.0.0.1" or not 1 <= port <= 65535 or not isinstance(token, str) or not token:
                    raise ValueError("invalid transport")
                return self._call_tcp(instance, payload, host, port, token, process_exited)
            except _TcpTransportError:
                self._drop_tcp(instance)
                # A bound request may already have run. Do not rediscover a
                # window or send the operation twice after losing its reply.
                if bound_instance is not None:
                    raise
                with self._instance_lock:
                    self._instance_cache.pop(requested or instance.bridge_id, None)
                instance = self._select_instance(requested)
                with self._instance_lock:
                    self._instance_cache[requested or instance.bridge_id] = instance
                transport = instance.info.get("transport")
                if isinstance(transport, dict):
                    host, port, token = transport.get("host"), int(transport.get("port")), transport.get("token")
                    if host != "127.0.0.1" or not 1 <= int(port) <= 65535 or not isinstance(token, str) or not token:
                        raise LiveBridgeError("invalid transport")
                    try:
                        return self._call_tcp(instance, payload, host, int(port), token, process_exited)
                    except _TcpTransportError as exc:
                        raise LiveBridgeError(str(exc)) from exc

        self._safe_remove(response_file)
        self._write_json_atomic(request_file, payload)

        start = time.time()
        while time.time() - start < self.timeout:
            if process_exited is not None:
                try:
                    exited = process_exited()
                except OSError:
                    exited = False
                if exited:
                    self._safe_remove(request_file)
                    raise LiveBridgeError("The selected qrenderdoc process exited")
            if response_file.exists():
                raw = self._read_json_retry(response_file)
                self._safe_remove(response_file)
                if "error" in raw:
                    err = raw["error"]
                    raise LiveBridgeError("{}: {}".format(err.get("code"), err.get("message")))
                return raw.get("result")
            time.sleep(0.005 if time.time()-start < .05 else .01 if time.time()-start < .2 else .025 if time.time()-start < 1 else .05)

        self._safe_remove(request_file)
        raise LiveBridgeError("Timed out waiting for live bridge response")

    def _call_tcp(self, instance, payload, host, port, token, process_exited=None):
        key = (instance.bridge_id, host, port, token)
        with self._tcp_lock:
            sock = self._tcp.get(key)
            if sock is None:
                try: sock = socket.create_connection((host, port), timeout=self.timeout)
                except (OSError, TimeoutError) as exc: raise _TcpTransportError(str(exc)) from exc
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1); sock.settimeout(0.5)
                self._tcp[key] = sock
            body = dict(payload); body["token"] = token
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            try:
                sock.sendall(struct.pack("!I", len(raw)) + raw)
                head = self._recv_exact(sock, 4, instance, self.timeout, process_exited)
            except (OSError, TimeoutError, ConnectionError) as exc:
                raise _TcpTransportError(str(exc)) from exc
            size = struct.unpack("!I", head)[0]
            if size > 64 * 1024 * 1024: raise LiveBridgeError("Invalid bridge response")
            try: result = json.loads(self._recv_exact(sock, size, instance, self.timeout, process_exited).decode("utf-8"))
            except (OSError, TimeoutError, ConnectionError, json.JSONDecodeError) as exc:
                raise _TcpTransportError(str(exc)) from exc
        if "error" in result:
            err = result["error"]; raise LiveBridgeError("{}: {}".format(err.get("code"), err.get("message")))
        return result.get("result")

    @staticmethod
    def _recv_exact(sock, size, instance=None, timeout=60, process_exited=None):
        data = bytearray()
        started = time.time()
        while len(data) < size:
            if process_exited is not None and process_exited():
                raise LiveBridgeError("The selected qrenderdoc process exited")
            if time.time() - started >= timeout: raise TimeoutError("bridge response timeout")
            try: chunk = sock.recv(size-len(data))
            except socket.timeout:
                continue
            if not chunk: raise ConnectionError("bridge disconnected")
            data.extend(chunk)
        return bytes(data)

    def _drop_tcp(self, instance):
        with self._tcp_lock:
            for key in list(self._tcp):
                if key[0] == instance.bridge_id:
                    try: self._tcp[key].close()
                    except OSError: pass
                    del self._tcp[key]

    def supports_inline_capture_check(self, bridge_id=None, window_id=None):
        try:
            requested = window_id or bridge_id or self.bridge_id
            with self._instance_lock: instance = self._instance_cache.get(requested)
            if instance is None:
                instance = self._select_instance(requested)
                with self._instance_lock: self._instance_cache[requested or instance.bridge_id] = instance
            return instance.supports_inline_capture_check
        except LiveBridgeError: return False

    def is_connected(self, bridge_id=None, window_id=None):
        wanted = window_id or bridge_id
        return any(not wanted or key[0] == wanted for key in self._tcp)

    def close(self):
        with self._tcp_lock:
            for sock in self._tcp.values():
                try: sock.close()
                except OSError: pass
            self._tcp.clear()
        with self._instance_lock:
            self._instance_cache.clear()

    def _select_instance(self, bridge_id: str | None = None) -> LiveBridgeInstance:
        requested = bridge_id or self.bridge_id
        instances = self.list_instances()

        if requested:
            for instance in instances:
                aliases = {
                    instance.bridge_id,
                    str(instance.info.get("bridge_id") or ""),
                    str(instance.info.get("window_id") or ""),
                }
                if requested in aliases:
                    return instance
            raise LiveBridgeError("Live qrenderdoc bridge not found: {}".format(requested))

        if len(instances) == 1:
            return instances[0]
        if not instances:
            raise LiveBridgeError("Live qrenderdoc bridge is not available")

        ids = ", ".join(instance.bridge_id for instance in instances)
        raise LiveBridgeError(
            "Multiple live qrenderdoc bridges are available; pass window_id. Active window_ids: {}".format(ids)
        )

    def _instance_from_paths(
        self,
        bridge_id: str,
        ipc_dir: Path,
        requests_dir: Path,
        responses_dir: Path,
        heartbeat_file: Path,
        info_file: Path,
    ) -> LiveBridgeInstance | None:
        # Older installed bridges updated heartbeat by truncating it first.
        # A simultaneous read must not report a working window as missing.
        ts = None
        for attempt in range(3):
            try:
                ts = float(heartbeat_file.read_text(encoding="utf-8").strip())
                break
            except (OSError, ValueError):
                if attempt < 2:
                    time.sleep(0.01)
        if ts is None:
            return None

        heartbeat_age = time.time() - ts
        if heartbeat_age >= HEARTBEAT_STALE_SECONDS:
            return None

        try:
            # Identity is atomically replaced too; use the same bounded reader
            # as responses so a brief Windows sharing conflict keeps it visible.
            info = self._read_json_retry(info_file)
        except (OSError, ValueError):
            return None
        # A heartbeat can precede the first info write (including with older
        # bridges). Keep startup polling until process identity is available.
        if not isinstance(info, dict):
            return None
        pid = info.get("pid")
        if isinstance(pid, bool) or not isinstance(pid, int) or not 0 < pid <= 0xFFFFFFFF:
            return None

        instance_id = str(info.get("window_id") or info.get("bridge_id") or bridge_id)
        return LiveBridgeInstance(
            bridge_id=instance_id,
            ipc_dir=ipc_dir,
            requests_dir=requests_dir,
            responses_dir=responses_dir,
            heartbeat_file=heartbeat_file,
            info_file=info_file,
            heartbeat_age=heartbeat_age,
            info=info,
        )

    @staticmethod
    def _window_summary(instance: LiveBridgeInstance) -> dict[str, Any]:
        info = instance.info
        summary: dict[str, Any] = {
            "window_id": instance.bridge_id,
            "bridge_id": instance.bridge_id,
            "pid": info.get("pid"),
            "loaded": bool(info.get("loaded", False)),
            "capture_path": info.get("capture_path"),
            "api": info.get("api"),
            "started_at": info.get("started_at"),
            "updated_at": info.get("updated_at"),
            "heartbeat_age_seconds": round(instance.heartbeat_age, 3),
        }
        if info.get("status_error"):
            summary["status_error"] = info.get("status_error")
        return summary

    def _request_file(self, request_id: str, instance: LiveBridgeInstance | None = None) -> Path:
        requests_dir = instance.requests_dir if instance is not None else self.requests_dir
        return requests_dir / f"{request_id}.json"

    def _response_file(self, request_id: str, instance: LiveBridgeInstance | None = None) -> Path:
        responses_dir = instance.responses_dir if instance is not None else self.responses_dir
        return responses_dir / f"{request_id}.json"

    @staticmethod
    def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        temp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(temp_path, path)

    @staticmethod
    def _safe_remove(path: Path) -> None:
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass

    @staticmethod
    def _read_json_retry(path: Path) -> Any:
        last_error: json.JSONDecodeError | PermissionError | None = None
        for _ in range(5):
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, PermissionError) as exc:
                # Windows can briefly deny sharing while a response is being
                # published or inspected. Keep the existing bounded retry;
                # persistent permission errors must still reach the caller.
                last_error = exc
                time.sleep(0.05)
        if last_error is not None:
            raise last_error
        return json.loads(path.read_text(encoding="utf-8"))
