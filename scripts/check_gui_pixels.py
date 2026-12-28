"""P3 integration checks. Only the test-owned Vulkan replay is opened."""
import sys
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from check_gui_exports import GuiReplay, ROOT, FIXTURE
from renderdoc_mcp_fusion.errors import FusionError
from renderdoc_mcp_fusion.server import SPECS

sys.path.insert(0, str(ROOT / "bridge_extension/renderdoc_fusion_bridge"))
from domains.pixel_history_index import PixelHistoryIndex


class CacheChecks(unittest.TestCase):
    def test_limits_and_detachment(self):
        index = PixelHistoryIndex(80, 2, 64)
        self.assertTrue(index.put(1, [{"eventId": 7}]))
        index.put(2, [])
        index.get(1)[0]["eventId"] = 0
        index.put(3, [])
        self.assertEqual(index.get(1), [{"eventId": 7}])
        self.assertIsNone(index.get(2))
        self.assertFalse(index.put(4, ["x" * 65]))
        index.clear()
        self.assertEqual(index.size, 0)
        self.assertIsNone(index.get(1))

    def test_same_event_across_three_pages(self):
        # The Vulkan fixture has no long run of fragments at one event.
        with patch.dict(sys.modules, renderdoc=SimpleNamespace()):
            from domains.pixel_probe import PixelProbeMixin
        probe = PixelProbeMixin()
        probe._replay_epoch = "test"
        cache = PixelHistoryIndex(max_points=1)
        probe._capture_cache = {"pixel_history": cache}
        probe._analysis_check_fatal = lambda controller: None
        fragments = [SimpleNamespace(eventId=11, primitiveID=i) for i in range(250)]
        controller = SimpleNamespace(PixelHistory=Mock(return_value=fragments))
        texture = SimpleNamespace(resourceId=130, msSamp=1, width=500, height=500,
                                  format=SimpleNamespace(Name=lambda: "R8_UNORM"))
        probe._query_eid = lambda *_: 11
        probe._query_resource = lambda *_: texture
        probe._query_subresource = lambda *_: SimpleNamespace(mip=0, slice=0, sample=0)
        probe._query_cast = lambda *_: "Typeless"
        probe._set_frame_event = Mock()

        def read(x, offset):
            params = dict(points=[dict(x=x, y=1, offset=offset)], include=["history"],
                          expected_epoch="test", limit=100)
            return probe._p3_pixels(controller, params)["samples"][0]["pixel_history"]

        pages = [read(1, offset) for offset in (0, 100, 200)]
        self.assertEqual([p["next_offset"] for p in pages], [100, 200, None])
        self.assertEqual([row for p in pages for row in p["items"]], [vars(row) for row in fragments])
        controller.PixelHistory.assert_called_once()
        probe._set_frame_event.assert_called_once()
        read(2, 0)
        self.assertEqual(read(1, 100), pages[1])
        self.assertEqual(controller.PixelHistory.call_count, 3)

    def test_disjoint_pages_keep_final_observation_and_order(self):
        with patch.dict(sys.modules, renderdoc=SimpleNamespace()):
            from domains.pixel_probe import PixelProbeMixin
            from domains.query_api import QueryAPIServiceMixin
        probe = PixelProbeMixin()
        probe._replay_epoch = "test"
        cache = PixelHistoryIndex()
        probe._capture_cache = {"pixel_history": cache}
        probe._analysis_check_fatal = lambda controller: None
        probe._set_frame_event = Mock()
        tex = SimpleNamespace(resourceId=8, msSamp=1, width=10, height=10,
                              format=SimpleNamespace(Name=lambda: "R32_UINT"))
        sub = SimpleNamespace(mip=0, slice=0, sample=0)
        probe._query_eid = lambda *_: 11
        probe._query_resource = lambda *_: tex
        probe._query_subresource = lambda *_: sub
        probe._query_cast = lambda *_: "Typeless"
        fragments = [SimpleNamespace(eventId=11, primitiveID=i,
                                     postMod={"col": {"uintValue": [int(i == 450)]}}) for i in range(451)]
        controller = SimpleNamespace(PixelHistory=Mock(return_value=fragments),
                                     PickPixel=Mock(return_value={"uintValue": [0]}))
        params = dict(points=[dict(x=1, y=1, offset=i) for i in (350, 98, 0, 98, 500)],
                      expected_epoch="test", limit=4)
        cold = probe._p3_pixels(controller, params)
        warm = probe._p3_pixels(controller, params)
        self.assertEqual(cold["samples"], warm["samples"])
        self.assertEqual(warm["stats"]["history_hits"], 1)
        self.assertEqual([m["index"] for m in warm["missing"]], list(range(5)))
        for i, sample in enumerate(cold["samples"]):
            start = params["points"][i]["offset"]
            page = sample["pixel_history"]
            self.assertEqual(page["total"], 451)
            self.assertEqual(sample["conflicts"], ["R"])
            self.assertEqual(page["items"], [vars(f) for f in fragments[start:start+4]])
        with patch("domains.pixel_history_index.json.loads", wraps=json.loads) as decode:
            history = probe._p3_pixels(controller, dict(params, points=params["points"][:1], include=["history"]))
            self.assertEqual(decode.call_count, 1)
            self.assertTrue(history["complete"])
        probe._query_pixel = lambda *_: (tex, sub, 1, 1, "Typeless")
        probe._query = lambda p, collect, **kw: collect(controller)
        page, more = QueryAPIServiceMixin.pixel_history(probe, dict(eid=11, offset=98, limit=4))
        self.assertTrue(more)
        self.assertEqual(page["items"], cold["samples"][1]["pixel_history"]["items"])
        probe._set_frame_event.reset_mock()
        full = probe._p3_pixels(controller, dict(points=[dict(x=1, y=1)]), full_history=True, positioned=True)
        probe._set_frame_event.assert_not_called()
        self.assertEqual(full["samples"][0]["pixel_history"]["items"], [vars(f) for f in fragments])
        controller.PixelHistory.assert_called_once()

    def test_over_budget_is_not_a_partial_cache_hit(self):
        from domains.pixel_history_index import HistoryWindow
        cache = PixelHistoryIndex(max_item=5000)
        rows = [dict(eventId=i, payload="a" * 80) for i in range(402)]
        window = HistoryWindow([199], 2, True)
        self.assertFalse(cache.put(1, iter(rows), window))
        self.assertIsNone(cache.get(1))
        self.assertEqual(len(window), len(rows))
        self.assertEqual([window[199], window[200], window[-1]], [rows[199], rows[200], rows[-1]])
        self.assertEqual(set(window.kept), {1, 2})
        self.assertFalse(cache.put(2, [{"value": {"serialization_error": "bad"}}]))
        self.assertEqual(cache.size, 0)

    def test_public_contract(self):
        specs = dict((name, spec) for name, _, spec in SPECS)
        for name in ("diagnose_draw", "get_descriptor_access", "probe_pixels", "read_result"):
            self.assertIn("capture_id", specs[name]["required"])
            self.assertNotIn("overlay_dir", specs[name]["properties"])
        self.assertNotIn("retain", specs["read_result"]["properties"])


