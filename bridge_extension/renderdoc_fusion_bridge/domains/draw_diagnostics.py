"""Draw-scoped attachment state and point evidence. No UI selection changes."""
from collections import Counter
import os
import struct
import tempfile

from .result_views import FAILURES, changed_channels, component, failed


_MODES = {"drawcall", "wireframe", "depth", "stencil", "backface_cull", "viewport_scissor"}
_PARAMS = {"eid", "rid", "color_slot", "mip", "slice_index", "sample", "type_cast", "points",
           "observation_event_id", "overlays", "overlay_dir", "view", "fields", "expected_epoch"}


def _delta(first, last, channels, fmt):
    unknown = not channels
    for channel in channels:
        a = component(first.get("preMod"), channel, fmt)
        b = component(last.get("postMod"), channel, fmt)
        if a is None or b is None:
            unknown = True
        elif a != b:
            return "changed"
    return "unknown" if unknown else "unchanged"


def _aspects(targets):
    ds = next((t for t in targets if t["kind"] == "depth_stencil"), None)
    if not ds:
        return []
    fmt = ds["view_format"] if ds["view_format"] != "UNDEFINED" else ds["format"]
    return [name for name, present in (("depth", fmt.startswith("D")), ("stencil", "S8" in fmt)) if present]


def _summary(sample, eid, end, target, cast, aspects):
    point = {k: v for k, v in sample.items() if k != "pixel_history"}
    history = sample.get("pixel_history") or {}
    rows = history.get("items", [])
    point["later"] = "not_checked" if end == eid else "unknown"
    if (not history.get("complete") or history.get("offset") != 0 or
            history.get("next_offset") is not None or len(rows) != history.get("total")):
        point["status"] = "incomplete_history"
        return point, []

    matches = [(i, row) for i, row in enumerate(rows) if row["eventId"] == eid]
    failures = Counter()
    passed = rejected = 0
    for _, row in matches:
        flags = failed(row)
        failures.update(flags)
        if flags:
            rejected += 1
        elif row.get("directShaderWrite") is False and all(row.get(k) is False for k in FAILURES):
            passed += 1
    point.update(fragments=len(matches), failed=dict(failures), passed=passed, rejected=rejected,
                 unknown=len(matches) - passed - rejected, status="observed" if matches else "no_record",
                 common_failures=[k for k, count in failures.items() if count == len(matches)])
    fmt = target["format"].upper()
    color = target["kind"] == "color"
    layout = fmt.split("_")[0]
    groups = {k: [k] for k in aspects}
    if color:
        groups["color"] = [k for k in "RGBA" if k in layout] if layout.startswith(("R", "B", "A")) else []
    if (cast not in ("Typeless", target["component_type"]) or not groups or
            (color and (not groups["color"] or target["view_format"] not in (fmt, "UNDEFINED")))):
        point["status"] = "format_conflict"
    elif sample.get("conflicts"):
        point["status"] = "observation_conflict"
    elif any(row.get("directShaderWrite") is not False for _, row in matches):
        point["status"] = "uncertain_write"

    observed = point["status"] == "observed"
    changed = set()
    if observed:
        for _, row in matches:
            changed.update(changed_channels(row, fmt))
    for name, keys in groups.items():
        net = _delta(matches[0][1], matches[-1][1], keys, fmt) if observed else "unknown"
        # A difference only in a rejected fragment cannot establish a write.
        if net == "changed" and changed.isdisjoint(keys):
            net = "unknown"
        point[name + "_change"] = net
    point["changed_channels"] = sorted(k for keys in groups.values() for k in keys if k in changed)
    if point["changed_channels"]:
        point["changed_within_event"] = True
    details = matches[:100]
    if end > eid and point["status"] in ("observed", "no_record"):
        tracked = groups["color"] if color else aspects
        uncertain = not rows
        for i, row in enumerate(rows):
            if not eid < row["eventId"] <= end:
                continue
            change = _delta(row, row, tracked, fmt)
            if (change == "unknown" or row.get("directShaderWrite") is not False
                    or (change == "changed" and set(tracked).isdisjoint(changed_channels(row, fmt)))):
                uncertain = True
            elif change == "changed":
                point["later"] = "change_observed" if uncertain else "changed_again"
                point["next_change_eid"] = row["eventId"]
                details = matches[:99] + [(i, row)]
                break
        else:
            if not uncertain:
                point["later"] = "no_change_observed"
    point["details_truncated"] = len(matches) + int("next_change_eid" in point) > len(details)
    return point, [dict(row, index=sample["index"], history_index=i) for i, row in details]


