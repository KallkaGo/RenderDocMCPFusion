"""Pipeline-state services and shader helpers."""

import renderdoc as rd

from .shader_index import Variant

def output_binding_summary(pipe):
    """Use RenderDoc's API-neutral descriptor accessors; unknown is never zero."""
    result = {'rt': None, 'ds': None, 'errors': {}}
    def resource(descriptor):
        return getattr(descriptor, 'resource', getattr(descriptor, 'resourceId', None))
    def valid(rid):
        text = str(rid)
        return rid is not None and text and 'Null' not in text and text != 'ResourceId::0'
    try:
        result['rt'] = sum(1 for target in pipe.GetOutputTargets() if valid(resource(target)))
    except Exception as exc:
        result['errors']['rt'] = str(exc)
    try:
        result['ds'] = int(bool(valid(resource(pipe.GetDepthTarget()))))
    except Exception as exc:
        result['errors']['ds'] = str(exc)
    return result


class ShaderSupportMixin:
    @staticmethod
    def _stage_enum_from_name(stage_name):
        stage_map = {
            "vs": rd.ShaderStage.Vertex,
            "hs": rd.ShaderStage.Hull,
            "ds": rd.ShaderStage.Domain,
            "gs": rd.ShaderStage.Geometry,
            "ps": rd.ShaderStage.Pixel,
            "cs": rd.ShaderStage.Compute,
        }
        return stage_map.get(str(stage_name).lower())

    @staticmethod
    def _binding_stages():
        return [
            ("VS", rd.ShaderStage.Vertex),
            ("HS", rd.ShaderStage.Hull),
            ("DS", rd.ShaderStage.Domain),
            ("GS", rd.ShaderStage.Geometry),
            ("PS", rd.ShaderStage.Pixel),
            ("CS", rd.ShaderStage.Compute),
        ]

    def _resource_display_name(self, rid):
        try:
            if rid is None:
                return None
            text = self.ctx.GetResourceNameUnsuffixed(rid)
            if text:
                return str(text)
        except Exception:
            pass
        try:
            if rid is None:
                return None
            text = self.ctx.GetResourceName(rid)
            if text:
                return str(text)
        except Exception:
            pass
        return None

    @staticmethod
    def _shader_source_name(reflection):
        try:
            if reflection:
                if reflection.debugInfo.entrySourceName:
                    return str(reflection.debugInfo.entrySourceName)
                if reflection.entryPoint:
                    return str(reflection.entryPoint)
        except Exception:
            pass
        return None

    def _shader_name(self, reflection, fallback, shader_id=None):
        return self._resource_display_name(shader_id) or self._shader_source_name(reflection) or fallback

    def _shader_info(self, reflection, shader_id, entry=None):
        sid = str(shader_id)
        resource_name = self._resource_display_name(shader_id)
        source_name = self._shader_source_name(reflection)

        info = {
            "sid": sid,
            "name": resource_name or source_name or sid,
        }
        if resource_name:
            info["resource_name"] = resource_name
        if source_name:
            info["source_name"] = source_name
        if entry is not None:
            info["entry"] = entry
        return info

    @staticmethod
    def _safe_len(fn):
        try:
            return len(fn())
        except Exception:
            return 0

    def _shader_snippet(self, controller, pipe, stage_enum, reflection):
        disasm = self._shader_disasm(controller, pipe, stage_enum, reflection)
        if not disasm.get("text"):
            return disasm
        lines = disasm["text"].splitlines()
        return {
            "target": disasm.get("target"),
            "text": "\n".join(lines[:24]),
            "truncated": disasm.get("line_count", len(lines)) > 24,
            "error": disasm.get("error"),
        }

    @staticmethod
    def _shader_context(controller, pipe, stage_enum):
        targets = controller.GetDisassemblyTargets(True)
        if not targets:
            raise ValueError("No disassembly targets available")
        try:
            obj = (pipe.GetComputePipelineObject() if stage_enum == rd.ShaderStage.Compute
                   else pipe.GetGraphicsPipelineObject())
        except Exception:
            obj = None
        try:
            entry = pipe.GetShaderEntryPoint(stage_enum)
            sid = pipe.GetShader(stage_enum)
        except Exception:
            # Some backends can disassemble a reflection without exposing its identity.
            return obj, targets[0], None
        variant = Variant(str(obj), str(sid), str(stage_enum), str(entry), str(targets[0]))
        return obj, targets[0], variant

    @staticmethod
    def _cacheable_variant(variant):
        return (variant is not None and variant.entry not in ("", "None")
                and all(v not in ("", "None", "0", "ResourceId::0") and "Null" not in v
                        for v in (variant.pipeline, variant.shader_id)))

    def _shader_disasm(self, controller, pipe, stage_enum, reflection, context=None):
        try:
            pipe_obj, target, variant = context or self._shader_context(controller, pipe, stage_enum)

            refl_obj = None
            try:
                refl_obj = reflection.reflection
            except Exception:
                refl_obj = reflection

            cache = None
            if self._cacheable_variant(variant):
                cache = self._ensure_capture_cache()["shader_index"]
                hit = cache.lookup(variant)
                if hit is not None:
                    return hit

            disasm = controller.DisassembleShader(pipe_obj, refl_obj, target)
            lines = [line for line in disasm.splitlines() if line.strip()]
            result = {
                "target": target,
                "text": "\n".join(lines),
                "line_count": len(lines),
                "error": None,
            }
            if cache is not None:
                cache.remember(variant, result)
            return result
        except Exception as exc:
            return {
                "target": None,
                "text": None,
                "line_count": 0,
                "error": str(exc),
            }


