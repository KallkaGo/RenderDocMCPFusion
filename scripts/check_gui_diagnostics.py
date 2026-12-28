"""Run pure evidence checks, then one isolated hidden vkcube GUI replay."""
from pathlib import Path
import struct
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import patch

from check_gui_exports import ROOT, GuiReplay
from renderdoc_mcp_fusion.errors import FusionError

sys.path.insert(0, str(ROOT / "bridge_extension/renderdoc_fusion_bridge"))
from domains.draw_diagnostics import FAILURES, _save_overlay, _select, _summary


COLOR = dict(kind="color", rid="ResourceId::1", color_slot=0, first_mip=1, num_mips=1, first_slice=3,
             num_slices=1, sample_count=1, format="R32_UINT", component_type="UInt", view_format="R32_UINT")


def fragment(a, b, eid=11, **flags):
    def value(v):
        return dict(col={"uintValue": [v, 0, 0, 0]}, depth=-1, stencil=0)

    row = dict.fromkeys(FAILURES, False)
    row.update(eventId=eid, preMod=value(a), postMod=value(b), directShaderWrite=False)
    row.update(flags)
    return row


def summarize(rows, *, end=11, cast="Typeless", **params):
    history = dict(items=rows, offset=0, complete=True, total=len(rows), next_offset=None)
    return _summary(dict(index=3, pixel_history=history, **params), 11, end, COLOR, cast, ["depth", "stencil"])


class Evidence(unittest.TestCase):
    def test_partial_save_cleanup(self):
        # A failed native save may still leave a file. Never publish that file.
        closed = []
        output = Obj(SetTextureDisplay=lambda display: None, Display=lambda: None,
                     GetDebugOverlayTexID=lambda: 9, Shutdown=lambda: closed.append(True))

        def save(options, path):
            Path(path).write_bytes(b"partial")
            return Obj(code=1, Message=lambda: "save failed")

        controller = Obj(CreateOutput=lambda window, kind: output, SaveTexture=save)
        service = Obj(_set_frame_event=lambda *args, **kwargs: None, _analysis_check_fatal=lambda c: None,
                      _overlay_enum=lambda mode: mode, _valid_resource_id=bool)
        rd = Obj(CreateHeadlessWindowingData=lambda w, h: None, ReplayOutputType=Obj(Texture=1),
                 TextureDisplay=lambda: Obj(subresource=Obj()), TextureSave=lambda: Obj(slice=Obj()),
                 FileType=Obj(PNG=1), AlphaMapping=Obj(Preserve=1), ResultCode=Obj(Succeeded=0))
        with TemporaryDirectory() as folder, patch.dict(sys.modules, {
            "renderdoc": rd, "domains.analysis": Obj(_ReplayFatalError=ConnectionError),
        }):
            with self.assertRaisesRegex(RuntimeError, "save failed"):
                _save_overlay(service, controller, 11, "depth", Obj(resourceId=1, width=5, height=5), folder)
            self.assertEqual(closed, [True])
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_selection(self):
        views = [COLOR, dict(COLOR, color_slot=1, first_slice=4)]
        self.assertIsNone(_select(views, dict(rid=COLOR["rid"])))
        selected, sub = _select(views, dict(slice_index=4))
        self.assertEqual(selected["color_slot"], 1)
        self.assertEqual(sub, dict(mip=1, slice_index=4, sample=0))
        for params in (dict(color_slot=0, slice_index=4), dict(rid=2), dict(mip=0), dict(sample=1)):
            with self.assertRaisesRegex(ValueError, "TARGET_MISMATCH"):
                _select(views, params)
        self.assertIsNone(_select([dict(COLOR, sample_count=4)], {}))
        self.assertIsNone(_select([dict(COLOR, num_slices=4)], {}))

    def test_mixed(self):
        rows = [fragment(1, 1, depthTestFailed=True, stencilTestFailed=True),
                fragment(1, 0xffffffff), fragment(0xffffffff, 1)]
        rows[0]["postMod"]["stencil"] = 1
        p, details = summarize(rows)
        self.assertEqual((p["fragments"], p["passed"], p["rejected"], p["unknown"]), (3, 2, 1, 0))
        self.assertEqual(p["failed"], {"depthTestFailed": 1, "stencilTestFailed": 1})
        self.assertEqual(p["common_failures"], [])
        self.assertEqual(p["color_change"], "unchanged")
        self.assertEqual(p["depth_change"], "unknown")
        self.assertEqual(p["changed_channels"], ["R", "stencil"])
        self.assertTrue(p["changed_within_event"])
        self.assertEqual([d["history_index"] for d in details], [0, 1, 2])
        for flag in FAILURES:
            row = fragment(0, 0, **{flag: True})
            self.assertEqual(summarize([row, row])[0]["common_failures"], [flag])
        self.assertEqual(summarize(rows[:1])[0]["stencil_change"], "changed")

    def test_seek_reuse_is_limited_to_the_same_unmodified_event(self):
        rd = Obj(ActionFlags=Obj(Drawcall=1), ShaderStage=Obj(Vertex=1))
        with patch.dict(sys.modules, renderdoc=rd):
            from domains.draw_diagnostics import DrawDiagnosticsMixin
            from domains.pixel_probe import PixelProbeMixin

            class Probe(DrawDiagnosticsMixin, PixelProbeMixin):
                pass

            probe = Probe()
            seeks = []
            probe._replay_epoch = None
            from domains.pixel_history_index import PixelHistoryIndex
            probe._capture_cache = {"pixel_history": PixelHistoryIndex()}
            pipe = Obj(GetShader=lambda stage: 1)
            ctrl = Obj(GetPipelineState=lambda: pipe, PickPixel=lambda *_: {}, PixelHistory=lambda *_: [])
            probe._set_frame_event = lambda c, e, force: seeks.append((e, force))
            probe._analysis_check_fatal = lambda c: None
            probe._get_action_index = lambda: {"valid_eids": {11, 12}, "by_eid": {11: Obj(flags=1)}}
            probe._analysis_action = lambda action: {}
            probe._p3_execute = lambda params, collect, name: collect(ctrl)
            probe._query_eid = lambda c, p: p["eid"]
            probe._query_resource = lambda *_: Obj(resourceId=1, width=16, height=16, msSamp=1,
                                                  format=Obj(Name=lambda: "R32_UINT"))
            probe._query_subresource = lambda *_: Obj(mip=1, slice=3, sample=0)
            probe._query_cast = lambda *_: "Typeless"
            params = dict(eid=11, points=[dict(x=0, y=0)])
            with (patch("domains.draw_diagnostics._targets", return_value=[COLOR]),
                  patch("domains.draw_diagnostics._state", return_value={}),
                  patch("domains.draw_diagnostics._overlays"), TemporaryDirectory() as tmp):
                self.assertTrue(probe.diagnose_draw(params)["complete"])
                self.assertEqual(seeks, [(11, True)])
                seeks.clear()
                probe.diagnose_draw(dict(params, observation_event_id=12))
                self.assertEqual(seeks, [(11, True), (12, True)])
                seeks.clear()
                probe.diagnose_draw(dict(params, overlays=["depth"], overlay_dir=tmp))
                self.assertEqual(seeks, [(11, True), (11, True)])

    def test_full_history(self):
        rows = [fragment(1, 1)] * 110 + [fragment(1, 2), fragment(2, 2, 13), fragment(2, 3, 15)]
        p, details = summarize(rows, end=17)
        self.assertEqual((p["fragments"], p["color_change"], p["next_change_eid"]), (111, "changed", 15))
        self.assertTrue(p["details_truncated"])
        self.assertEqual(len(details), 100)
        self.assertEqual((details[-1]["index"], details[-1]["history_index"]), (3, 112))

    def test_unknowns(self):
        row = fragment(0, 1)
        for point, status in ((summarize([])[0], "no_record"),
                              (summarize([row], cast="Float")[0], "format_conflict"),
                              (summarize([row], conflicts=["R"])[0], "observation_conflict"),
                              (summarize([dict(row, directShaderWrite=True)])[0], "uncertain_write")):
            self.assertEqual((point["status"], point["color_change"]), (status, "unknown"))
        self.assertEqual(summarize([dict(row, preMod=None)])[0]["color_change"], "unknown")
        p, _ = _summary(dict(pixel_history=dict(items=[row], complete=False)), 11, 12, COLOR, "Typeless", [])
        self.assertEqual(p["status"], "incomplete_history")


