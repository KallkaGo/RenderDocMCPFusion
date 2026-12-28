"""Offline checks through the shared router and bridge; no RenderDoc process."""
from pathlib import Path
import os
import secrets
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import patch

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "bridge_extension"), str(ROOT)]
from renderdoc_mcp_fusion.client_context import current_client
from renderdoc_mcp_fusion.config import Config
from renderdoc_mcp_fusion.errors import FusionError
from renderdoc_mcp_fusion.router import Router
from renderdoc_mcp_fusion.server import SPECS
from renderdoc_mcp_fusion.shared_router import SharedRouter
from vendor.gui_client import LiveBridgeError


class TextureBatch(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.out = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.capture = self.out / "test.rdc"
        self.capture.touch()
        rd = Obj(TextureSave=lambda: Obj(slice=Obj()), FileType=Obj(PNG="PNG", DDS="DDS", HDR="HDR", TGA="TGA"),
                 AlphaMapping=Obj(Preserve="Preserve"), CompType=Obj(Typeless="Typeless"),
                 ResultCode=Obj(Succeeded=0))
        self.enterContext(patch.dict(sys.modules, renderdoc=rd))
        from renderdoc_fusion_bridge.request_handler import RequestHandler

        self.seeks, self.saves = [], []
        self.invokes, self.scans, self.generation, self.fatal = 0, 0, 1, False
        self.controller = Obj(SetFrameEvent=lambda eid, force: self.seeks.append((eid, force)),
                              GetTextures=self.textures, SaveTexture=self.save,
                              GetFatalErrorStatus=lambda: Obj(code=int(self.fatal), message="device lost"))
        self.ctx = Obj(IsCaptureLoaded=lambda: True, GetCaptureFilename=lambda: str(self.capture),
                       ResourceNameCacheID=lambda: self.generation, APIProps=lambda: Obj(pipelineType="Vulkan"),
                       CurEvent=lambda: 77, Replay=lambda: Obj(BlockInvoke=self.invoke),
                       CurRootActions=lambda: [Obj(eventId=11, children=[], events=[], customName="draw")])
        self.handler = RequestHandler(self.ctx)
        self.service = self.handler._observe_service
        config = Config(ROOT, self.out, self.out, self.out / "unused", self.out / "unused")
        self.router = Router(config)
        gui = self.router.backends["gui"]

        # Let the real connection path pin the fixture's window and process.
        process = Obj(pid=1234, creation_token="1", exited=lambda: False, close=lambda: None)
        gui._process_helpers = Obj(ProcessRef=Obj(open=lambda *a, **kw: process))
        instance = Obj(bridge_id="offline", ipc_dir=gui.private_ipc_dir,
                       info={"pid": process.pid}, supports_inline_capture_check=True)
        gui.client.list_instances = lambda: [instance]
        gui.client.call = self.bridge
        self.hub = SharedRouter(config, router_factory=lambda _: self.router)
        self.addAsyncCleanup(self.hub.close)
        self.addCleanup(current_client.reset, current_client.set("owner"))
        opened = await self.hub.execute("open_capture", dict(capture_path=str(self.capture), backend="gui",
                                                             window_id="offline"))
        self.assertIn("export_textures_v1", opened["data"]["features"])
        self.assertIn("export_textures_tga_v1", opened["data"]["features"])
        self.handle = opened["capture_id"]
        self.items = [dict(resource_id=rid, format=fmt, output_path=str(self.out / (name + "." + fmt.lower())))
                      for rid, fmt, name in [("ResourceId::97", "PNG", "颜色"), ("98", "DDS", "b"),
                                             ("ResourceId::97", "HDR", "c")]]

    def bridge(self, name, params, **kwargs):
        reply = self.handler.handle(dict(method=name, params=params,
                                         expected_capture_path=kwargs.get("expected_capture_path")))
        if "error" in reply:
            raise LiveBridgeError(reply["error"]["code"] + ": " + reply["error"]["message"])
        return reply["result"]

    def invoke(self, callback):
        self.invokes += 1
        callback(self.controller)

    def textures(self):
        self.scans += 1
        return [Obj(resourceId="ResourceId::97"), Obj(resourceId="ResourceId::98")]

    def save(self, save, path):
        self.saves.append((save.resourceId, save.destType, save.mip, save.slice.sliceIndex, save.alpha, save.typeCast))
        Path(path).write_bytes(b"native")
        return Obj(code=0)

    async def export(self, **kwargs):
        return await self.hub.execute("export_textures", dict(
            dict(capture_id=self.handle, event_id=11, items=self.items), **kwargs))

    async def reject(self, code, **kwargs):
        with self.assertRaises(FusionError) as failed:
            await self.export(**kwargs)
        self.assertEqual(failed.exception.code, code, failed.exception)

    async def test_one_replay_order_and_single_export_settings(self):
        result = (await self.export())["data"]
        self.assertEqual((self.invokes, self.scans, self.seeks), (1, 1, [(11, True)]))
        self.assertEqual((self.service._last_replay_eid, self.service._replay_dirty), (11, False))
        self.assertEqual(result["meta"]["replay_seeks"], 1)
        self.assertEqual(self.saves, [("ResourceId::97", "PNG", 0, 0, "Preserve", "Typeless"),
                                      ("ResourceId::98", "DDS", -1, -1, "Preserve", "Typeless"),
                                      ("ResourceId::97", "HDR", 0, 0, "Preserve", "Typeless")])
        rows = result["data"]["items"]
        self.assertEqual([r["rid"] for r in rows], [i["resource_id"] for i in self.items])
        for row, item in zip(rows, self.items):
            self.assertEqual(row["path"], item["output_path"])
            self.assertEqual(row["requested_dest"], row["path"])
            self.assertEqual(Path(row["path"]).read_bytes(), b"native")
        item = dict(self.items[0], output_path=str(self.out / "nested" / "again.PNG"))
        await self.export(items=[item])
        self.assertEqual((self.invokes, self.scans, self.seeks), (2, 1, [(11, True)] * 2))
        single = await self.hub.execute("export_texture", dict(capture_id=self.handle, event_id=11,
            **dict(item, output_path=str(self.out / "single.png"))))
        self.assertEqual(self.saves[0], self.saves[-1])
        self.assertEqual(set(single["data"]["data"]), set(rows[0]))

    async def test_tga_is_a_negotiated_gui_batch_format(self):
        preview = dict(self.items[0], format="TGA", output_path=str(self.out / "preview.tga"))
        native = dict(self.items[1], resource_id=preview["resource_id"])
        items = [native, preview]
        schemas = {name: Draft202012Validator(spec) for name, _, spec in SPECS}
        schemas["export_textures"].validate(dict(event_id=11, items=items, capture_id=self.handle))
        self.assertFalse(schemas["export_texture"].is_valid(dict(preview, event_id=11, capture_id=self.handle)))
        await self.reject("INVALID_ARGUMENT", items=[dict(self.items[0], format="TGA")])
        self.router.features.remove("export_textures_tga_v1")
        await self.reject("UNSUPPORTED_OPERATION", items=items)
        self.assertEqual(self.invokes, 0)
        self.router.features.add("export_textures_tga_v1")
        result = (await self.export(items=items))["data"]
        self.assertEqual(self.seeks, [(11, True)])
        self.assertEqual(self.saves, [("ResourceId::97", "DDS", -1, -1, "Preserve", "Typeless"),
                                      ("ResourceId::97", "TGA", 0, 0, "Preserve", "Typeless")])
        self.assertEqual([r["format"] for r in result["data"]["items"]], ["DDS", "TGA"])

    @unittest.skipUnless(os.name == "nt", "Windows preview pipe")
    async def test_memory_preview_shares_seek_with_file_and_never_gets_a_path(self):
        import _winapi
        token = secrets.token_hex(16)
        preview = dict(resource_id="ResourceId::97", format="TGA", preview_id=token)
        native = self.items[1]
        items = [preview, native]
        schemas = {name: Draft202012Validator(spec) for name, _, spec in SPECS}
        schemas["export_textures"].validate(dict(event_id=11, items=items, capture_id=self.handle))
        for bad in (dict(preview, preview_id="../a"), dict(preview, format="DDS"),
                    dict(preview, output_path=native["output_path"])):
            await self.reject("INVALID_ARGUMENT", items=[bad])
        await self.reject("INVALID_ARGUMENT", items=[preview, preview])
        self.router.features.remove("export_textures_memory_v1")
        await self.reject("UNSUPPORTED_OPERATION", items=items)
        self.assertEqual(self.invokes, 0)
        self.router.features.add("export_textures_memory_v1")
        pipe = _winapi.CreateNamedPipe(r"\\.\pipe\rdc-preview-" + token, _winapi.PIPE_ACCESS_INBOUND,
                                       0, 1, 0, 4096, 0, 0)
        try:
            rows = (await self.export(items=items))["data"]["data"]["items"]
            self.assertEqual(_winapi.ReadFile(pipe, 64)[0], b"native")
        finally:
            _winapi.CloseHandle(pipe)
        self.assertEqual(self.seeks, [(11, True)])
        self.assertEqual(rows[0]["preview_id"], token)
        self.assertNotIn("path", rows[0])
        self.assertEqual(Path(rows[1]["path"]).read_bytes(), b"native")
        self.assertEqual(set(self.out.iterdir()), {self.capture, Path(native["output_path"])})

    async def test_invalid_inputs_never_write(self):
        spec = next(spec for name, _, spec in SPECS if name == "export_textures")
        validator = Draft202012Validator(spec)
        args = dict(event_id=11, items=self.items, capture_id=self.handle)
        validator.validate(args)
        self.assertFalse(validator.is_valid(dict(args, items=self.items * 3)))
        self.assertFalse(validator.is_valid(dict(args, items=[dict(self.items[0], overwrite=True)])))
        for bad in [dict(event_id=False), dict(event_id=0), dict(items=[]), dict(items=self.items * 3),
                    dict(items=[{}]), dict(items=[dict(self.items[0], event_id=12)]), dict(overwrite=True)]:
            await self.reject("INVALID_ARGUMENT", **bad)
        for bad in [dict(resource_id=97), dict(resource_id="0"), dict(format="EXR"), dict(format="HDR"),
                    dict(output_path="x.png"), dict(output_path=str(self.out / "x.png") + "/")]:
            await self.reject("INVALID_ARGUMENT", items=[self.items[1], dict(self.items[0], **bad)])
        self.assertEqual(self.invokes, 0)
        await self.reject("INVALID_ARGUMENT", event_id=12)
        await self.reject("INVALID_ARGUMENT", items=[self.items[0], dict(self.items[1], resource_id="999")])
        self.assertFalse(self.saves)
        self.assertEqual(list(self.out.iterdir()), [self.capture])

    async def test_staging_and_conflicts(self):
        target = Path(self.items[1]["output_path"])
        alias = target.parent / "other" / ".." / target.name
        await self.reject("INVALID_ARGUMENT", items=[self.items[1], dict(self.items[1], output_path=str(alias))])
        await self.reject("INVALID_ARGUMENT", items=[
            self.items[1], dict(self.items[0], output_path=str(target / "child.png"))])
        target.write_bytes(b"owner")
        await self.reject("OUTPUT_EXISTS")
        self.assertEqual(self.invokes, 0)
        self.assertEqual(target.read_bytes(), b"owner")

        def race(options, path):
            if not self.saves:
                (self.out / "late.dds").write_bytes(b"other")
            return self.save(options, path)

        self.controller.SaveTexture = race
        self.items[1]["output_path"] = str(self.out / "late.dds")
        await self.reject("OUTPUT_EXISTS")
        self.assertEqual((self.out / "late.dds").read_bytes(), b"other")
        self.assertEqual(set(self.out.iterdir()), {self.capture, target, self.out / "late.dds"})

    async def test_failed_save_or_incomplete_response_never_publishes(self):
        def partial(options, path):
            self.save(options, path)
            return Obj(code=int(len(self.saves) == 2), Message=lambda: "disk full")

        self.controller.SaveTexture = partial
        await self.reject("BACKEND_ERROR")
        self.assertEqual(len(self.saves), 2)
        self.assertTrue(self.service._replay_dirty)
        self.controller.SaveTexture = lambda *_: Obj(code=0)
        await self.reject("BACKEND_ERROR")
        self.controller.SaveTexture = self.save
        original = self.handler._handlers["export_textures"]

        def reordered(params):
            reply = original(params)
            reply["data"]["items"].reverse()
            return reply

        self.handler._handlers["export_textures"] = reordered
        await self.reject("EXPORT_FAILED")
        self.assertEqual(list(self.out.iterdir()), [self.capture])

    async def test_device_loss_aborts_batch_and_handle(self):
        def fail(options, path):
            self.fatal = True
            return self.save(options, path)

        self.controller.SaveTexture = fail
        await self.reject("SESSION_LOST")
        self.assertEqual(len(self.saves), 1)
        self.assertTrue(self.service._replay_dirty)
        self.assertNotIn(self.handle, self.hub.handles)
        self.assertEqual(list(self.out.iterdir()), [self.capture])

    async def test_handle_and_capture_checks(self):
        await self.reject("CAPTURE_NOT_FOUND", capture_id="foreign")
        self.ctx.GetCaptureFilename = lambda: str(self.out / "other.rdc")
        await self.reject("CAPTURE_CHANGED")
        self.assertEqual(self.invokes, 0)
        self.assertEqual(list(self.out.iterdir()), [self.capture])

    async def test_generation_changed_during_save(self):
        def switch(options, path):
            self.generation += 1
            return self.save(options, path)

        self.controller.SaveTexture = switch
        await self.reject("CAPTURE_CHANGED")
        self.assertNotIn(self.handle, self.hub.handles)
        self.assertTrue(self.service._replay_dirty)
        self.assertEqual(list(self.out.iterdir()), [self.capture])

    async def test_old_window_headless_and_readonly_boundaries(self):
        call = dict(tool_name="export_textures", arguments={})
        with self.assertRaises(FusionError) as denied:
            await self.hub.execute("call_backend_tool", dict(capture_id=self.handle, **call))
        self.assertEqual(denied.exception.code, "UNSUPPORTED_TOOL")
        for request in [dict(tool="export_textures"), dict(tool="call_backend_tool", arguments=call)]:
            with self.assertRaises(FusionError) as denied:
                await self.hub.execute("batch_query", dict(capture_id=self.handle, queries=[request]))
            self.assertEqual(denied.exception.code, "INVALID_ARGUMENT")
        self.assertFalse(self.bridge("batch", dict(calls=[dict(method="export_textures", params={})]))["ok"])
        self.router.features.remove("export_textures_v1")
        await self.reject("UNSUPPORTED_OPERATION")
        self.router.features.add("export_textures_v1")
        del self.handler._handlers["export_textures"]
        await self.reject("UNSUPPORTED_OPERATION")
        self.router.session.backend = "headless"
        self.router.session.epoch = self.router.backends["headless"].epoch
        self.router.backends["headless"].suspended = True
        await self.reject("UNSUPPORTED_OPERATION")
        self.assertEqual(self.router.backends["headless"].start_count, 0)
        self.assertEqual(self.invokes, 0)
        self.assertEqual(list(self.out.iterdir()), [self.capture])


if __name__ == "__main__":
    unittest.main(verbosity=2)