class PipelineStateServiceMixin(ShaderSupportMixin):
    def _collect_pipeline_state(self, controller, eid, action_type=None):
        action_type = action_type or self._action_type(self.ctx.GetAction(eid))
        result = {"eid": eid, "api": str(self.ctx.APIProps().pipelineType), "ia": {}, "sh": {},
                  "res": {"srv": 0, "uav": 0, "cbv": 0, "smp": 0, "rt": None, "ds": None}}
        self._set_frame_event(controller, eid, force=False)
        pipe = controller.GetPipelineState()
        try: result["ia"] = {"topo": str(pipe.GetPrimitiveTopology())}
        except Exception as exc: self._warn_swallow("pipeline.inspect.ia_state", exc)
        stages = [("vs", rd.ShaderStage.Vertex), ("hs", rd.ShaderStage.Hull), ("ds", rd.ShaderStage.Domain),
                  ("gs", rd.ShaderStage.Geometry), ("ps", rd.ShaderStage.Pixel), ("cs", rd.ShaderStage.Compute)]
        for short, stage in stages:
            if (short == "cs") != (action_type == "Dispatch"): continue
            try: shader = pipe.GetShader(stage); text = str(shader)
            except Exception: continue
            if not text or "Null" in text or text == "ResourceId::0": continue
            try:
                refl = pipe.GetShaderReflection(stage)
                result["sh"][short] = self._shader_info(refl, shader, pipe.GetShaderEntryPoint(stage))
                for key, getter in (("srv", pipe.GetReadOnlyResources), ("uav", pipe.GetReadWriteResources), ("cbv", pipe.GetConstantBlocks), ("smp", pipe.GetSamplers)):
                    try: result["res"][key] += len(getter(stage, False))
                    except Exception as exc: self._warn_swallow("pipeline.inspect." + key, exc)
            except Exception: continue
        outputs = output_binding_summary(pipe); result["res"].update(rt=outputs["rt"], ds=outputs["ds"])
        if outputs["errors"]: result["unsupported"] = outputs["errors"]
        return result

    def inspect_pipeline_state(self, params):
        if not self.ctx.IsCaptureLoaded():
            return self._no_capture()

        eid = params.get("eid")
        if eid is None:
            return {
                "ok": False,
                "mode": "summary",
                "data": None,
                "err": {"code": "missing_event_id", "msg": "eid is required"},
                "meta": {"cap": "active", "truncated": False},
            }

        eid = int(eid)
        result = {
            "eid": eid,
            "api": str(self.ctx.APIProps().pipelineType),
            "ia": {},
            "sh": {},
            "res": {
                "srv": 0,
                "uav": 0,
                "cbv": 0,
                "smp": 0,
                "rt": None,
                "ds": None,
            },
        }
        action = self.ctx.GetAction(eid)
        action_type = self._action_type(action) if action is not None else "Action"
        include_compute = action_type == "Dispatch"
        include_graphics = action_type != "Dispatch"

        def collect(controller):
            result.clear(); result.update(self._collect_pipeline_state(controller, eid, action_type)); return
            self._set_frame_event(controller, eid, force=False)
            pipe = controller.GetPipelineState()

            try:
                result["ia"] = {"topo": str(pipe.GetPrimitiveTopology())}
            except Exception as exc:
                self._warn_swallow("pipeline.inspect.ia_state", exc)

            stage_names = [
                ("vs", rd.ShaderStage.Vertex),
                ("hs", rd.ShaderStage.Hull),
                ("ds", rd.ShaderStage.Domain),
                ("gs", rd.ShaderStage.Geometry),
                ("ps", rd.ShaderStage.Pixel),
                ("cs", rd.ShaderStage.Compute),
            ]

            for short, stage_enum in stage_names:
                if short == "cs" and not include_compute:
                    continue
                if short != "cs" and not include_graphics:
                    continue
                try:
                    shader = pipe.GetShader(stage_enum)
                except Exception:
                    continue
                try:
                    shader_str = str(shader)
                    if shader_str and "Null" not in shader_str and shader_str != "ResourceId::0":
                        entry = pipe.GetShaderEntryPoint(stage_enum)
                        refl = pipe.GetShaderReflection(stage_enum)
                        result["sh"][short] = self._shader_info(refl, shader, entry)

                        try:
                            result["res"]["srv"] += len(pipe.GetReadOnlyResources(stage_enum, False))
                        except Exception as exc:
                            self._warn_swallow("pipeline.inspect.read_only_resources", exc)
                        try:
                            result["res"]["uav"] += len(pipe.GetReadWriteResources(stage_enum, False))
                        except Exception as exc:
                            self._warn_swallow("pipeline.inspect.read_write_resources", exc)
                        try:
                            result["res"]["cbv"] += len(pipe.GetConstantBlocks(stage_enum, False))
                        except Exception as exc:
                            self._warn_swallow("pipeline.inspect.constant_blocks", exc)
                        try:
                            result["res"]["smp"] += len(pipe.GetSamplers(stage_enum, False))
                        except Exception as exc:
                            self._warn_swallow("pipeline.inspect.samplers", exc)
                except Exception:
                    continue

            outputs = output_binding_summary(pipe)
            result["res"].update(rt=outputs['rt'], ds=outputs['ds'])
            if outputs['errors']:
                result['unsupported'] = outputs['errors']

        self._replay_invoke(collect)

        return {
            "ok": True,
            "mode": "summary",
            "data": result,
            "err": None,
            "meta": {"cap": "active", "truncated": False},
        }