class DrawDiagnostics(GuiReplay):
    async def test_diagnostics(self):
        async def diagnose(eid=11, **args):
            response = await self.router.execute("diagnose_draw", dict(event_id=eid, view="full", **args))
            return response["data"]["data"]

        points = [dict(x=250, y=250), dict(x=100, y=100)]
        base = await diagnose(points=points)
        self.assertTrue(base["complete"], base)
        self.assertNotIn("overlays", base)
        self.assertEqual(base["state"]["api"], "Vulkan")
        self.assertEqual(base["state"]["blend"][0]["write_mask"], 15)
        self.assertEqual(base["target"]["rid"], "ResourceId::130")
        self.assertEqual(base["samples"][0]["color_change"], "changed")
        self.assertNotIn("stencil_change", base["samples"][0])
        self.assertEqual(base["samples"][1]["status"], "no_record")
        old = await self.router.execute("pixel_history", dict(event_id=11, resource_id="ResourceId::130", **points[0]))
        self.assertEqual([r for r in old["data"]["data"]["items"] if r["eventId"] == 11],
                         [{k: v for k, v in r.items() if k not in ("index", "history_index")} for r in base["fragments"]])
        with self.assertRaises(FusionError) as error:
            await diagnose(resource_id="ResourceId::153", color_slot=0)
        self.assertEqual(error.exception.code, "TARGET_MISMATCH")
        self.assertEqual((await diagnose(10))["status"], "unsupported_action")
        result = await diagnose(resource_id="ResourceId::153", points=points[:1], overlays=["depth"])
        self.assertEqual(result["overlays"][0]["reason"], "unsupported_subresource")
        self.assertNotIn("color_change", result["samples"][0])
        paths = set()
        for modes in (["drawcall", "depth"], ["backface_cull", "wireframe"], ["viewport_scissor", "stencil"]):
            data = await diagnose(points=points, observation_event_id=12, overlays=modes)
            self.assertEqual(data["complete"], "stencil" not in modes, data["errors"])
            self.assertEqual(data["fragments"], base["fragments"])
            for item in data["overlays"]:
                if item["mode"] == "stencil":
                    self.assertEqual(item["reason"], "no_stencil_attachment")
                    self.assertNotIn("path", item)
                    continue
                path = Path(item["path"])
                self.assertTrue(path.is_relative_to(self.out))
                self.assertEqual(path.read_bytes()[16:24], struct.pack(">II", 500, 500))
                paths.add(path)
        self.assertEqual(len(paths), 5)
        self.assertEqual(set(self.out.rglob("*.png")), paths)


if __name__ == "__main__":
    unittest.main(verbosity=2)
