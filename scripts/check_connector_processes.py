"""Run without a capture: connector process and shutdown lifecycle checks."""
from contextlib import redirect_stderr
import http.client
import io
import os
import socket
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from renderdoc_mcp_fusion.config import Config
from renderdoc_mcp_fusion.connector_leases import ConnectorLeases
from renderdoc_mcp_fusion.relay import Relay
from renderdoc_mcp_fusion.shared_service import _process_ref, process_identity_running


A, B = "a" * 32, "b" * 32


class ProcessChecks(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.config = Config.from_environment()
        self.open = lambda pid, token=None: _process_ref(self.config, pid, token)
        self.registry = ConnectorLeases(self.open, clock=lambda: self.now)
        self.addCleanup(self.registry.close)
        self.disconnected = []
        self.registry.on_disconnect = self.disconnected.append

    def register(self, client, pid):
        with self.open(pid) as ref:
            self.registry.register(client, pid, ref.creation_token)

    def test_idle_and_grace_with_multiple_connectors(self):
        self.assertEqual(self.registry.status()["shutdown_in_seconds"], 60)
        self.register(A, os.getpid())
        self.register(A, os.getpid())
        self.register(B, os.getpid())
        self.now = 86400
        self.registry.poll()
        self.assertEqual(self.registry.status()["connector_count"], 2)
        self.registry.unregister(A)
        self.assertIsNone(self.registry.status()["shutdown_in_seconds"])
        self.registry.unregister(B)
        self.now += 59
        self.registry.unregister(B)
        self.assertFalse(self.registry.should_exit)
        self.assertEqual(self.registry.status()["shutdown_in_seconds"], 1)
        self.register(B, os.getpid())
        self.now += 120
        self.assertFalse(self.registry.should_exit)
        self.registry.close()
        self.assertEqual(self.disconnected, [A, B, B])

    def test_process_exits_without_release(self):
        # A real child exits without notifying the registry.
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                              stdin=subprocess.PIPE) as child:
            try:
                with self.open(child.pid) as ref:
                    creation = ref.creation_token
                self.registry.register(A, child.pid, creation)
                self.now += 600
                self.registry.poll()
                self.assertTrue(self.registry.registered(A))
            finally:
                child.stdin.close()
                child.wait(timeout=10)
        # The child may still have a Windows process object but no readable
        # image path. A second open must also observe the signalled handle.
        if os.name == "nt":
            self.assertIs(process_identity_running(self.config, child.pid, creation), False)
        self.registry.poll()
        self.assertEqual(self.disconnected, [A])
        self.assertEqual(self.registry.status()["shutdown_in_seconds"], 60)
        self.now += 60
        self.assertTrue(self.registry.should_exit)

    def test_wrong_process_identity_is_not_accepted(self):
        for pid, token in [(True, "1"), (0, "1"), (os.getpid(), "1"), (os.getpid(), None)]:
            with self.assertRaises(ValueError):
                self.registry.register(A, pid, token)
        self.assertEqual(self.registry.status()["connector_count"], 0)
        self.register(A, os.getpid())
        with self.assertRaises(ValueError):
            self.registry.register(A, os.getpid(), "1")
        self.assertTrue(self.registry.registered(A))

    def test_indeterminate_is_not_exit(self):
        ref = Mock()
        ref.exited.side_effect = [False, OSError("unknown"), True]
        registry = ConnectorLeases(lambda pid, token: ref)
        registry.register(A, 42, "100")
        registry.poll()
        self.assertTrue(registry.registered(A))
        registry.poll()
        registry.close()
        ref.close.assert_called_once()

    @unittest.skipUnless(os.name == "nt", "pre-upgrade Windows relays")
    def test_persistent_legacy_registration_without_renewal(self):
        from renderdoc_mcp_fusion.http_service import HOST, _legacy_connector_pid
        with socket.socket() as listener:
            listener.bind((HOST, 0))
            port = listener.getsockname()[1]
            listener.listen(1)
            with socket.create_connection((HOST, port), timeout=2):
                sock, peer = listener.accept()
                with sock:
                    pid = _legacy_connector_pid(peer, port)
                    self.assertEqual(pid, os.getpid())
                    self.registry.register_legacy(A, pid)
        self.now += 120
        self.registry.poll()
        self.assertTrue(self.registry.registered(A))

    def test_lost_pooled_response_never_replays_an_export(self):
        relay = Relay(self.config)
        record = {"port": 17, "token": "fixture"}
        relay._record = record
        connection = Mock()
        connection.getresponse.side_effect = http.client.RemoteDisconnected("lost reply")
        relay._pool[(17, "fixture")] = [connection]
        with patch("renderdoc_mcp_fusion.relay.select.select", return_value=([], [], [])), \
                patch("renderdoc_mcp_fusion.relay.record_liveness", return_value="dead"), \
                patch("renderdoc_mcp_fusion.relay.ensure_service") as start, redirect_stderr(io.StringIO()):
            reply = relay.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                  "params": {"name": "export_texture", "arguments": {}}})
            self.assertIn("error", reply)
            connection.request.assert_called_once()
            start.assert_not_called()

    def test_registration_only_on_connect(self):
        relay = Relay(self.config)
        record = {"port": 1}
        with patch("renderdoc_mcp_fusion.relay.ensure_service", return_value=record) as start, \
                patch("renderdoc_mcp_fusion.relay.update_connector") as release, \
                patch.object(relay, "_forward", return_value={"result": {}}), \
                patch("renderdoc_mcp_fusion.relay.threading.Thread") as worker:
            for i in range(2):
                relay.handle({"jsonrpc": "2.0", "id": i, "method": "ping"})
            relay.close()
            relay.close()
            start.assert_called_once_with(self.config, client_id=relay.client_id)
            release.assert_called_once_with(record, relay.client_id, release=True)
            worker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
