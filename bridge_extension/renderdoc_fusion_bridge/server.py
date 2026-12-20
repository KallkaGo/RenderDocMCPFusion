"""File-based local bridge server for qrenderdoc extension mode."""

import json
import os
import shutil
import tempfile
import threading
import time
import traceback
import uuid

try:
    import hmac
    import secrets
    import socket
    import struct
except ImportError:  # pragma: no cover - stripped embedded Python without _socket
    hmac = None
    secrets = None
    socket = None
    struct = None

try:
    from PySide2.QtCore import QObject, QTimer
except ImportError:  # pragma: no cover - exercised in RenderDuck without PySide2
    QObject = object
    QTimer = None

IPC_DIR = os.environ.get("RENDERDOC_FUSION_IPC_DIR") or os.path.join(tempfile.gettempdir(), "renderdoc_mcp_fusion")
INSTANCES_DIR = os.path.join(IPC_DIR, "instances")
STALE_INSTANCE_SECONDS = 60.0


def _process_exited(pid):
    """Confirm a dead Windows owner; all uncertain inspection results retain it."""
    if isinstance(pid, bool) or not isinstance(pid, int) or not 0 < pid <= 0xFFFFFFFF:
        return None
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x00100000, False, pid)
        if not handle:
            return True if ctypes.get_last_error() == 87 else None
        try:
            result = kernel.WaitForSingleObject(handle, 0)
            return True if result == 0 else False if result == 258 else None
        finally:
            kernel.CloseHandle(handle)
    except (OSError, AttributeError):
        return None


