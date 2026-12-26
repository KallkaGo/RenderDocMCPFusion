"""Descriptor evidence regressions, plus a private Vulkan GUI replay."""
import sys
from types import SimpleNamespace as NS
import unittest

from check_gui_exports import FIXTURE, ROOT, GuiReplay

sys.path.insert(0, str(ROOT / "bridge_extension/renderdoc_fusion_bridge/domains"))
from descriptor_access import _describe, _scan


def binding(element, index=0, unused=False):
    return NS(access=NS(index=index, arrayElement=element, descriptorStore="ResourceId::8",
                        byteOffset=element * 32, byteSize=32, staticallyUnused=unused),
              descriptor=NS(resource="ResourceId::6", firstMip=element, view="ResourceId::9"))


DECL = NS(name="t", bindArraySize=0xffffffff, fixedBindSetOrSpace=2, fixedBindNumber=5)


class DescriptorTests(unittest.TestCase):
    def test_provenance_and_heap(self):
        for api, unused, kind in [("D3D11", False, "static_reflection"), ("Vulkan", False, "unknown"),
                                  ("D3D12", True, "static_unused")]:
            row = _describe(binding(2, unused=unused), "ps", "srv", [DECL], api)
            self.assertEqual(row["evidence_kind"], kind)
            self.assertIsNone(row["accessed"])
        item = binding(7, 0xffff)
        item.descriptor.resource = "ResourceId::Null"
        row = _describe(item, "cs", "srv", [DECL], "D3D12")
        self.assertIsNone(row["bound"])
        self.assertIsNone(row["location"]["binding"])
        self.assertEqual(row["location"]["byte_offset"], 224)
        self.assertTrue(row["unresolved"])

    def test_windows_filters_and_duplicate_rid(self):
        items = [binding(2), binding(1)] + [binding(3)] * 4095
        empty = lambda stage, used: []
        pipe = NS(GetShader=lambda stage: 1, GetShaderReflection=lambda stage: NS(readOnlyResources=[DECL]),
                  GetReadOnlyResources=lambda stage, used: items, GetReadWriteResources=empty,
                  GetConstantBlocks=empty, GetSamplers=empty)

        def query(**kwargs):
            errors = []
            page = _scan(pipe, [("ps", 1)], "Vulkan", dict(rid="6", limit=1, binding=5, **kwargs), errors)
            self.assertFalse(errors)
            return page

        first = query()
        self.assertEqual((first["raw_total"], first["window_matches"], first["next_scan_offset"]),
                         (4097, 4096, 4096))
        self.assertEqual(first["items"][0]["location"]["array_element"], 1)
        self.assertEqual(query(offset=first["next_offset"])["items"][0]["resource"]["first_mip"], 2)
        self.assertEqual(query(array_element=2)["window_matches"], 1)
        self.assertEqual(query(set_or_space=0)["window_matches"], 0)
        last = query(scan_offset=first["next_scan_offset"])
        self.assertIsNone(last["next_scan_offset"])
        self.assertIsNone(last["next_offset"])
        self.assertEqual(last["items"][0]["raw_index"], 4096)


class DescriptorReplay(GuiReplay):
    async def test_vkcube(self):
        async def read(**options):
            result = await self.gui.call("get_descriptor_access", dict(eid=11, view="full", **options),
                                         expected_capture_path=str(FIXTURE))
            return result["data"]

        page = await read()
        self.assertFalse(page["errors"], page)
        self.assertEqual(page["raw_total"], page["native_access_count"], page)
        self.assertTrue(all(row["accessed"] is None for row in page["items"]))
        srv = await read(stage="ps", category="srv", rid="ResourceId::97")
        self.assertTrue(srv["items"], page)
        row = srv["items"][0]
        self.assertTrue(row["declared"] and row["bound"], row)
        self.assertIsNotNone(row["location"]["binding"])
        self.assertIsNotNone(row["location"]["descriptor_store"])
        self.assertIsNotNone(row["resource"]["first_mip"])
        self.assertEqual(row["evidence_kind"], "unknown")
        first = await read(limit=1)
        self.assertEqual(first["next_offset"], 1)
        rest = await read(offset=1, expected_epoch=first["replay_epoch"])
        self.assertEqual(first["items"] + rest["items"], page["items"])
        observed = await read(evidence="observed")
        self.assertEqual(observed["status"], "unsupported")
        self.assertFalse(observed["complete"])
        self.assertTrue(observed["dynamic_reason"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
