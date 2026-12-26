"""Check optional export hashes in a private, hidden RenderDoc GUI on Windows."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
from renderdoc_mcp_fusion.config import Config
from renderdoc_mcp_fusion.errors import FusionError
from renderdoc_mcp_fusion.router import Router

FIXTURE = ROOT / "vendor/headless_engine/tests/fixtures/vkcube.rdc"


class GuiReplay(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fusion-gui-exports-")
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        config = Config.from_environment()
        config.root = ROOT
        config.output_dir = self.out
        config.ipc_dir = self.out / "ipc"
        config.gui_visible = False
        config.inline_bytes = 1024 * 1024
        self.router = Router(config)
        self.gui = self.router.backends["gui"]
        self.addAsyncCleanup(self.close_private_gui)
        await self.router.execute("open_capture", dict(backend="gui", capture_path=str(FIXTURE)))

    async def close_private_gui(self):
        # The production router deliberately leaves GUI windows open. Only close
        # the subprocess launched by this test, never a discovered window.
        process = self.gui._launch_records.get(None, {}).get("process")
        try:
            await self.router.close()
        finally:
            if isinstance(process, subprocess.Popen) and process.poll() is None:
                process.terminate()
                process.wait(timeout=10)


class GuiExports(GuiReplay):
    def check_file(self, path, record, enabled):
        self.assertEqual(record["bytes"], path.stat().st_size)
        if enabled:
            with path.open("rb") as stream:
                self.assertEqual(record["sha256"], hashlib.file_digest(stream, "sha256").hexdigest())
        else:
            self.assertIsNone(record["sha256"])

    async def test_export_hashes(self):
        for index, options in enumerate(({}, {"compute_hash": False}, {"compute_hash": True})):
            enabled = options.get("compute_hash", False)
            for tool in ("export_buffer", "export_texture_raw", "export_mesh", "export_drawcall", "export_to_unity"):
                with self.subTest(tool=tool, options=options):
                    path = self.out / (tool + str(index))
                    if tool == "export_texture_raw":
                        result = await self.gui.call(tool, dict(eid=11, rid="ResourceId::97", dest=str(path), **options),
                                                     expected_capture_path=str(FIXTURE))
                    else:
                        args = dict(event_id=11, output_path=str(path), **options)
                        if tool == "export_buffer":
                            args.update(resource_id="ResourceId::102", offset=4, length=64)
                        result = (await self.router.execute(tool, args))["data"]
                    data = result["data"]
                    self.assertTrue(data["complete"], data.get("errors"))
                    if tool in ("export_buffer", "export_texture_raw"):
                        self.check_file(path, data, enabled)
                        if tool == "export_buffer":
                            self.assertEqual(data["bytes"], 64)
                        continue
                    manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
                    self.assertTrue(manifest["complete"])
                    if tool == "export_mesh":
                        records, key = manifest["buffers"], "file"
                    else:
                        records, key = manifest["assets"], "path"
                        self.assertEqual(records, data["assets"])
                        self.assertEqual({path / item[key] for item in records},
                                         {Path(p) for p in data["files"]} - {path / "manifest.json"})
                        if tool == "export_to_unity":
                            self.assertTrue(Path(data["import_script"]).is_file())
                    self.assertTrue(records)
                    for record in records:
                        self.check_file(path / record[key], record, enabled)

        with self.assertRaises(FusionError) as error:
            await self.router.execute("export_drawcall", dict(event_id=11, output_path=str(path)))
        self.assertEqual(error.exception.code, "OUTPUT_EXISTS")


if __name__ == "__main__":
    unittest.main(verbosity=2)