class BridgeServer(QObject):
    """Simple polling bridge server for qrenderdoc extension mode."""

    def __init__(self, handler, parent=None, bridge_id=None):
        if QTimer is not None:
            super().__init__(parent)
        self.handler = handler
        self.bridge_id = bridge_id or "{}-{}".format(os.getpid(), uuid.uuid4().hex[:8])
        self.started_at = time.time()
        self.instance_dir = os.path.join(INSTANCES_DIR, self.bridge_id)
        self.requests_dir = os.path.join(self.instance_dir, "requests")
        self.responses_dir = os.path.join(self.instance_dir, "responses")
        self.heartbeat_file = os.path.join(self.instance_dir, "heartbeat")
        self.info_file = os.path.join(self.instance_dir, "info.json")
        self._timer = None
        self._thread = None
        self._heartbeat_thread = None
        self._stop_event = threading.Event()
        self._running = False
        self._identity_ready = False
        self._heartbeat_lock = threading.Lock()
        self._dispatch_lock = threading.Lock()
        self._tcp_server = None
        self._tcp_thread = None
        self._tcp_token = None
        self._tcp_port = None
        self._last_liveness_state = None
        os.makedirs(IPC_DIR, exist_ok=True)
        os.makedirs(INSTANCES_DIR, exist_ok=True)
        os.makedirs(self.requests_dir, exist_ok=True)
        os.makedirs(self.responses_dir, exist_ok=True)

    def start(self):
        self._running = True
        self._stop_event.clear()
        self._identity_ready = False
        self._cleanup_instance_files()
        self._cleanup_stale_instances()
        self._tcp_server = None
        self._tcp_thread = None
        self._tcp_token = None
        self._tcp_port = None
        if socket is not None and struct is not None and hmac is not None:
            server = None
            try:
                self._tcp_token = secrets.token_hex(32) if secrets is not None else os.urandom(32).hex()
                server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    try:
                        server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    except OSError:
                        pass
                else:
                    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                server.bind(("127.0.0.1", 0))
                server.listen(8)
                server.settimeout(0.25)
                self._tcp_server = server
                self._tcp_port = server.getsockname()[1]
                self._tcp_thread = threading.Thread(target=self._tcp_main, name="renderdoc_mcp_tcp", daemon=True)
                self._tcp_thread.start()
            except OSError:
                if server is not None:
                    try:
                        server.close()
                    except OSError:
                        pass
                self._tcp_server = None
                self._tcp_port = None
                self._tcp_token = None
        self._write_liveness(force=True)
        self._heartbeat_thread = threading.Thread(target=self._heartbeat_main,
                                                  name="renderdoc_mcp_heartbeat", daemon=True)
        self._heartbeat_thread.start()
        poll_ms = 100 if self._tcp_server is not None else 15
        if QTimer is not None:
            self._timer = QTimer(self)
            self._timer.timeout.connect(self._poll)
            self._timer.start(poll_ms)
        else:
            self._thread = threading.Thread(target=self._thread_main, name="renderdoc_mcp_bridge", daemon=True)
            self._thread.start()
        return True

    def stop(self):
        with self._heartbeat_lock:
            self._running = False
            self._stop_event.set()
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        if self._heartbeat_thread is not None:
            self._heartbeat_thread.join(timeout=1.0)
            self._heartbeat_thread = None
        if self._tcp_server is not None:
            try: self._tcp_server.close()
            except OSError: pass
            self._tcp_server = None
        if self._tcp_thread is not None:
            self._tcp_thread.join(timeout=1.0); self._tcp_thread = None
        self._cleanup_instance_dir()

    def _thread_main(self):
        interval = 0.1 if self._tcp_server is not None else 0.015
        while not self._stop_event.is_set():
            self._poll()
            self._stop_event.wait(interval)

    def _tcp_main(self):
        while not self._stop_event.is_set() and self._tcp_server is not None:
            try: conn, _ = self._tcp_server.accept()
            except socket.timeout: continue
            except OSError: break
            threading.Thread(target=self._tcp_client, args=(conn,), daemon=True).start()

    def _tcp_client(self, conn):
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            while not self._stop_event.is_set():
                head = self._recv_exact(conn, 4)
                if not head: return
                size = struct.unpack("!I", head)[0]
                if size > 64 * 1024 * 1024: return
                raw = self._recv_exact(conn, size)
                if not raw: return
                request = json.loads(raw.decode("utf-8"))
                if not hmac.compare_digest(str(request.get("token", "")), str(self._tcp_token or "")): return
                request.pop("token", None)
                try:
                    with self._dispatch_lock:
                        if QTimer is not None:
                            helper = getattr(self.handler, "_qt_helper", None)
                            invoke = getattr(helper, "InvokeOntoUIThread", None)
                            if callable(invoke):
                                response = invoke(lambda: self.handler.handle(request))
                            else:
                                response = self.handler.handle(request)
                        else:
                            response = self.handler.handle(request)
                    self._write_liveness()
                except Exception as exc:
                    response = {"id": request.get("id"), "error": {"code":"internal_error", "message":str(exc)}}
                body = json.dumps(response, ensure_ascii=False, default=str).encode("utf-8")
                conn.sendall(struct.pack("!I", len(body)) + body)
        except (OSError, ValueError, json.JSONDecodeError):
            return
        finally:
            try: conn.close()
            except OSError: pass

    @staticmethod
    def _recv_exact(conn, size):
        data = bytearray()
        while len(data) < size:
            chunk = conn.recv(size - len(data))
            if not chunk: return None
            data.extend(chunk)
        return bytes(data)

    def _heartbeat_main(self):
        while not self._stop_event.is_set():
            with self._heartbeat_lock:
                if self._running and self._identity_ready:
                    self._write_heartbeat(self.heartbeat_file)
            self._stop_event.wait(0.25)

    def _cleanup_instance_files(self):
        for path in (self.heartbeat_file, self.info_file):
            self._safe_remove(path)
        for directory in (self.requests_dir, self.responses_dir):
            try:
                for name in os.listdir(directory):
                    path = os.path.join(directory, name)
                    if os.path.isfile(path):
                        os.remove(path)
            except OSError:
                pass

    def _cleanup_instance_dir(self):
        try:
            shutil.rmtree(self.instance_dir)
        except OSError:
            self._cleanup_instance_files()

    def _cleanup_stale_instances(self):
        try:
            names = os.listdir(INSTANCES_DIR)
        except OSError:
            return
        now = time.time()
        for name in names:
            if name == self.bridge_id:
                continue
            instance_dir = os.path.join(INSTANCES_DIR, name)
            heartbeat_file = os.path.join(instance_dir, "heartbeat")
            try:
                with open(heartbeat_file, "r", encoding="utf-8") as handle:
                    heartbeat = float(handle.read().strip())
            except (OSError, ValueError):
                try:
                    heartbeat = os.path.getmtime(instance_dir)
                except OSError:
                    continue
            if now - heartbeat > STALE_INSTANCE_SECONDS:
                # Slow replay can prevent heartbeat updates. Delete only when
                # the owner is confirmed dead, never by age alone.
                try:
                    with open(os.path.join(instance_dir, "info.json"), "r", encoding="utf-8") as handle:
                        info = json.load(handle)
                    if not isinstance(info, dict) or _process_exited(info.get("pid")) is not True:
                        continue
                except (OSError, ValueError, TypeError):
                    continue
                try:
                    shutil.rmtree(instance_dir)
                except OSError:
                    pass

    @staticmethod
    def _safe_remove(path):
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass

    @staticmethod
    def _write_json_atomic(path, payload):
        temp_path = "{}.{}.tmp".format(path, uuid.uuid4().hex)
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, default=str)
            handle.flush()
        os.replace(temp_path, path)

    def _next_request_file(self):
        try:
            items = [
                os.path.join(self.requests_dir, name)
                for name in os.listdir(self.requests_dir)
                if name.endswith(".json")
            ]
        except OSError:
            return None
        if not items:
            return None
        items.sort(key=lambda path: os.path.getmtime(path))
        return items[0]

    def _instance_info(self):
        info = {
            "window_id": self.bridge_id,
            "bridge_id": self.bridge_id,
            "pid": os.getpid(),
            "started_at": self.started_at,
            "updated_at": time.time(),
            "inline_capture_check": True,
        }
        describe = getattr(self.handler, "describe_instance", None)
        if callable(describe):
            details = describe() or {}
            info.update(details)
        if getattr(self, "_tcp_port", None) and getattr(self, "_tcp_token", None):
            info["transport"] = {"protocol": 2, "kind": "tcp", "host": "127.0.0.1", "port": self._tcp_port, "token": self._tcp_token}
        return info

    def _write_liveness(self, force=False):
        # Publish identity before advertising readiness. If this write fails,
        # do not publish a fresh heartbeat for an undiscoverable instance.
        info = self._instance_info()
        state = (info.get("loaded"), info.get("capture_path"), info.get("api"))
        if not (force or not getattr(self, "_identity_ready", False) or not os.path.exists(self.info_file) or state != getattr(self, "_last_liveness_state", None)):
            return
        try:
            self._write_json_atomic(self.info_file, info)
        except OSError:
            self._identity_ready = False
            return
        self._identity_ready = True
        self._last_liveness_state = state
        BridgeServer._write_heartbeat(self.heartbeat_file)

    @staticmethod
    def _write_heartbeat(path):
        try:
            temporary = "{}.{}.tmp".format(path, uuid.uuid4().hex)
            with open(temporary, "w", encoding="utf-8") as handle:
                handle.write(str(time.time()))
            os.replace(temporary, path)
        except OSError:
            BridgeServer._safe_remove(temporary)

    def _poll(self):
        if not self._running:
            return
        self._write_liveness()
        request_file = self._next_request_file()
        if request_file is None:
            return

        try:
            with open(request_file, "r", encoding="utf-8") as handle:
                request = json.load(handle)
            os.remove(request_file)

            try:
                with self._dispatch_lock:
                    response = self.handler.handle(request)
            except Exception as exc:  # pragma: no cover - runtime safety
                traceback.print_exc()
                response = {
                    "id": request.get("id"),
                    "error": {
                        "code": "internal_error",
                        "message": str(exc),
                    },
                }

            response_id = request.get("id")
            if response_id:
                response_file = os.path.join(self.responses_dir, "{}.json".format(response_id))
            else:
                response_file = os.path.join(self.responses_dir, "unknown.json")

            # Publish the updated capture state before the response is visible.
            self._write_liveness()
            self._write_json_atomic(response_file, response)
        except Exception:  # pragma: no cover - runtime safety
            traceback.print_exc()