def _select(targets, params):
    rid, slot = params.get("rid"), params.get("color_slot")
    if rid is not None:
        rid = "ResourceId::" + str(int(str(rid).split("::")[-1]))
    choices = [t for t in targets if (rid is None or t["rid"] == rid)
               and (slot is None or t["color_slot"] == slot)]
    if rid is None and slot is None:
        choices = [t for t in choices if t["kind"] == "color"] or choices
    for key, start, count in (("mip", "first_mip", "num_mips"),
                              ("slice_index", "first_slice", "num_slices"),
                              ("sample", None, "sample_count")):
        if key in params:
            choices = [t for t in choices if t.get(start, 0) <= params[key] < t.get(start, 0) + t[count]]
    if not choices and (rid is not None or slot is not None or targets):
        raise ValueError("TARGET_MISMATCH: no attachment matches the requested view and subresource")
    if len(choices) != 1:
        return None
    t = choices[0]
    if any(k not in params and t[n] != 1 for k, n in
           (("mip", "num_mips"), ("slice_index", "num_slices"), ("sample", "sample_count"))):
        return None
    return t, {"mip": params.get("mip", t["first_mip"]),
               "slice_index": params.get("slice_index", t["first_slice"]), "sample": params.get("sample", 0)}


def _name(value):
    return str(value).split(".")[-1]


def _state(controller, action, missing):
    from .query_api import _json
    api = _name(controller.GetAPIProperties().pipelineType)
    result = dict(api=api, source="pipeline_configuration", num_indices=int(action.numIndices),
                  num_instances=int(action.numInstances))
    if api not in ("Vulkan", "D3D11", "D3D12"):
        missing.append(dict(scope="state", code="unsupported_api", api=api))
        return result
    vk = api == "Vulkan"
    native = getattr(controller, "Get" + api + "PipelineState")()
    try:
        if vk:
            raster = native.rasterizer
            pairs = native.viewportScissor.viewportScissors
            result.update(viewports=[_json(p.vp) for p in pairs], scissors=[_json(p.scissor) for p in pairs],
                          scissor_enabled=True, discard=raster.rasterizerDiscardEnable,
                          sample_mask=native.multisample.sampleMask)
        else:
            raster = native.rasterizer.state
            result.update(viewports=_json(native.rasterizer.viewports), scissors=_json(native.rasterizer.scissors),
                          scissor_enabled=True if api == "D3D12" else raster.scissorEnable,
                          sample_mask=native.rasterizer.sampleMask if api == "D3D12"
                          else native.outputMerger.blendState.sampleMask)
        result.update(cull=_name(raster.cullMode), front_ccw=raster.frontCCW, fill=_name(raster.fillMode))
    except AttributeError as exc:
        missing.append(dict(scope="state.raster", code="unavailable", reason=str(exc)))
    try:
        ds = native.depthStencil if vk else native.outputMerger.depthStencilState
        result["depth"] = dict(enabled=ds.depthTestEnable if vk else ds.depthEnable,
                               write=ds.depthWriteEnable if vk else ds.depthWrites, func=_name(ds.depthFunction))
        result["stencil"] = dict(enabled=ds.stencilTestEnable if vk else ds.stencilEnable,
                                 front=_json(ds.frontFace), back=_json(ds.backFace))
    except AttributeError as exc:
        missing.append(dict(scope="state.depth_stencil", code="unavailable", reason=str(exc)))
    try:
        blend = native.colorBlend if vk else native.outputMerger.blendState
        result["blend"] = [dict(slot=i, enabled=b.enabled, write_mask=int(b.writeMask),
                                color=_json(b.colorBlend), alpha=_json(b.alphaBlend))
                           for i, b in enumerate(blend.blends)]
        if not vk:
            result["independent_blend"] = blend.independentBlend
    except AttributeError as exc:
        missing.append(dict(scope="state.blend", code="unavailable", reason=str(exc)))
    return result


