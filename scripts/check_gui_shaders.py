"""GUI search/lookup contract and value-only cache regressions."""
from types import SimpleNamespace
import sys
import unittest

from check_gui_exports import FIXTURE, ROOT, GuiReplay
from renderdoc_mcp_fusion.errors import FusionError
from renderdoc_mcp_fusion.server import SPECS
from renderdoc_mcp_fusion.shared_router import CAPTURE_TOOLS

sys.path.insert(0, str(ROOT / "bridge_extension/renderdoc_fusion_bridge/domains"))
from shader_index import ShaderIndex, Variant, match_lines


class ShaderSearch(GuiReplay):
    async def query(self, name, **args):
        return (await self.router.execute(name, args))["data"]

    async def test_search_and_reopen(self):
        self.assertIn("search_shaders", CAPTURE_TOOLS)
        spec = next(s for name, _, s in SPECS if name == "search_shaders")
        self.assertEqual(set(spec["required"]), {"stage", "pattern", "capture_id"})
        with self.assertRaises(FusionError) as failed:
            await self.query("search_shaders", stage="ps", pattern="  ")
        self.assertEqual(failed.exception.code, "BACKEND_ERROR", failed.exception.details)
        self.assertEqual(failed.exception.details["code"], "invalid_params")

        args = dict(stage="ps", eid_min=11, eid_max=11, context_lines=0)
        first = await self.query("search_shaders", pattern="sPiR-v", **args)
        self.assertTrue(first["data"]["complete"], first)
        hit, = first["data"]["items"]
        self.assertEqual(hit["eid"], 11)
        self.assertEqual(first["meta"]["replay_seeks"], 1)
        self.assertEqual(first["meta"]["disassemblies"], 1)

        warm = await self.query("search_shaders", pattern="shader", **args)
        self.assertEqual(warm["meta"]["disassemblies"], 0)
        self.assertEqual(warm["meta"]["replay_seeks"], 0)
        hit, = warm["data"]["items"]
        shader = await self.query("get_shader_info", stage="ps", mode="disasm", event_id=11,
                                  offset=hit["line"] - 1, max_lines=1)
        self.assertEqual(shader["data"]["text"], hit["lines"][0]["text"])
        self.assertEqual(shader["data"]["shader"]["sid"], hit["shader_id"])
        lookup = await self.query("find_draws_by_shader", shader_id=hit["shader_id"], stage="ps")
        self.assertEqual(lookup["meta"]["replay_seeks"], 0)
        self.assertEqual([row["eid"] for row in lookup["data"]["items"]], [11])

        await self.gui.call("close_capture", {})
        await self.gui.call("open_capture", {"path": str(FIXTURE)})
        reopened = await self.query("search_shaders", pattern="sPiR-v", **args)
        self.assertEqual(reopened["data"], first["data"])
        self.assertEqual(reopened["meta"]["replay_seeks"], 1)


class IndexTests(unittest.TestCase):
    def test_distinct_entries_and_eviction(self):
        cache = ShaderIndex(budget=6)
        key = Variant("p", "s", "ps", "entry", "text")
        other = key._replace(entry="another")
        cache.remember(key, {"text": "中"})
        cache.remember(other, {"text": "abc"})
        self.assertEqual(cache.lookup(key)["text"], "中")
        cache.remember(key._replace(stage="vs"), {"text": "12"})
        self.assertIsNone(cache.lookup(other))
        self.assertEqual(cache.size, 5)
        cache.remember(other, {"text": "1234567"})
        self.assertEqual(cache.size, 5)
        cache.clear()
        self.assertIsNone(cache.lookup(key))

    def test_cursor_and_nested_actions(self):
        cache = ShaderIndex()
        leaf = SimpleNamespace(eventId=7, flags=1, children=[])
        root = SimpleNamespace(eventId=42, flags=1, children=[leaf])
        controller = SimpleNamespace(GetRootActions=lambda: [root])
        self.assertEqual(cache.candidates(controller, 1, 1, 42, 0, 1), ([7], 2))
        self.assertEqual(cache.candidates(controller, 1, 1, 42, 7, 1), ([42], 1))
        self.assertEqual(cache.candidates(controller, 1, 1, 9, 42, 1), ([], 0))

    def test_literal_and_clipped_context(self):
        result = match_lines("head\n" + "x" * 1000 + "[A-Z]\n[A-Z]", "[a-z]", 1)
        self.assertEqual((result["line"], result["matching_lines"]), (2, 2))
        self.assertTrue(result["lines"][1]["clipped"])
        self.assertIn("[A-Z]", result["lines"][1]["text"])
        self.assertIsNone(match_lines("ABC", "[a-z]", 1))


if __name__ == "__main__":
    unittest.main(verbosity=2)
