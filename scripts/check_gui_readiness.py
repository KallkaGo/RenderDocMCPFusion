"""Regression checks for GUI discovery and already selected sessions."""
import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from renderdoc_mcp_fusion.config import Config
from renderdoc_mcp_fusion.errors import FusionError
from renderdoc_mcp_fusion.gui import GuiBackend
from renderdoc_mcp_fusion.router import Router
from vendor.gui_client import LiveBridgeClient

# Load only the IPC server; the bridge package imports RenderDoc's embedded API.
spec = importlib.util.spec_from_file_location(
    "readiness_bridge_server", ROOT / "bridge_extension/renderdoc_fusion_bridge/server.py")
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


def client_at(directory):
    client = LiveBridgeClient()
    client.ipc_dir = directory
    client.requests_dir = directory / "requests"
    client.responses_dir = directory / "responses"
    client.heartbeat_file = directory / "heartbeat"
    return client


def heartbeat(directory):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "heartbeat").write_text(str(time.time()), encoding="utf-8")


def identity(directory, **extra):
    (directory / "info.json").write_text(
        json.dumps({"pid": 1234, "started_at": time.time(), **extra}), encoding="utf-8")


class DiscoveryChecks(unittest.TestCase):
    def test_heartbeat_without_valid_identity_is_not_discoverable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client = client_at(root)
            instance = root / "instances/test-window"
            heartbeat(instance)
            self.assertEqual(client.list_instances(), [])
            for data in ("{", "[]", "null", "{}", *(
                    json.dumps({"pid": pid}) for pid in
                    (None, True, 0, -1, 2**32, "1234", 1234.5))):
                with self.subTest(info=data):
                    (instance / "info.json").write_text(data, encoding="utf-8")
                    self.assertEqual(client.list_instances(), [])
            identity(instance)
            self.assertEqual(client.list_instances()[0].info["pid"], 1234)

    def test_failed_identity_publication_does_not_advertise_readiness(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            client = client_at(root)
            instance = root / "instances/test-window"
            instance.mkdir(parents=True)
            server = SimpleNamespace(
                info_file=str(instance / "info.json"),
                heartbeat_file=str(instance / "heartbeat"),
                _instance_info=lambda: {"pid": 1234},
                _write_json_atomic=Mock(side_effect=OSError("identity write failed")))
            bridge.BridgeServer._write_liveness(server)
            self.assertFalse((instance / "heartbeat").exists())
            self.assertEqual(client.list_instances(), [])
            server._write_json_atomic = bridge.BridgeServer._write_json_atomic
            bridge.BridgeServer._write_liveness(server)
            self.assertEqual(client.list_instances()[0].info["pid"], 1234)


class StartupChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.backend = GuiBackend(Config(
            root=ROOT, output_dir=root, ipc_dir=root,
            engine_path=root / "unused-engine", cli_path=root / "unused-cli",
            gui_executable=Path(sys.executable), gui_start_timeout=2))
        self.process = Mock()
        self.backend._process_helpers = SimpleNamespace(
            ProcessRef=SimpleNamespace(open=Mock(return_value=self.process)))
        self.launched = asyncio.Event()
        self.loop = asyncio.get_running_loop()
        self.instance = None

        def launch(window_id, on_spawn):
            self.instance = self.backend.private_ipc_dir / "instances" / window_id
            heartbeat(self.instance)
            self.loop.call_soon_threadsafe(self.launched.set)
            return {"window_id": window_id, "result": {"ready": True}}

        self.backend._launch_gui = Mock(side_effect=launch)

    async def asyncTearDown(self):
        await self.backend.close()
        self.directory.cleanup()

    async def test_first_connect_waits_for_delayed_identity(self):
        connecting = asyncio.create_task(self.backend.connect())
        try:
            await asyncio.wait_for(self.launched.wait(), 1)
            await asyncio.sleep(0.15)
            self.assertFalse(connecting.done(), "Heartbeat alone completed startup")
            self.backend._process_helpers.ProcessRef.open.assert_not_called()
            identity(self.instance)
            await asyncio.wait_for(connecting, 1)
            self.assertEqual(self.backend.window_id, self.instance.name)
            self.backend._launch_gui.assert_called_once()
            self.backend._process_helpers.ProcessRef.open.assert_called_once_with(
                1234, expected_executable=str(self.backend.config.gui_executable),
                started_before=json.loads((self.instance / "info.json").read_text())["started_at"])
        finally:
            if not connecting.done():
                connecting.cancel()
            await asyncio.gather(connecting, return_exceptions=True)

    async def test_bound_file_session_survives_missing_heartbeat_until_real_failure(self):
        window = "slow-history"
        instance = self.backend.private_ipc_dir / "instances" / window
        heartbeat(instance)
        identity(instance, inline_capture_check=True)
        self.process.exited.return_value = False
        cap = self.backend.config.ipc_dir / "test.rdc"
        cap.write_bytes(b"fixture")
        router = Router(self.backend.config, gui=self.backend)
        sent = []

        def verify(pid, **kwargs):
            # Discovery succeeded, but the timestamp is stale before the first call.
            (instance / "heartbeat").write_text(str(time.time() - 5), encoding="utf-8")
            return self.process

        def respond(path, payload):
            sent.append(payload["method"])
            response = instance / "responses" / path.name
            response.parent.mkdir(exist_ok=True)
            result = {"ok": True, "data": {"loaded": True, "path": str(cap)}}
            response.write_text(json.dumps({"id": payload["id"], "result": result}))

        self.backend._process_helpers.ProcessRef.open.side_effect = verify
        client = self.backend.client
        with patch.object(client, "_write_json_atomic", side_effect=respond):
            await router.open_capture(str(cap), backend="gui", window_id=window)
            self.assertFalse(client.available(window))
            self.assertTrue(self.backend.supports_inline_capture_check)
            (instance / "heartbeat").unlink()
            with patch.object(client, "list_instances", side_effect=AssertionError("rediscovery")):
                selected = await router.require_session(verify_gui_capture=False)
                await selected.call("probe_pixels", {})
                await router.require_session()
                self.assertEqual(sent, ["get_capture_status", "probe_pixels", "get_capture_status"])
                self.process.exited.return_value = True
                with self.assertRaises(FusionError) as caught:
                    await router.require_session()
                self.assertEqual(caught.exception.code, "SESSION_LOST")
                self.assertIsNone(router.session)
                self.assertEqual(len(sent), 3)

    async def test_unresponsive_file_bridge_reports_request_timeout(self):
        instance = self.backend.private_ipc_dir / "instances" / "stalled"
        heartbeat(instance)
        identity(instance)
        self.process.exited.return_value = False
        await self.backend.connect(instance.name)
        self.backend.client.timeout = 0.05
        with self.assertRaises(FusionError) as caught:
            await self.backend.call("get_capture_status", {})
        self.assertEqual(caught.exception.code, "GUI_TRANSPORT")
        self.assertIn("Timed out", caught.exception.details)
        self.assertFalse(self.backend.alive)

    async def test_lost_tcp_reply_does_not_rediscover_or_repeat_bound_operation(self):
        instance = self.backend.private_ipc_dir / "instances" / "lost-reply"
        heartbeat(instance)
        identity(instance, transport=dict(host="127.0.0.1", port=1, token="fixture", protocol=2))
        self.process.exited.return_value = False
        await self.backend.connect(instance.name)
        sock = Mock()
        sock.recv.return_value = b""
        with patch("socket.create_connection", return_value=sock), \
                patch.object(self.backend.client, "list_instances", side_effect=AssertionError("rediscovery")):
            with self.assertRaises(FusionError) as caught:
                await self.backend.call("export_buffer", {})
        self.assertEqual(caught.exception.code, "GUI_TRANSPORT")
        self.assertIn("bridge disconnected", caught.exception.details)
        sock.sendall.assert_called_once()
        self.assertFalse(self.backend.alive)

    async def test_missing_identity_times_out_without_selecting_process(self):
        self.backend.config.gui_start_timeout = 0.1
        with self.assertRaises(FusionError) as caught:
            await asyncio.wait_for(self.backend.connect(), 1)
        self.assertEqual(caught.exception.code, "GUI_START_TIMEOUT")
        self.backend._process_helpers.ProcessRef.open.assert_not_called()
        self.assertIsNone(self.backend.window_id)


if __name__ == "__main__":
    unittest.main(verbosity=2)