def _targets(service, controller, pipe, missing):
    from .analysis import _valid_resource
    views = list(enumerate(pipe.GetOutputTargets())) + [(None, pipe.GetDepthTarget())]
    targets = []
    for slot, view in views:
        if not _valid_resource(view.resource):
            continue
        rid = str(view.resource)
        t = dict(kind="depth_stencil" if slot is None else "color", color_slot=slot, rid=rid)
        targets.append(t)
        texture = service._usage_resource(controller, rid, True)
        if texture is None:
            missing.append(dict(scope="targets", rid=rid, code="texture_unavailable"))
            continue
        mip = int(view.firstMip)
        t.update(first_mip=mip, num_mips=int(view.numMips),
                 first_slice=int(view.firstSlice), num_slices=int(view.numSlices),
                 sample_count=int(texture.msSamp), format=texture.format.Name().upper(),
                 component_type=_name(texture.format.compType), view_format=view.format.Name().upper(),
                 width=max(1, int(texture.width) >> mip), height=max(1, int(texture.height) >> mip))
        layers = max(int(texture.arraysize), int(texture.depth) >> mip)
        if not (0 < t["num_mips"] <= texture.mips - mip and
                0 < t["num_slices"] <= layers - t["first_slice"] and t["sample_count"] > 0):
            missing.append(dict(scope="targets", rid=rid, code="unknown_view_range"))
    return targets


def _save_overlay(service, controller, eid, mode, texture, directory):
    import renderdoc as rd
    from .analysis import _ReplayFatalError
    width, height = int(texture.width), int(texture.height)
    final = os.path.join(directory, mode + ".png")
    with tempfile.TemporaryDirectory(dir=directory) as work:
        path = os.path.join(work, "overlay.png")
        service._set_frame_event(controller, eid, force=True)
        service._analysis_check_fatal(controller)
        output = controller.CreateOutput(rd.CreateHeadlessWindowingData(width, height), rd.ReplayOutputType.Texture)
        try:
            service._analysis_check_fatal(controller)
            display = rd.TextureDisplay()
            display.resourceId = texture.resourceId
            display.overlay = service._overlay_enum(mode)
            display.subresource.mip = display.subresource.slice = display.subresource.sample = 0
            output.SetTextureDisplay(display)
            service._analysis_check_fatal(controller)
            output.Display()
            service._analysis_check_fatal(controller)
            overlay = output.GetDebugOverlayTexID()
            service._analysis_check_fatal(controller)
            if not service._valid_resource_id(overlay) or overlay == texture.resourceId:
                raise RuntimeError("No debug texture was generated")
            save = rd.TextureSave()
            save.resourceId = overlay
            save.destType = rd.FileType.PNG
            save.alpha = rd.AlphaMapping.Preserve
            save.mip = save.slice.sliceIndex = 0
            status = controller.SaveTexture(save, path)
            service._analysis_check_fatal(controller)
            if status.code != rd.ResultCode.Succeeded:
                raise RuntimeError(status.Message())
        except _ReplayFatalError:
            # A lost device owns its outstanding outputs until controller teardown.
            output = None
            raise
        finally:
            service._replay_dirty = True
            if output is not None:
                service._analysis_check_fatal(controller)
                output.Shutdown()
        service._analysis_check_fatal(controller)
        with open(path, "rb") as stream:
            if stream.read(24) != b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + struct.pack(">II", width, height):
                raise RuntimeError("Overlay PNG dimensions do not match the selected attachment")
            stream.seek(-8, os.SEEK_END)
            if stream.read() != b"IEND\xaeB`\x82":
                raise RuntimeError("Incomplete PNG")
        os.rename(path, final)
    return final


def _overlays(service, controller, params, data, modes):
    from .analysis import _ReplayFatalError
    from .base import ReplayFatalBridgeError
    target, sub = data["target"], data["subresource"]
    texture = service._usage_resource(controller, target["rid"], True)
    supported = (target["kind"] == "color" and texture.dimension == 2 and texture.arraysize == 1
                 and texture.msSamp == 1 and texture.depth == 1 and not any(sub.values()))
    data["overlays"] = []
    for mode in modes:
        result = dict(mode=mode, target=target["rid"], subresource=sub, width=target["width"],
                      height=target["height"], status="failed")
        data["overlays"].append(result)
        if not supported:
            result.update(status="unsupported", reason="unsupported_subresource")
        elif mode in ("depth", "stencil") and mode not in _aspects(data["targets"]):
            result.update(status="unsupported", reason="no_" + mode + "_attachment")
        else:
            try:
                path = _save_overlay(service, controller, params["eid"], mode, texture, params["overlay_dir"])
                result.update(status="ok", path=path)
                continue
            except (_ReplayFatalError, ReplayFatalBridgeError):
                raise
            except Exception as exc:
                service._analysis_check_fatal(controller)
                result.update(reason=str(exc))
        code = result["reason"] if result["status"] == "unsupported" else "overlay_failed"
        data["errors"].append(dict(scope="overlay", mode=mode, code=code, reason=result["reason"]))


