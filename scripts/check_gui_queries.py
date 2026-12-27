"""Resource timeline and fused binding checks. GUI tests own a private replay."""
from types import SimpleNamespace
import sys
import unittest

from check_gui_exports import FIXTURE, ROOT, GuiReplay
from renderdoc_mcp_fusion.errors import FusionError

sys.path.insert(0, str(ROOT / "bridge_extension/renderdoc_fusion_bridge"))
from domains.base import BridgeService
from domains.usage_index import UsageIndex


def use(eid, name):
    return SimpleNamespace(eventId=eid, usage="ResourceUsage." + name, view="View")


def kind(name):
    return "write" if name.endswith(("Dst", "Discard", "Clear")) else "read"


class HistoryTests(unittest.TestCase):
    def test_cross_page_versions(self):
        records = [use(4, "CopyDst"), use(2, "Clear"), use(4, "CopySrc"), use(5, "Resource"),
                   use(6, "Discard"), use(7, "Resource"), use(8, "ResolveDst")]
        cache = UsageIndex()
        ctrl = SimpleNamespace(GetUsage=lambda rid: records)
        hist, hit = cache.read(ctrl, "1", kind)
        self.assertFalse(hit)
        first, count, cursor = hist.page(4, 7, 0, 1)
        self.assertEqual((first[0]["version_eid"], count, cursor), (4, 5, 1))
        page, _, cursor = hist.page(4, 7, cursor, 10)
        self.assertEqual([(u["eid"], u["version_eid"]) for u in page],
                         [(4, 2), (5, 4), (6, None), (7, None)])
        self.assertIsNone(cursor)
        self.assertEqual(hist.page(8, 8, 0, 1)[0][0]["version_eid"], 8)
        self.assertEqual(hist.page(9, 10, 0, 1), ([], 0, None))

    def test_eviction_and_failed_read(self):
        cache = UsageIndex(budget=3)
        values = {"a": [use(1, "Clear")], "b": [], "c": [use(3, "Resource")]*4}
        ctrl = SimpleNamespace(GetUsage=values.__getitem__)
        with self.assertRaises(KeyError):
            cache.read(ctrl, "missing", kind)
        values["missing"] = []
        for rid, expected in [("a", False), ("b", False), ("a", True), ("c", False), ("c", False),
                              ("missing", False), ("a", True), ("b", False)]:
            self.assertEqual(cache.read(ctrl, rid, kind)[1], expected)
        cache.clear()
        self.assertFalse(cache.read(ctrl, "b", kind)[1])


class ReplayPositionTests(unittest.TestCase):
    def test_only_coalesce_reads_inside_one_replay_callback(self):
        controller = SimpleNamespace(eid=None)
        calls, replays = [], []

        def select(eid, force):
            calls.append((eid, force))
            # RenderDoc skips the GPU replay if the controller is already there.
            if force or controller.eid != eid:
                controller.eid = eid
                replays.append(eid)

        controller.SetFrameEvent = select
        replay = SimpleNamespace(BlockInvoke=lambda fn: fn(controller))
        bridge = BridgeService(SimpleNamespace(Replay=lambda: replay, CurEvent=lambda: 11))

        def read(ctrl):
            bridge._set_frame_event(ctrl, 11)
            bridge._set_frame_event(ctrl, 11)  # Pipeline and shader in one packet.
            return ctrl.eid

        self.assertEqual(bridge._replay_invoke(read), 11)
        controller.SetFrameEvent(5, False)  # GUI selection and bridge memory still say 11.
        self.assertEqual(bridge._replay_invoke(read), 11)
        self.assertEqual(bridge._replay_invoke(read), 11)
        self.assertEqual(calls, [(11, True), (5, False), (11, False), (11, False)])
        self.assertEqual(replays, [11, 5, 11])