class PixelProbe(GuiReplay):
    target = dict(event_id=11, resource_id="ResourceId::130")
    points = [dict(x=x, y=y) for x, y in [(250, 250), (100, 100), (200, 270), (300, 260)]]

    async def query(self, name, **kwargs):
        return (await self.router.execute(name, kwargs))["data"]

    async def test_points_and_pages(self):
        target, points = self.target, self.points
        first = await self.query("probe_pixels", **target, points=points, view="full", limit=1)
        data = first["data"]
        epoch = data["replay_epoch"]
        self.assertTrue(epoch)
        self.assertEqual(data["stats"]["pick_calls"], 4)
        self.assertEqual(data["stats"]["history_calls"], 4)
        self.assertEqual(first["meta"]["restore_seeks"], 1)
        self.assertEqual(first["meta"]["replay_seeks"], 1)
        self.assertEqual(len(data["samples"]), 4)
        for point, row in zip(points, data["samples"]):
            history = row["pixel_history"]
            items = list(history["items"])
            while history["next_offset"] is not None:
                more = await self.query("probe_pixels", **target, points=[dict(point, offset=history["next_offset"])],
                                        expected_epoch=epoch, include=["history"], limit=1, view="full")
                self.assertEqual(more["data"]["stats"]["history_calls"], 0)
                self.assertEqual(more["meta"]["replay_seeks"], 0)
                history = more["data"]["samples"][0]["pixel_history"]
                items.extend(history["items"])
            self.assertEqual(len(items), history["total"])
            picked = await self.query("pick_pixel", **target, **point)
            self.assertEqual(picked["data"], row["pick_pixel"])
            old = await self.query("pixel_history", **target, **point)
            self.assertEqual(old["data"]["items"], items)
        self.assertTrue(data["samples"][0]["pixel_history"]["total"])
        mixed = (await self.query("probe_pixels", **target, points=[points[0], points[0], dict(x=500, y=0)]))["data"]
        self.assertFalse(mixed["complete"])
        self.assertEqual([r["index"] for r in mixed["samples"]], [0, 1, 2])
        self.assertEqual(mixed["stats"]["history_hits"], 1)
        self.assertEqual(mixed["stats"]["pick_calls"], 1)
        self.assertEqual(mixed["errors"][0]["index"], 2)
        self.assertNotIn("items", mixed["samples"][0]["pixel_history"])
        await self.gui.call("close_capture", {})
        await self.gui.call("open_capture", {"path": str(FIXTURE), "wait": 30})
        with self.assertRaises(FusionError) as stale:
            await self.query("probe_pixels", **target, points=points[:1], expected_epoch=epoch)
        self.assertEqual(stale.exception.code, "STALE_EVIDENCE")

    async def test_views_and_batch(self):
        old = (await self.query("get_bindings", event_id=11))["result"]["data"]
        selected = dict(event_id=11, fields=["state", "io"])
        direct = (await self.query("get_bindings", **selected))["result"]["data"]
        self.assertEqual(direct["state"], old["state"])
        self.assertEqual(direct["io"], old["io"])
        self.assertNotIn("shader", direct)
        batch = await self.query("batch_query", queries=[
            dict(tool="get_bindings", arguments=selected),
            dict(tool="get_descriptor_access", arguments=dict(event_id=11, stage="ps", category="srv"))])
        self.assertEqual(batch["failed"], 0, batch)
        self.assertEqual(batch["items"][0]["data"]["result"]["data"], direct)
        self.assertTrue(batch["items"][1]["data"]["data"]["items"])
        for args in (dict(fields=["other"]), dict(fields=["stage_textures"])):
            with self.assertRaises(FusionError):
                await self.query("get_bindings", event_id=11, **args)
        with self.assertRaises(FusionError):
            await self.query("call_backend_tool", tool_name="diagnose_draw", arguments=dict(eid=11))
        self.router.features.clear()
        with self.assertRaises(FusionError) as old_window:
            await self.query("probe_pixels", **self.target, points=self.points)
        self.assertEqual(old_window.exception.code, "UNSUPPORTED_OPERATION")
        self.assertEqual((await self.query("get_bindings", event_id=11))["result"]["data"], old)


if __name__ == "__main__":
    unittest.main(verbosity=2)
