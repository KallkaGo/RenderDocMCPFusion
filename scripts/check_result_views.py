"""Offline view and gateway contracts. No RenderDoc process or capture needed."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from renderdoc_mcp_fusion.artifacts import Artifacts
from renderdoc_mcp_fusion.client_context import current_client
from renderdoc_mcp_fusion.config import Config
from renderdoc_mcp_fusion.errors import FusionError
from renderdoc_mcp_fusion.result_views import Snapshots, project, validate_view
from renderdoc_mcp_fusion.shared_router import SharedRouter


def probe():
    a = dict(eventId=1, preMod=dict(col={"uintValue": [2**31]}, depth=-1),
             postMod=dict(col={"uintValue": [2**31 + 1]}, depth=1))
    b = dict(eventId=1, depthTestFailed=True, preMod=dict(stencil=2), postMod=dict(stencil=3))
    return dict(event_id=1, complete=False, errors=["partial"], format="R32_UINT", samples=[
        dict(index=i, x=i, y=4, pick_pixel={"value": i},
             pixel_history=dict(items=[a, b], total=8, offset=3, count=2, next_offset=5, complete=True))
        for i in range(2)])


class ViewTests(unittest.TestCase):
    def test_projections(self):
        data = probe()
        full = project("probe_pixels", data, {"view": "full"})
        standard = project("probe_pixels", full, {})
        point = standard["samples"][0]
        self.assertEqual(point["changes"], [dict(eventId=1, history_index=3, channels=["R"]),
                                            dict(eventId=1, history_index=4, channels=["stencil"])])
        self.assertEqual(point["failures"][0]["failed"], ["depthTestFailed"])
        self.assertNotIn("items", point["pixel_history"])
        self.assertEqual(standard["errors"], ["partial"])
        self.assertEqual(project("probe_pixels", full, {"fields": ["fragments"]})["samples"][0]
                         ["pixel_history"], data["samples"][0]["pixel_history"])
        self.assertEqual(data, probe())
        data["samples"][0]["pixel_history"]["items"][0]["directShaderWrite"] = True
        point = project("probe_pixels", data, dict(view="brief"))["samples"][0]
        self.assertEqual(point["direct_write_count"], 1)
        self.assertEqual(point["page_counts"]["failed"], {"depthTestFailed": 1})
        row = dict(location={"stage": "fs"}, resource={"rid": 1}, declaration={}, evidence_kind="unknown")
        desc = project("get_descriptor_access", dict(items=[row], next_offset=3), {"fields": ["locations"]})
        self.assertEqual(desc["items"], [dict(location={"stage": "fs"}, evidence_kind="unknown")])
        self.assertEqual(desc["next_offset"], 3)
        draw = dict(event_id=2, samples=[{"next_change_eid": 6}], fragments=[1], complete=True)
        brief = project("diagnose_draw", draw, {})
        self.assertNotIn("fragments", brief)
        self.assertEqual(brief["samples"], draw["samples"])
        packet = {"eid": 1, "shader": {}, "state": {}}
        self.assertEqual(project("get_bindings", packet, {}), packet)
        for name, args in [
            ("get_bindings", dict(fields=["stage_textures"])),
            ("get_bindings", dict(fields=["io", "io"])),
            ("get_bindings", dict(fields=["state.depth"])),
            ("get_bindings", dict(fields=[])),
            ("diagnose_draw", dict(fields=["overlays"])),
            ("diagnose_draw", dict(fields=["samples"])),
            ("probe_pixels", dict(fields=["changes"], include=["pick"]))]:
            with self.assertRaises(ValueError):
                validate_view(name, args)

    def test_lru_limits_and_ttl(self):
        now = 0
        cache = Snapshots(lambda: now)
        def save(handle, value="中"):
            return cache.save("a", handle, "epoch", "get_bindings", dict(io=value), {})
        def read(ref):
            return cache.read("a", "h", "epoch", dict(result_ref=ref, fields=["io"]))
        one = save("h")
        size = one["snapshot_bytes"]
        self.assertEqual(size - save("h", "x")["snapshot_bytes"], 2)
        cache.discard(handle="h")
        cache.MAX_HANDLE, cache.MAX_TOTAL = 2 * size, 3 * size
        first, second = save("h")["result_ref"], save("h")["result_ref"]
        now = 599
        self.assertEqual(read(first)["payload"]["io"], "中")
        save("h")
        self.assertNotIn(second, cache.rows)
        self.assertIn(first, cache.rows)
        save("other")
        save("third")
        self.assertNotIn(first, cache.rows)
        self.assertEqual(cache.total, 3 * size)
        self.assertFalse(save("h", "中" * 710000)["retained"])
        now += 600
        cache.expire()
        self.assertEqual(cache.total, 0)
        self.assertEqual(cache.sizes, {})
        old = save("h")["result_ref"]
        now += 599
        read(old)
        now += 1
        with self.assertRaises(FusionError) as caught:
            read(old)
        self.assertEqual(caught.exception.code, "RESULT_NOT_FOUND")
        self.assertFalse(cache.save("a", "h", None, "get_bindings", {}, {})["retained"])

    def test_binding_rows_and_gaps(self):
        stages = {"ps": {"textures": list(range(20)), "errors": ["unresolved"], "complete": False}}
        data = dict(stage_textures=stages, io=dict(in_tex=["贴图" * 100] * 24), state={})
        brief = project("get_bindings", data, dict(view="brief", fields=["io"]))
        self.assertEqual(brief["binding_gaps"]["stage_textures.ps"]["errors"], ["unresolved"])
        self.assertEqual(brief["omitted_rows"]["io.in_tex"] + len(brief["io"]["in_tex"]), 24)
        self.assertEqual(len(data["io"]["in_tex"]), 24)
        cache = Snapshots(lambda: 0)
        ref = cache.save("a", "h", "one", "get_bindings", data, {})["result_ref"]
        page = cache.read("a", "h", "one", dict(result_ref=ref, fields=["stage_textures", "io"], offset=19, limit=3))
        self.assertEqual(page["payload"]["stage_textures"]["ps"]["textures"], [19])
        self.assertIsNone(page["pages"]["stage_textures.ps.textures"]["next_offset"])
        self.assertEqual(page["pages"]["io.in_tex"]["next_offset"], 22)


class OfflineReplay:
    def __init__(self, config):
        self.artifacts = Artifacts(config.output_dir, config.inline_bytes)
        self.replay_epoch = "one"
        self.backends = {"gui": self}
        self.calls = 0
        self.resume = asyncio.Event()
        self.resume.set()

    async def execute(self, name, args, *, session_verified=False, retain=False):
        if name == "open_capture":
            return dict(ok=True, data=dict(replay_epoch=self.replay_epoch))
        assert session_verified and retain
        self.calls += 1
        await self.resume.wait()
        if name == "get_bindings":
            data = dict(binding_kind="actual_resources", result=dict(ok=True, data=dict(eid=1, state={}, shader={})))
        else:
            data = dict(ok=True, data=probe())
        return dict(ok=True, data=data, meta={}, backend="gui")

    async def require_session(self, **kwargs):
        self.calls += 1

    async def close(self):
        pass


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        config = Config.from_environment()
        config.output_dir = Path(folder.name)
        config.inline_bytes = 50000
        path = config.output_dir / "empty.rdc"
        path.touch()
        self.gateway = SharedRouter(config, router_factory=OfflineReplay)
        self.addAsyncCleanup(self.gateway.close)
        self.args = dict(capture_path=str(path), backend="gui", window_id="private")
        current_client.set("alice")
        self.handle = (await self.gateway.execute("open_capture", self.args))["capture_id"]
        self.router = self.gateway.handles[self.handle][1].router

    async def save(self, name="probe_pixels"):
        return await self.gateway.execute(name, dict(capture_id=self.handle, retain=True, view="brief"))

    async def read(self, ref, fields, **args):
        args.setdefault("capture_id", self.handle)
        return (await self.gateway.execute("read_result", dict(result_ref=ref, fields=fields, **args)))["data"]

    async def error(self, code, operation):
        with self.assertRaises(FusionError) as caught:
            await operation
        self.assertEqual(caught.exception.code, code)

    async def test_local_read_and_epoch(self):
        result = await self.save()
        self.assertNotIn("items", result["data"]["data"]["samples"][0]["pixel_history"])
        ref = result["meta"]["result_ref"]
        before = self.router.calls
        page = await self.read(ref, ["fragments", "failures"], offset=1, limit=2)
        self.assertEqual(page["source_epoch"], "one")
        self.assertEqual(page["pages"]["fragments"]["next_offset"], 3)
        self.assertIsNone(page["pages"]["failures"]["next_offset"])
        self.assertEqual([(r["index"], r["history_index"]) for r in page["payload"]["fragments"]], [(0, 4), (1, 3)])
        self.assertEqual(page["payload"]["samples"][1]["pixel_history"]["next_offset"], 5)
        await self.error("INVALID_ARGUMENT", self.read(ref, ["picks"], limit=257))
        await self.error("INVALID_ARGUMENT", self.read(ref, ["picks"], offset=True))
        self.assertEqual(before, self.router.calls)
        current_client.set("bob")
        await self.error("RESULT_NOT_FOUND", self.read(ref, ["picks"]))
        other = (await self.gateway.execute("open_capture", self.args))["capture_id"]
        await self.error("RESULT_NOT_FOUND", self.read(ref, ["picks"], capture_id=other))
        current_client.set("alice")
        self.router.replay_epoch = "two"
        reopened = await self.gateway.execute("open_capture", self.args)
        self.assertEqual(reopened["data"]["replay_epoch"], "two")
        await self.error("RESULT_NOT_FOUND", self.read(ref, ["picks"]))
        self.assertFalse(self.gateway.snapshots.rows)

    async def test_bindings_and_cleanup(self):
        saved = await self.save("get_bindings")
        self.assertNotIn("shader", saved["data"]["result"]["data"])
        ref = saved["meta"]["result_ref"]
        await self.error("NOT_CAPTURED", self.read(ref, ["stage_textures"]))
        self.assertEqual((await self.read(ref, ["shader"]))["payload"]["binding_kind"], "actual_resources")
        self.gateway.disconnect("alice")
        await self.error("RESULT_NOT_FOUND", self.read(ref, ["state"]))
        self.router.artifacts.inline_bytes = 32
        result = await self.save()
        self.assertTrue(result["meta"]["full_result_in_artifact"])
        self.assertNotIn("items", Path(result["data"]["artifact"]).read_text(encoding="utf-8"))
        ref = result["meta"]["result_ref"]
        artifact = await self.read(ref, ["fragments"])
        self.assertTrue(json.loads(Path(artifact["artifact"]).read_text(encoding="utf-8"))["snapshot"])
        await self.gateway.execute("release_capture", {"capture_id": self.handle})
        self.assertFalse(self.gateway.snapshots.rows)
        await self.error("RESULT_NOT_FOUND", self.read(ref, ["fragments"]))

    async def test_disconnect_during_replay(self):
        self.router.resume.clear()
        task = asyncio.create_task(self.save())
        queued = asyncio.create_task(self.save())
        await asyncio.sleep(0)
        self.gateway.disconnect("alice")
        self.router.resume.set()
        self.assertFalse((await task)["meta"]["retained"])
        self.assertFalse((await queued)["meta"]["retained"])
        self.assertFalse(self.gateway.snapshots.rows)


if __name__ == "__main__":
    unittest.main()