class DrawDiagnosticsMixin:
    def diagnose_draw(self, params):
        import renderdoc as rd
        from .analysis import _integer, _valid_resource
        try:
            if set(params) - _PARAMS:
                raise ValueError("Unexpected diagnose_draw parameters")
            eid = _integer(params, "eid", minimum=1)
            end = _integer(params, "observation_event_id", eid, minimum=eid)
            for k in ("color_slot", "mip", "slice_index", "sample"):
                if k in params:
                    _integer(params, k, maximum=7 if k == "color_slot" else 0xffffffff)
            points = params.get("points", [])
            modes = params.get("overlays", [])
            if not isinstance(modes, list) or not all(isinstance(m, str) and m in _MODES for m in modes):
                raise ValueError("Unsupported overlay modes")
            modes = list(dict.fromkeys(modes))
            if len(modes) > 2:
                raise ValueError("At most two distinct overlays")
            if modes and (not os.path.isabs(params.get("overlay_dir", "")) or os.listdir(params["overlay_dir"])):
                raise ValueError("A fresh overlay directory is required")
            self._query_cast(params)
        except (ValueError, TypeError, OSError) as exc:
            return self._analysis_envelope(code="invalid_params", message=str(exc))

        def collect(controller):
            index = self._get_action_index()
            if end not in index["valid_eids"]:
                raise ValueError("observation_event_id does not exist")
            action = index["by_eid"].get(eid)
            data = dict(event_id=eid, observation_event_id=end, errors=[], missing=[], complete=False,
                        action=self._analysis_action(action) if action else {"eid": eid, "flags": "API event"})
            if action is None or not action.flags & rd.ActionFlags.Drawcall:
                data.update(status="unsupported_action", suggestion="list_draws")
                data["missing"].append(dict(scope="draw", code="unsupported_action"))
                return data
            self._set_frame_event(controller, eid, force=True)
            self._analysis_check_fatal(controller)
            pipe = controller.GetPipelineState()
            if not _valid_resource(pipe.GetShader(rd.ShaderStage.Vertex)):
                data.update(status="unsupported_pipeline")
                data["missing"].append(dict(scope="draw", code="no_vertex_shader"))
                return data
            data["state"] = _state(controller, action, data["missing"])
            self._analysis_check_fatal(controller)
            data["targets"] = _targets(self, controller, pipe, data["missing"])
            if any(m["scope"] == "targets" for m in data["missing"]):
                data.update(status="unknown_view")
                return data
            chosen = _select(data["targets"], params)
            if not chosen:
                data.update(status="needs_target")
                data["missing"].append(dict(scope="target", code="needs_target"))
                return data
            target, sub = chosen
            if sub["mip"] != target["first_mip"]:
                shift = sub["mip"] - target["first_mip"]
                target = dict(target, width=max(1, target["width"] >> shift), height=max(1, target["height"] >> shift))
            cast = params.get("type_cast", "Typeless")
            data.update(status="ok", target=target, subresource=sub, type_cast=cast,
                        observation_scope="same_resource_and_subresource")
            if modes:
                _overlays(self, controller, params, data, modes)
            if points:
                query = dict(eid=end, rid=target["rid"], type_cast=cast, points=points, **sub)
                # Only the read-only state inspection above can share this callback's seek.
                pixels = self._p3_pixels(controller, query, full_history=True,
                                         positioned=end == eid and not modes and not data["missing"])
                for key in ("errors", "missing"):
                    data[key].extend(pixels.get(key, []))
                if "pending_indices" in pixels:
                    data["pending_indices"] = pixels["pending_indices"]
                data.update(samples=[], fragments=[], stats=pixels["stats"])
                aspects = _aspects(data["targets"])
                for sample in pixels["samples"]:
                    point, rows = _summary(sample, eid, end, target, cast, aspects)
                    if point["status"] in ("format_conflict", "incomplete_history", "uncertain_write"):
                        data["missing"].append(dict(scope="sample", index=point["index"], code=point["status"]))
                    data["samples"].append(point)
                    data["fragments"].extend(rows)
            data["complete"] = not data["errors"] and not data["missing"] and (not points or pixels["complete"])
            return data
        return self._p3_execute(params, collect, "diagnose_draw")
