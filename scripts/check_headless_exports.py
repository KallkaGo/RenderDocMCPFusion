"""Run mock regressions. Add --real for Vulkan replay (requires Pillow).

Set RENDERDOC_FUSION_ENGINE and RENDERDOC_FUSION_CLI to test a candidate.
"""
import argparse
import asyncio
import hashlib
from pathlib import Path
import shutil
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
from renderdoc_mcp_fusion import router as gateway
from renderdoc_mcp_fusion.client_context import current_client
from renderdoc_mcp_fusion.config import Config
from renderdoc_mcp_fusion.errors import FusionError
from renderdoc_mcp_fusion.server import SPECS
from renderdoc_mcp_fusion.shared_router import SharedRouter

FIXTURE = ROOT / "vendor/headless_engine/tests/fixtures/vkcube.rdc"
BUFFER, TEXTURE, RT = "export_buffer", "export_texture", "export_render_target"


def digest(data):
    return hashlib.sha256(data).hexdigest()


class MockExports(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="导出 mock ")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        config = Config.from_environment()
        config.cli_path = self.dir / "missing.exe"
        config.output_dir = self.dir
        self.backend = SimpleNamespace(call=AsyncMock(), tools={
            name: {"inputSchema": {"properties": {"outputDir" if name == RT else "outputPath": {}}}}
            for name in (RT, BUFFER, TEXTURE)})
        self.router = gateway.Router(config, headless=self.backend)
        self.router.session = SimpleNamespace(path=str(FIXTURE), backend="headless")
        self.router.require_session = AsyncMock(return_value=self.backend)
        self.out = self.dir / "result"

    async def reject(self, call, code):
        with self.assertRaises(FusionError) as error:
            await call
        self.assertEqual(error.exception.code, code)

    def test_public_event_constraints(self):
        specs = {name: schema for name, _, schema in SPECS}
        for name in (BUFFER, TEXTURE, RT):
            self.assertIn("event_id", specs[name]["required"])
            event = specs[name]["properties"]["event_id"]
            self.assertEqual((event["minimum"], event["maximum"]), (1, 2**32 - 1))
        self.assertNotIn("maximum", specs["get_pipeline_state"]["properties"]["event_id"])

    async def test_compute_hash_is_optional_boolean(self):
        specs = {name: schema for name, _, schema in SPECS}
        for tool in (BUFFER, TEXTURE, RT, "export_mesh", "export_drawcall", "export_to_unity"):
            option = specs[tool]["properties"]["compute_hash"]
            self.assertEqual(option["type"], "boolean")
            self.assertIs(option["default"], False)
            self.assertNotIn("compute_hash", specs[tool]["required"])
            for value in (None, 0, 1, "false"):
                await self.reject(self.router.dispatch(tool, dict(
                    event_id=11, resource_id="102", compute_hash=value)), "INVALID_ARGUMENT")
        self.router.require_session.assert_not_awaited()
        await self.reject(self.router.dispatch("export_mesh", dict(
            event_id=11, compute_hash=True)), "UNSUPPORTED_OPERATION")

    async def test_buffer_size_mismatch_and_retry(self):
        args = dict(resource_id="102", event_id=11, length=16, output_path=str(self.out))
        for actual, declared in [(4, 4), (4, 16), (16, None), (16, 4), (16, 16)]:
            async def write(name, params):
                file = Path(params["outputPath"])
                file.write_bytes(b"x" * actual)
                return {"byteSize": declared, "path": str(file)}
            self.backend.call.side_effect = write
            call = self.router.dispatch(BUFFER, args)
            if actual == declared == 16:
                result = await call
                self.assertIsNone(result["sha256"])
                self.assertEqual(result["path"], result["result"]["path"])
                self.assertEqual(self.out.read_bytes(), b"x" * actual)
            else:
                await self.reject(call, "EXPORT_FAILED")
                self.assertEqual(list(self.dir.iterdir()), [])

    async def test_publish_collision_after_precheck(self):
        async def write(name, params):
            file = Path(params["outputPath"])
            self.assertEqual(file.parent, self.dir)
            self.assertEqual(file.suffix, ".png")
            file.write_bytes(b"new")
            self.out.write_bytes(b"winner")
            return {"byteSize": 3, "path": str(file)}
        self.backend.call.side_effect = write
        await self.reject(self.router.dispatch(TEXTURE, dict(
            event_id=11, resource_id="97", output_path=str(self.out))), "OUTPUT_EXISTS")
        self.assertEqual(list(self.dir.iterdir()), [self.out])
        self.assertEqual(self.out.read_bytes(), b"winner")

    async def test_cancel_writer_cleanup(self):
        started = asyncio.Event()
        async def write(name, params):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0.01)
                Path(params["outputPath"]).write_bytes(b"late")
        self.backend.call.side_effect = write
        task = asyncio.create_task(self.router.dispatch(BUFFER, dict(
            event_id=11, resource_id="102", output_path=str(self.out))))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(list(self.dir.iterdir()), [])

    async def test_legacy_missing_cli_retry(self):
        self.backend.tools.pop(RT)
        await self.reject(self.rt(), "BACKEND_UNAVAILABLE")
        self.assertFalse(self.out.exists())
        self.router.config.cli_path.touch()
        async def spawn(*args, **kwargs):
            (Path(args[args.index("-o") + 1]) / "rt_11_0.png").write_bytes(b"PNG")
            return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"", b"")))
        with patch.object(asyncio, "create_subprocess_exec", spawn):
            result = await self.rt()
            self.assertEqual(result["transport"], "headless_cli_fallback")
            self.assertIsNone(result["files"][0]["sha256"])
            hashed = await self.router.dispatch(RT, dict(
                event_id=11, compute_hash=True, output_path=str(self.dir / "hashed")))
            self.assertEqual(hashed["files"][0]["sha256"], digest(b"PNG"))

    def rt(self):
        return self.router.export_render_target(self.backend, 11, 0, str(self.out))

    async def test_rt_no_output_retry_no_cli_and_existing(self):
        self.backend.call.return_value = {}
        await self.reject(self.rt(), "EXPORT_FAILED")
        self.assertFalse(self.out.exists())
        async def write(name, params):
            (Path(params["outputDir"]) / "rt_11_0.png").write_bytes(b"PNG")
        self.backend.call.side_effect = write
        self.assertEqual((await self.rt())["transport"], "headless_in_process")
        await self.reject(self.rt(), "OUTPUT_EXISTS")
        self.assertEqual((self.out / "rt_11_0.png").read_bytes(), b"PNG")

    async def test_rt_error_timeout_cancel_and_foreign_file(self):
        for error in [FusionError("BACKEND_ERROR", "error"), asyncio.CancelledError()]:
            self.backend.call.side_effect = error
            with self.assertRaises(type(error)):
                await self.rt()
            self.assertFalse(self.out.exists())
        self.backend.tools.pop(RT)
        self.router.config.cli_path.touch()
        process = SimpleNamespace(returncode=None, kill=Mock(), wait=AsyncMock(),
                                  communicate=AsyncMock(side_effect=asyncio.TimeoutError()))
        with patch.object(asyncio, "create_subprocess_exec", side_effect=OSError("launch")):
            await self.reject(self.rt(), "EXPORT_FAILED")
        self.assertFalse(self.out.exists())
        with patch.object(asyncio, "create_subprocess_exec", return_value=process):
            await self.reject(self.rt(), "EXPORT_TIMEOUT")
        process.kill.assert_called_once()
        process.wait.assert_awaited_once()
        self.assertFalse(self.out.exists())
        async def external(*args, **kwargs):
            (self.out / "foreign").write_bytes(b"keep")
            raise OSError("launch")
        with patch.object(asyncio, "create_subprocess_exec", external):
            await self.reject(self.rt(), "EXPORT_FAILED")
        self.assertEqual((self.out / "foreign").read_bytes(), b"keep")

    def test_hash_boundaries(self):
        block = 8 * 1024 * 1024
        for length in (block - 1, block, block + 1, 2 * block + 127):
            data = (bytes(range(256)) * (length // 256 + 1))[:length]
            self.out.write_bytes(data)
            self.assertEqual(gateway.file_digest(self.out), (length, digest(data)))

    async def test_export_arg_validation_and_legacy_no_parent_dir(self):
        for fmt in (None, "EXR", 123, "png"):
            await self.reject(self.router.dispatch(TEXTURE, dict(
                event_id=11, resource_id="97", format=fmt, output_path=str(self.out))), "INVALID_ARGUMENT")
        for target in (-1, 8, True, "0", None):
            await self.reject(self.router.dispatch(RT, dict(
                event_id=11, target=target, output_path=str(self.out))), "INVALID_ARGUMENT")
        for tool in (BUFFER, TEXTURE):
            self.backend.tools.pop(tool)
            nested = self.dir / f"nested-{tool}" / "out.dat"
            await self.reject(self.router.dispatch(tool, dict(
                event_id=11, resource_id="102", output_path=str(nested))), "UNSUPPORTED_OPERATION")
            self.assertFalse(nested.parent.exists())

    async def test_cleanup_unlink_error_does_not_mask_original(self):
        async def write(name, params):
            Path(params["outputPath"]).write_bytes(b"new")
            self.out.write_bytes(b"winner")
            return {"byteSize": 3, "path": params["outputPath"]}
        self.backend.call.side_effect = write
        with patch.object(Path, "unlink", side_effect=PermissionError("locked")):
            await self.reject(self.router.dispatch(BUFFER, dict(
                event_id=11, resource_id="102", output_path=str(self.out))), "OUTPUT_EXISTS")
        self.assertEqual(self.out.read_bytes(), b"winner")


class ReplayExports(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="中文 路径 ")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.config = Config.from_environment()
        self.config.output_dir = self.dir
        self.config.inline_bytes = 1024 * 1024
        for path in (self.config.engine_path, self.config.cli_path):
            print(path, digest(path.read_bytes()), flush=True)
        self.token = current_client.set("export-regression")
        self.pool = SharedRouter(self.config)
        self.ids = []

    async def asyncTearDown(self):
        try:
            for cid in self.ids:
                await self.pool.execute("release_capture", {"capture_id": cid})
        finally:
            await self.pool.close()
            current_client.reset(self.token)

    async def open(self, path, mode="persistent"):
        opened = await self.pool.execute("open_capture", dict(
            capture_path=str(path), backend="headless", headless_mode=mode))
        cid = opened["capture_id"]
        self.ids.append(cid)
        backend = self.pool.handles[cid][1].router.backends["headless"]
        self.assertEqual(Path(backend.command), self.config.engine_path)
        print(mode, backend.info, flush=True)
        return cid

    async def call(self, cid, name, **args):
        result = await self.pool.execute(name, {"capture_id": cid, **args})
        self.assertTrue(result["ok"])
        self.assertEqual(result["capture_id"], cid)
        return result["data"]

    def export(self, cid, tool, path, event=11, **args):
        if tool != RT:
            args.setdefault("resource_id", "102" if tool == BUFFER else "97")
        return self.call(cid, tool, event_id=event, output_path=str(path), **args)

    def verify(self, result, path, expected=None):
        self.assertEqual(result["transport"], "headless_in_process")
        if "files" in result:
            self.assertEqual(len(result["files"]), 1)
            row = result["files"][0]
        else:
            row = result
            self.assertEqual(row["result"]["path"], str(path))
            self.assertEqual(row["result"]["byteSize"], row["byte_count"])
        self.assertEqual(row["path"], str(path))
        data = path.read_bytes()
        self.assertEqual((row["byte_count"], row["sha256"]), (len(data), digest(data)))
        if expected is not None:
            self.assertEqual(data, expected)
        return data

    async def test_skip_hash(self):
        cid = await self.open(FIXTURE)
        with patch.object(gateway, "file_digest", side_effect=AssertionError("unexpected file readback")):
            for tool in (BUFFER, TEXTURE, RT):
                for options in ({}, {"compute_hash": False}):
                    path = self.dir / (tool + ("-off" if options else "-default"))
                    result = await self.export(cid, tool, path, **options)
                    row = result["files"][0] if tool == RT else result
                    file = path / "rt_11_0.png" if tool == RT else path
                    self.assertIsNone(row["sha256"])
                    self.assertEqual(row["byte_count"], file.stat().st_size)
                    self.assertGreater(row["byte_count"], 0)

    async def test_persistent(self):
        await self.exercise("persistent")

    async def test_on_demand(self):
        await self.exercise("on_demand")

    async def exercise(self, mode):
        from PIL import Image
        cid = await self.open(FIXTURE, mode)
        draws = (await self.call(cid, "list_draws"))["result"]["draws"]
        self.assertEqual(draws[0]["eventId"], 11)
        buffers = (await self.call(cid, "get_buffers"))["items"]
        self.assertTrue(any(b["resourceId"] == "ResourceId::102" and b["byteSize"] == 1216 for b in buffers))
        textures = (await self.call(cid, "get_textures"))["items"]
        self.assertTrue(any(t["resourceId"] == "ResourceId::97" for t in textures))
        path = self.dir / "完整 buffer.bin"
        ref = await self.export(cid, BUFFER, path, compute_hash=True)
        data = self.verify(ref, path)
        self.assertEqual(len(data), 1216)
        print(mode, "event=11", ref, flush=True)
        folder = self.dir / "渲染 目标"
        rt = await self.export(cid, RT, folder, compute_hash=True)
        png = folder / "rt_11_0.png"
        self.verify(rt, png)
        print(mode, rt, flush=True)
        with Image.open(png) as image:
            image.load()
            self.assertEqual(image.size, (500, 500))
        for fmt in ("PNG", "HDR", "DDS"):
            path = self.dir / ("测试 texture." + fmt.lower())
            image_data = self.verify(await self.export(cid, TEXTURE, path, format=fmt, compute_hash=True), path)
            if fmt == "HDR":
                check_hdr(self, image_data, 256, 256)
            else:
                with Image.open(path) as image:
                    image.load()
                    self.assertEqual(image.size, (256, 256))
        for offset in (1214, 1216):
            path = self.dir / str(offset)
            self.verify(await self.export(cid, BUFFER, path, offset=offset, compute_hash=True), path, data[offset:])
        for args in [dict(offset=1214, length=4), dict(offset=1217), dict(resource_id="0", length=16),
                     dict(resource_id="97"), dict(offset=2**64), dict(length=-1)]:
            with self.assertRaises(FusionError):
                await self.export(cid, BUFFER, self.dir / "invalid", **args)
            self.assertFalse((self.dir / "invalid").exists())
        for tool in (BUFFER, TEXTURE, RT):
            with self.assertRaises(FusionError) as err:
                await self.call(cid, "call_backend_tool", tool_name=tool, arguments={})
            self.assertEqual(err.exception.code, "UNSUPPORTED_TOOL")
            for event in (0, -1, 999999, 2**32, 4294967307):
                with self.assertRaises(FusionError) as err:
                    await self.export(cid, tool, self.dir / "invalid", event)
                self.assertIn(err.exception.code, ("BACKEND_ERROR", "INVALID_ARGUMENT"))
                self.assertFalse((self.dir / "invalid").exists())
        engine = self.pool.handles[cid][1].router.backends["headless"]
        self.assertEqual(engine.start_count == 1, mode == "persistent")
        self.assertFalse(list(self.dir.glob(".fusion-*")))

    async def test_independent_replays(self):
        copy = self.dir / "第二 capture.rdc"
        shutil.copyfile(FIXTURE, copy)
        a, b = await self.open(FIXTURE), await self.open(copy)
        for tool, requests in [(BUFFER, [dict(length=2), dict(length=4)]),
                               (TEXTURE, [dict(format="PNG"), dict(format="DDS")])]:
            paths = [self.dir / (tool + str(i)) for i in range(2)]
            results = await asyncio.gather(*(self.export(cid, tool, path, compute_hash=True, **args)
                for cid, path, args in zip((a, b), paths, requests)))
            refs = [self.verify(result, path) for result, path in zip(results, paths)]
            self.assertNotEqual(refs[0], refs[1])
            if tool == BUFFER:
                self.assertEqual([len(ref) for ref in refs], [2, 4])
            marker = self.dir / (tool + "-marker")
            marker.write_bytes(b"existing")
            with self.assertRaises(FusionError) as err:
                await self.export(a, tool, marker)
            self.assertEqual(err.exception.code, "OUTPUT_EXISTS")
            self.assertEqual(marker.read_bytes(), b"existing")
            for i in range(20):
                path = self.dir / f"{tool}-race-{i}"
                pair = await asyncio.gather(*(self.export(cid, tool, path, compute_hash=True, **args)
                    for cid, args in zip((a, b), requests)), return_exceptions=True)
                self.assertEqual(sum(isinstance(r, dict) for r in pair), 1, pair)
                winner = 0 if isinstance(pair[0], dict) else 1
                self.assertIsInstance(pair[1 - winner], FusionError)
                self.assertEqual(pair[1 - winner].code, "OUTPUT_EXISTS")
                self.verify(pair[winner], path, refs[winner])
                print(tool, i, requests[winner], pair[winner]["byte_count"], pair[winner]["sha256"], flush=True)
        self.assertFalse(list(self.dir.glob(".fusion-*")))
        started, release = threading.Event(), threading.Event()
        real_digest = gateway.file_digest
        def slow(file):
            started.set()
            if not release.wait(10):
                raise TimeoutError("Query could not run during digest")
            return real_digest(file)
        with patch.object(gateway, "file_digest", slow):
            pending = asyncio.create_task(self.export(a, BUFFER, self.dir / "slow", compute_hash=True))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 5))
                before = asyncio.get_running_loop().time()
                await asyncio.wait_for(self.call(b, "list_draws"), 5)
                print("query during delayed hash (ms)", (asyncio.get_running_loop().time() - before) * 1000)
                self.assertFalse(pending.done())
            finally:
                release.set()
                await pending


def check_hdr(test, data, width, height):
    # Decode the four Radiance RGBE RLE channels for each scanline.
    header, pixels = data.split(b"\n\n", 1)
    test.assertIn(b"FORMAT=32-bit_rle_rgbe", header)
    size, pixels = pixels.split(b"\n", 1)
    test.assertEqual(size, f"-Y {height} +X {width}".encode())
    pos = 0
    for _ in range(height):
        test.assertEqual(pixels[pos:pos + 4], b"\x02\x02" + width.to_bytes(2, "big"))
        pos += 4
        for _ in range(4):
            channel = bytearray()
            while len(channel) < width:
                n = pixels[pos]
                pos += 1
                test.assertGreater(n, 0)
                if n > 128:
                    channel.extend([pixels[pos]] * (n - 128))
                    pos += 1
                else:
                    channel.extend(pixels[pos:pos + n])
                    pos += n
            test.assertEqual(len(channel), width)
    test.assertEqual(pos, len(pixels))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real", action="store_true", help="also run two independent Vulkan sessions and both modes")
    args = parser.parse_args()
    suites = [MockExports, ReplayExports] if args.real else [MockExports]
    tests = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(cls) for cls in suites)
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(tests).wasSuccessful())