class Queries(GuiReplay):
    async def query(self, name, **args):
        return (await self.router.execute(name, args))["data"]

    async def test_fused_bindings(self):
        with self.assertRaises(FusionError) as invalid:
            await self.query("get_bindings", event_id=11, texture_stages="ps")
        self.assertEqual(invalid.exception.code, "INVALID_ARGUMENT")
        fused = await self.query("get_bindings", event_id=11, texture_stages="auto")
        self.assertEqual(fused["result"]["meta"]["replay_seeks"], 1)
        packet = fused["result"]["data"]
        stages = packet.pop("stage_textures")
        self.assertEqual(list(stages), ["ps"])
        old = await self.query("get_bindings", event_id=11)
        self.assertEqual(packet, old["result"]["data"])
        batch = await self.query("batch_query", queries=[
            dict(tool="get_bindings", arguments=dict(event_id=11, texture_stages="all"))])
        self.assertEqual(batch["transport"], "gui_native_batch")
        item = batch["items"][0]["data"]["result"]
        self.assertLessEqual(item["meta"]["replay_seeks"], 1)
        pages = item["data"]["stage_textures"]
        self.assertEqual(set(pages), {"vs", "ps"})
        self.assertEqual(stages["ps"], pages["ps"])
        for stage, page in pages.items():
            direct = await self.query("get_bound_textures", event_id=11, stage=stage)
            self.assertEqual(page, direct["data"])

    async def test_first_batch_binding_after_buffer_export(self):
        args = dict(event_id=11, texture_stages="auto")
        expected = (await self.query("get_bindings", **args))["result"]["data"]
        self.assertIn("ps", expected["pipe"]["sh"])
        # Buffer export positions the shared controller without selecting a GUI event.
        await self.query("export_buffer", event_id=5, resource_id="ResourceId::102", offset=0, length=16,
                         output_path=str(self.out / "early.bin"), compute_hash=False)
        batch = await self.query("batch_query", queries=[dict(tool="get_bindings", arguments=args)] * 2)
        self.assertEqual(batch["transport"], "gui_native_batch")
        self.assertEqual(batch["succeeded"], 2)
        for item in batch["items"]:
            packet = item["data"]["result"]
            self.assertEqual(packet["data"]["pipe"]["sh"], expected["pipe"]["sh"])
            self.assertEqual(packet["data"], expected)
            self.assertEqual(packet["meta"]["replay_seeks"], 1)

    async def test_usage_timeline(self):
        tool = "inspect_texture_usage"
        catalog = await self.query("list_backend_tools")
        schema = next(t["inputSchema"] for t in catalog["tools"] if t["name"] == tool)
        self.assertIn("timeline_only", schema["properties"])
        rid = "ResourceId::97"
        args = dict(rid=rid, timeline_only=True, limit=1)
        def request(**extra):
            return dict(tool="call_backend_tool", arguments=dict(tool_name=tool, arguments=dict(args, **extra)))
        batch = await self.query("batch_query", queries=[request(), request(rid="ResourceId::9999999"), request()])
        self.assertEqual(batch["transport"], "gui_native_batch")
        first, missing, second = batch["items"]
        self.assertFalse(missing["ok"])
        self.assertFalse(first["data"]["meta"]["usage_cache_hit"])
        self.assertTrue(second["data"]["meta"]["usage_cache_hit"])
        self.assertEqual(second["data"]["meta"]["replay_seeks"], 0)
        buffer = await self.query("call_backend_tool", tool_name=tool,
                                  arguments=dict(args, rid="ResourceId::102", limit=128))
        self.assertIn(11, [row["eid"] for row in buffer["data"]["items"]])
        page = first["data"]["data"]
        rows = list(page["items"])
        while page["next_offset"] is not None:
            self.assertEqual(page["next_offset"], len(rows))
            page = (await self.query("call_backend_tool", tool_name=tool,
                                     arguments=dict(args, offset=len(rows))))["data"]
            rows.extend(page["items"])
        self.assertTrue(rows)
        detailed = (await self.query("call_backend_tool", tool_name=tool,
                                     arguments=dict(rid=rid, limit=1000)))["data"]
        self.assertEqual([(r["eid"], r["type"], r["usage"]) for r in rows],
                         [(r["eid"], r["type"], r["usage"]) for r in detailed["items"]])
        for name in ("find_draws_by_resource", "find_draws_by_texture"):
            draws = await self.query(name, resource_id=rid)
            self.assertTrue(draws["meta"]["usage_cache_hit"])
            self.assertEqual([r["eid"] for r in draws["data"]["items"]], [11])
        invalid = await self.query("batch_query", queries=[request(offset=-1)])
        self.assertFalse(invalid["items"][0]["ok"])
        await self.gui.call("close_capture", {})
        await self.gui.call("open_capture", {"path": str(FIXTURE)})
        cold = await self.query("call_backend_tool", tool_name=tool, arguments=args)
        self.assertFalse(cold["meta"]["usage_cache_hit"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
