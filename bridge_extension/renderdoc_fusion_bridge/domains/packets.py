"""Packet-building services."""

import renderdoc as rd

from .result_views import binding_fields


class PacketServiceMixin:
    def _action_name(self, action):
        return action.customName or action.GetName(self.ctx.GetStructuredFile())

    @staticmethod
    def _is_marker_action(action):
        return action is not None and len(action.children) > 0

    def _compact_action_ref(self, action):
        if action is None:
            return None
        return {
            "eid": action.eventId,
            "name": self._action_name(action),
            "type": self._action_type(action),
        }

    def _find_action_path(self, actions, eid, path=None):
        path = path or []
        for action in actions:
            current = path + [action]
            if int(action.eventId) == int(eid):
                return current
            if len(action.children) > 0:
                found = self._find_action_path(action.children, eid, current)
                if found:
                    return found
        return None

    def _flatten_non_marker_actions(self, actions):
        items = []
        for action in actions:
            if self._is_marker_action(action):
                items.extend(self._flatten_non_marker_actions(action.children))
            else:
                items.append(action)
        return items

    def _pass_context_for_eid(self, eid):
        eid_int = int(eid)
        cache = self._ensure_capture_cache()
        ctx_cache = cache.setdefault("pass_context", {})
        cached = ctx_cache.get(eid_int)
        if cached is not None:
            return cached

        action_index = self._get_action_index()
        by_eid = action_index.get("by_eid") or {}
        action = by_eid.get(eid_int)
        if action is not None:
            markers = [item for item in (action_index.get("marker_path", {}).get(eid_int) or ()) if self._is_marker_action(item)]
        else:
            path = self._find_action_path(self.ctx.CurRootActions(), eid_int)
            if not path:
                return {
                    "marker_path": "",
                    "markers": [],
                    "parent_pass": None,
                    "root_pass": None,
                    "position": {
                        "index": None,
                        "count": 0,
                        "draw_dispatch_index": None,
                        "draw_dispatch_count": 0,
                    },
                    "neighbors": {"prev": None, "next": None},
                }
            markers = [item for item in path[:-1] if self._is_marker_action(item)]

        marker_items = [{"eid": item.eventId, "name": self._action_name(item)} for item in markers]
        parent_marker = markers[-1] if markers else None
        root_marker = markers[0] if markers else None

        summary_cache = cache.setdefault("marker_summary", {})
        def marker_summary(marker):
            if marker is None:
                return None
            meid = int(marker.eventId)
            item = summary_cache.get(meid)
            if item is None:
                item = self._summarize_marker(self._action_name(marker), marker.eventId, marker.children)
                summary_cache[meid] = item
            return item

        ordered_cache = cache.setdefault("marker_ordered", {})
        owner_key = int(parent_marker.eventId) if parent_marker is not None else 0
        ordered_info = ordered_cache.get(owner_key)
        if ordered_info is None:
            owner_actions = parent_marker.children if parent_marker is not None else self.ctx.CurRootActions()
            ordered = self._flatten_non_marker_actions(owner_actions)
            draw_dispatch = [item for item in ordered if self._action_type(item) in ("Draw", "Dispatch")]
            ordered_pos = {int(item.eventId): idx for idx, item in enumerate(ordered)}
            dd_pos = {int(item.eventId): idx + 1 for idx, item in enumerate(draw_dispatch)}
            ordered_info = (ordered, ordered_pos, dd_pos, len(draw_dispatch))
            ordered_cache[owner_key] = ordered_info
        ordered, ordered_pos, dd_pos, dd_count = ordered_info

        pos = ordered_pos.get(eid_int)
        index_1 = pos + 1 if pos is not None else None
        prev_item = ordered[pos - 1] if pos is not None and pos > 0 else None
        next_item = ordered[pos + 1] if pos is not None and pos + 1 < len(ordered) else None
        dd_index = dd_pos.get(eid_int)

        result = {
            "marker_path": " / ".join(item["name"] for item in marker_items if item.get("name")),
            "markers": marker_items,
            "parent_pass": marker_summary(parent_marker),
            "root_pass": marker_summary(root_marker),
            "position": {
                "index": index_1,
                "count": len(ordered),
                "draw_dispatch_index": dd_index,
                "draw_dispatch_count": dd_count,
            },
            "neighbors": {
                "prev": self._compact_action_ref(prev_item),
                "next": self._compact_action_ref(next_item),
            },
        }
        ctx_cache[eid_int] = result
        return result

    def get_frame_packet(self, params):
        if not self.ctx.IsCaptureLoaded():
            return self._no_capture()

        limit = int(params.get("limit", 20) or 20)
        pass_summary = self._filtered_frame_passes(params, limit)
        return {
            "ok": True,
            "mode": "summary",
            "data": {
                "api": str(self.ctx.APIProps().pipelineType),
                "path": self.ctx.GetCaptureFilename(),
                "passes": pass_summary["items"],
                "filters": pass_summary["filters"],
            },
            "err": None,
            "meta": {
                "cap": "active",
                "truncated": pass_summary["truncated"],
                "count": pass_summary["count"],
            },
        }

    def get_pass_packet(self, params):
        if not self.ctx.IsCaptureLoaded():
            return self._no_capture()

        marker = params.get("marker") or params.get("pass")
        eid = params.get("eid")
        limit = int(params.get("limit", 8) or 8)

        pass_entry = None
        if marker:
            summary = self.list_passes({"marker": marker, "limit": 1})
            items = summary["data"]["items"]
            if items:
                pass_entry = items[0]
        elif eid is not None:
            action = self.ctx.GetAction(int(eid))
            if action is not None:
                name = action.customName or action.GetName(self.ctx.GetStructuredFile())
                pass_entry = self._summarize_marker(name, action.eventId, action.children)

        if pass_entry is None:
            return {
                "ok": False,
                "mode": "summary",
                "data": None,
                "err": {"code": "pass_not_found", "msg": "Pass not found"},
                "meta": {"cap": "active", "truncated": False},
            }

        reps = self._collect_children(pass_entry["eid"], limit)
        pass_io = self._pass_outputs(pass_entry["eid"])
        rep_packet = None
        rep_eid = self._find_representative_eid(pass_entry["eid"])
        if rep_eid is not None:
            rep_packet_res = self.get_draw_packet({"eid": rep_eid})
            if rep_packet_res["ok"]:
                rep_packet = rep_packet_res["data"]
        return {
            "ok": True,
            "mode": "summary",
            "data": {
                "pass": pass_entry,
                "io": pass_io,
                "rep": reps,
                "rep_draw": rep_packet,
            },
            "err": None,
            "meta": {"cap": "active", "truncated": len(reps) >= limit},
        }

    def _packet_textures(self, controller, eid, collected, mode):
        io = collected["io"]
        expanded = mode == "all" or any((io.get(k) or {}).get("truncated")
                                        for k in ("in_tex_meta", "out_uav_meta"))
        pipe = controller.GetPipelineState()
        pages = {}
        for stage, shader in collected["pipe"]["sh"].items():
            if not shader or (not expanded and stage not in ("ps", "cs")):
                continue
            try:
                pages[stage] = self._texture_page(controller, pipe, eid, stage, self._stage_enum_from_name(stage))
            except Exception as exc:
                pages[stage] = {"eid": eid, "stage": stage, "textures": [],
                                "complete": False, "errors": [str(exc)]}
        return pages

    def get_draw_packet(self, params):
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
        action = self.ctx.GetAction(eid)
        if action is None:
            return {
                "ok": False,
                "mode": "summary",
                "data": None,
                "err": {"code": "bad_event", "msg": "Event not found"},
                "meta": {"cap": "active", "truncated": False},
            }

        kind = self._action_type(action)
        include_shader_code = bool(params.get("include_shader_code", True))
        mode = params.get("texture_stages")
        if mode not in (None, "auto", "all"):
            return self._analysis_envelope(code="invalid_params", message="Expected texture_stages auto or all")
        projected = bool({"fields", "view", "expected_epoch"}.intersection(params))
        if projected and int(action.eventId) != eid:
            return self._analysis_envelope(code="invalid_params", message="Expected exact action EID")
        try:
            fields = binding_fields(params)
        except ValueError as exc:
            return self._analysis_envelope(code="invalid_params", message=str(exc))
        stages = mode and "stage_textures" in fields
        packet = dict(eid=eid, name=self._action_name(action), type=kind)
        if "context" in fields:
            packet["context"] = self._pass_context_for_eid(eid)
        if "counts" in fields:
            packet["counts"] = dict(idx=int(getattr(action, "numIndices", 0) or 0),
                                    inst=int(getattr(action, "numInstances", 0) or 0))

        def collect(controller):
            if fields.intersection(("pipe", "shader", "io", "state")) or stages:
                self._set_frame_event(controller, eid, force=projected)
            if "pipe" in fields or stages:
                packet["pipe"] = self._collect_pipeline_state(controller, eid, kind)
            if "shader" in fields:
                shader = "cs" if kind == "Dispatch" else "ps"
                packet["shader"] = self._collect_shader_inspect(controller, eid, shader,
                    self._stage_enum_from_name(shader), include_code=include_shader_code)
            if "io" in fields or stages:
                packet["io"] = self._collect_event_io_packet(controller, action, kind)
            if "state" in fields:
                packet["state"] = self._collect_fixed_function_state(controller, eid)
            if stages:
                packet["stage_textures"] = self._packet_textures(controller, eid, packet, mode)
            if projected:
                missing = [dict(scope="state", code=k) for k in packet.get("state", {}).get("unsupported", {})]
                missing.extend(dict(scope="io", code=k) for k, v in packet.get("io", {}).items()
                               if isinstance(v, dict) and (v.get("truncated") or v.get("errors")))
                missing.extend(dict(scope="stage", code=k) for k, v in packet.get("stage_textures", {}).items()
                               if not v.get("complete") or v.get("errors"))
                packet["missing"] = missing
            return packet

        if projected:
            return self._p3_execute(params, collect, "get_bindings")
        self._ensure_capture_cache()
        before = self._replay_seeks
        self._replay_invoke(collect)
        result = self._analysis_envelope(packet)
        if mode:
            result["meta"]["replay_seeks"] = self._replay_seeks - before
        return result

    def _collect_children(self, eid, limit):
        action = self.ctx.GetAction(eid)
        if action is None:
            return []
        items = []
        for child in action.children:
            if len(items) >= limit:
                break
            name = child.customName or child.GetName(self.ctx.GetStructuredFile())
            items.append(
                {
                    "eid": child.eventId,
                    "name": name,
                    "type": self._action_type(child),
                }
            )
        return items

    def _filtered_frame_passes(self, params, limit):
        filters = {
            "pass_contains": (
                params.get("pass_name_contains")
                or params.get("pass_contains")
                or params.get("marker")
                or params.get("pass")
                or ""
            ),
            "draw_contains": params.get("draw_name_contains") or params.get("draw_contains") or "",
            "only_writes_to_resource": params.get("only_writes_to_resource"),
            "only_reads_resource": params.get("only_reads_resource"),
            "exclude_editor_only": bool(params.get("exclude_editor_only")),
        }
        pass_filter = str(filters["pass_contains"] or "").lower()
        draw_filter = str(filters["draw_contains"] or "").lower()
        write_events = self._usage_events_for_resource(filters["only_writes_to_resource"], "write")
        read_events = self._usage_events_for_resource(filters["only_reads_resource"], "read")

        matched = []

        def visit(actions, marker_stack):
            for action in actions:
                if len(action.children) > 0:
                    name = self._action_name(action)
                    marker_path = marker_stack + ([name] if name else [])
                    marker_text = " / ".join([item for item in marker_path if item])
                    marker_l = marker_text.lower()
                    if self._frame_pass_matches(
                        action,
                        marker_l,
                        pass_filter,
                        draw_filter,
                        write_events,
                        read_events,
                        filters["exclude_editor_only"],
                    ):
                        item = self._summarize_marker(name, action.eventId, action.children)
                        if marker_text and marker_text != name:
                            item["marker_path"] = marker_text
                        matched.append(item)

                    if visit(action.children, marker_path):
                        return True
            return False

        visit(self.ctx.CurRootActions(), [])
        return {
            "items": matched[:limit],
            "count": len(matched),
            "truncated": len(matched) > limit,
            "filters": {key: value for key, value in filters.items() if value},
        }

    def _frame_pass_matches(
        self,
        action,
        marker_l,
        pass_filter,
        draw_filter,
        write_events,
        read_events,
        exclude_editor_only,
    ):
        if pass_filter and pass_filter not in marker_l:
            return False
        if exclude_editor_only and self._is_editor_only_pass(marker_l):
            return False
        if draw_filter and not self._pass_has_draw_name(action, draw_filter):
            return False
        start, end = self._event_range(action)
        if write_events is not None and not any(start <= eid <= end for eid in write_events):
            return False
        if read_events is not None and not any(start <= eid <= end for eid in read_events):
            return False
        return True

    def _pass_has_draw_name(self, action, draw_filter):
        for child in self._flatten_non_marker_actions(action.children):
            try:
                name = self._action_name(child).lower()
            except Exception:
                name = ""
            if draw_filter in name:
                return True
        return False

    def _usage_events_for_resource(self, rid, kind):
        if not rid:
            return None
        rid_str = str(rid)
        events = []

        def collect(controller):
            target = None
            for tex in controller.GetTextures():
                if str(tex.resourceId) == rid_str:
                    target = tex.resourceId
                    break
            if target is None:
                try:
                    buffers = controller.GetBuffers()
                except Exception as exc:
                    self._warn_swallow("packets.frame_filters.get_buffers", exc)
                    buffers = []
                for buf in buffers:
                    if str(buf.resourceId) == rid_str:
                        target = buf.resourceId
                        break
            if target is None:
                return
            for use in controller.GetUsage(target):
                if self._usage_kind(str(use.usage)) == kind:
                    events.append(int(use.eventId))

        self.ctx.Replay().BlockInvoke(collect)
        return set(events)

    @staticmethod
    def _is_editor_only_pass(marker_l):
        editor_tokens = [
            "editorselectionoutlines",
            "compositeeditorprimitives",
            "gizmomaterial",
            "selectionoutline",
            "editor primitive",
            "editorprimitive",
        ]
        return any(token in marker_l for token in editor_tokens)

    def _pass_outputs(self, eid):
        action = self.ctx.GetAction(eid)
        packet = {
            "out_rt": [],
            "out_ds": None,
        }
        if action is None:
            return packet
        terminal_eid = self._max_descendant_eid(action)

        for idx, rid in enumerate(action.outputs):
            rid_str = str(rid)
            if not rid_str or "Null" in rid_str or rid_str == "ResourceId::0":
                continue
            packet["out_rt"].append(
                {
                    "rid": rid_str,
                    "name": self.ctx.GetResourceName(rid),
                    "slot": idx,
                    "meta": self._resource_meta(rid),
                    "producer": self._producer_info(rid, terminal_eid),
                    "last_write": self._last_write_info(rid),
                    "first_read": self._first_read_info(rid, terminal_eid),
                    "first_ps_read": self._first_stage_read_info(rid, terminal_eid, "PS_"),
                    "next": self._first_consumers(rid, terminal_eid, 3),
                }
            )

        rid = action.depthOut
        rid_str = str(rid)
        if rid_str and "Null" not in rid_str and rid_str != "ResourceId::0":
            packet["out_ds"] = {
                "rid": rid_str,
                "name": self.ctx.GetResourceName(rid),
                "meta": self._resource_meta(rid),
                "producer": self._producer_info(rid, terminal_eid),
                "last_write": self._last_write_info(rid),
                "first_read": self._first_read_info(rid, terminal_eid),
                "first_ps_read": self._first_stage_read_info(rid, terminal_eid, "PS_"),
                "next": self._first_consumers(rid, terminal_eid, 3),
            }

        return packet

    def _find_representative_eid(self, eid):
        action = self.ctx.GetAction(eid)
        if action is None:
            return None

        def visit(node):
            for child in node.children:
                kind = self._action_type(child)
                if kind in ("Draw", "Dispatch"):
                    return child.eventId
                if len(child.children) > 0:
                    found = visit(child)
                    if found is not None:
                        return found
            return None

        return visit(action)

    def _event_io_packet(self, action, kind):
        packet = self._collect_event_io_packet_wrapper(action, kind)
        return packet

    def _collect_event_io_packet_wrapper(self, action, kind, controller=None):
        packet = {
            "in_tex": [],
            "in_tex_meta": {
                "total_bindings": 0,
                "unique_resources": 0,
                "reported_resources": 0,
                "truncated": False,
                "cap": 8,
                "stage_bindings": {},
            },
            "out_rt": [],
            "out_rt_meta": {
                "total_resources": 0,
                "reported_resources": 0,
                "truncated": False,
                "cap": 8,
            },
            "out_uav": [],
            "out_uav_meta": {
                "total_bindings": 0,
                "unique_resources": 0,
                "reported_resources": 0,
                "truncated": False,
                "cap": 8,
                "stage_bindings": {},
            },
            "out_ds": None,
            "out_next": [],
            "out_next_meta": {
                "source_resources_considered": 0,
                "reported_uses": 0,
                "truncated": False,
                "resource_cap": 4,
                "use_cap": 8,
            },
        }
        eid = action.eventId

        def collect(controller):
            self._set_frame_event(controller, eid, force=False)
            pipe = controller.GetPipelineState()

            if kind == "Dispatch":
                stages = [("CS", rd.ShaderStage.Compute)]
            else:
                stages = [
                    ("VS", rd.ShaderStage.Vertex),
                    ("HS", rd.ShaderStage.Hull),
                    ("DS", rd.ShaderStage.Domain),
                    ("GS", rd.ShaderStage.Geometry),
                    ("PS", rd.ShaderStage.Pixel),
                ]

            input_map = {}
            out_rt_map = {}
            out_uav_map = {}
            out_rids = []

            for stage_name, stage in stages:
                stage_binding_count = 0
                try:
                    for srv in pipe.GetReadOnlyResources(stage, False):
                        stage_binding_count += 1
                        rid = srv.descriptor.resource
                        rid_str = str(rid)
                        if not rid_str or "Null" in rid_str or rid_str == "ResourceId::0":
                            continue
                        slot = int(getattr(srv.access, "index", -1))
                        entry = input_map.get(rid_str)
                        if entry is None:
                            entry = {
                                "rid": rid_str,
                                "name": self.ctx.GetResourceName(rid),
                                "meta": self._resource_meta(rid),
                                "stages": [],
                                "slots": [],
                            }
                            input_map[rid_str] = entry
                        if stage_name not in entry["stages"]:
                            entry["stages"].append(stage_name)
                        slot_ref = {"stage": stage_name, "slot": slot}
                        if slot_ref not in entry["slots"]:
                            entry["slots"].append(slot_ref)
                except Exception as exc:
                    self._warn_swallow("packets.event_io.read_only_resources", exc)
                packet["in_tex_meta"]["stage_bindings"][stage_name] = stage_binding_count
                packet["in_tex_meta"]["total_bindings"] += stage_binding_count

            try:
                if kind != "Dispatch":
                    for idx, rid in enumerate(action.outputs):
                        rid_str = str(rid)
                        if not rid_str or "Null" in rid_str or rid_str == "ResourceId::0":
                            continue
                        out_rids.append((rid, rid_str))
                        out_rt_map[rid_str] = {
                            "rid": rid_str,
                            "name": self.ctx.GetResourceName(rid),
                            "slot": idx,
                            "meta": self._resource_meta(rid),
                        }

                    rid = action.depthOut
                    rid_str = str(rid)
                    if rid_str and "Null" not in rid_str and rid_str != "ResourceId::0":
                        packet["out_ds"] = {
                            "rid": rid_str,
                            "name": self.ctx.GetResourceName(rid),
                            "meta": self._resource_meta(rid),
                        }

                    if not out_rt_map and packet["out_ds"] is None:
                        try:
                            outs = pipe.GetOutputTargets()
                            for idx, rt in enumerate(outs):
                                rid = getattr(rt, "resource", None)
                                rid_str = str(rid)
                                if not rid_str or "Null" in rid_str or rid_str == "ResourceId::0":
                                    continue
                                out_rt_map[rid_str] = {
                                    "rid": rid_str,
                                    "name": self.ctx.GetResourceName(rid),
                                    "slot": idx,
                                    "meta": self._resource_meta(rid),
                                }
                                out_rids.append((rid, rid_str))
                        except Exception as exc:
                            self._warn_swallow("packets.event_io.output_targets", exc)
            except Exception as exc:
                self._warn_swallow("packets.event_io.outputs", exc)

            uav_stages = [("CS", rd.ShaderStage.Compute)] if kind == "Dispatch" else [("PS", rd.ShaderStage.Pixel)]
            for stage_name, stage in uav_stages:
                stage_binding_count = 0
                try:
                    for uav in pipe.GetReadWriteResources(stage, False):
                        stage_binding_count += 1
                        rid = uav.descriptor.resource
                        rid_str = str(rid)
                        if not rid_str or "Null" in rid_str or rid_str == "ResourceId::0":
                            continue
                        slot = int(getattr(uav.access, "index", -1))
                        entry = out_uav_map.get(rid_str)
                        if entry is None:
                            entry = {
                                "rid": rid_str,
                                "name": self.ctx.GetResourceName(rid),
                                "meta": self._resource_meta(rid),
                                "stages": [],
                                "slots": [],
                            }
                            out_uav_map[rid_str] = entry
                            out_rids.append((rid, rid_str))
                        if stage_name not in entry["stages"]:
                            entry["stages"].append(stage_name)
                        slot_ref = {"stage": stage_name, "slot": slot}
                        if slot_ref not in entry["slots"]:
                            entry["slots"].append(slot_ref)
                except Exception as exc:
                    self._warn_swallow("packets.event_io.read_write_resources", exc)
                packet["out_uav_meta"]["stage_bindings"][stage_name] = stage_binding_count
                packet["out_uav_meta"]["total_bindings"] += stage_binding_count

            in_items = list(input_map.values())
            out_rt_items = list(out_rt_map.values())
            out_uav_items = list(out_uav_map.values())

            packet["in_tex_meta"]["unique_resources"] = len(in_items)
            packet["in_tex_meta"]["reported_resources"] = min(len(in_items), packet["in_tex_meta"]["cap"])
            packet["in_tex_meta"]["truncated"] = len(in_items) > packet["in_tex_meta"]["cap"]
            packet["out_rt_meta"]["total_resources"] = len(out_rt_items)
            packet["out_rt_meta"]["reported_resources"] = min(len(out_rt_items), packet["out_rt_meta"]["cap"])
            packet["out_rt_meta"]["truncated"] = len(out_rt_items) > packet["out_rt_meta"]["cap"]
            packet["out_uav_meta"]["unique_resources"] = len(out_uav_items)
            packet["out_uav_meta"]["reported_resources"] = min(len(out_uav_items), packet["out_uav_meta"]["cap"])
            packet["out_uav_meta"]["truncated"] = len(out_uav_items) > packet["out_uav_meta"]["cap"]

            packet["in_tex"] = in_items[: packet["in_tex_meta"]["cap"]]
            packet["out_rt"] = out_rt_items[: packet["out_rt_meta"]["cap"]]
            packet["out_uav"] = out_uav_items[: packet["out_uav_meta"]["cap"]]

            downstream = []
            unique_out_rids = []
            seen_out_rids = set()
            for rid, rid_str in out_rids:
                if rid_str in seen_out_rids:
                    continue
                seen_out_rids.add(rid_str)
                unique_out_rids.append((rid, rid_str))
            packet["out_next_meta"]["source_resources_considered"] = min(
                len(unique_out_rids), packet["out_next_meta"]["resource_cap"]
            )
            packet["out_next_meta"]["truncated"] = len(unique_out_rids) > packet["out_next_meta"]["resource_cap"]
            for rid, rid_str in unique_out_rids[: packet["out_next_meta"]["resource_cap"]]:
                try:
                    history, _ = self._usage_history(controller, rid)
                except Exception as exc:
                    packet["out_next_meta"]["truncated"] = True
                    packet["out_next_meta"].setdefault("errors", []).append({"rid": rid_str, "error": str(exc)})
                    continue
                start, _ = history.bounds(eid + 1, 0xffffffff)
                for use in history.items[start:start + packet["out_next_meta"]["use_cap"]]:
                    downstream.append(
                        {
                            "src": rid_str,
                            "eid": use.eid,
                            "usage": use.usage.split(".")[-1],
                        }
                    )
                    if len(downstream) >= packet["out_next_meta"]["use_cap"]:
                        break
                if len(downstream) >= packet["out_next_meta"]["use_cap"]:
                    break

            packet["out_next"] = downstream
            packet["out_next_meta"]["reported_uses"] = len(downstream)
            if len(downstream) >= packet["out_next_meta"]["use_cap"]:
                packet["out_next_meta"]["truncated"] = True

        if controller is None:
            self._replay_invoke(collect)
        else:
            collect(controller)
        for item in packet["out_next"]:
            use_action = self.ctx.GetAction(int(item.get("eid", 0) or 0))
            if use_action is None:
                continue
            item["name"] = self._action_name(use_action)
            item["type"] = self._action_type(use_action)
            ctx = self._pass_context_for_eid(use_action.eventId)
            root_pass = ctx.get("root_pass") or {}
            parent_pass = ctx.get("parent_pass") or {}
            item["pass"] = root_pass.get("pass") or parent_pass.get("pass") or ctx.get("marker_path") or None
        return packet

    def _collect_event_io_packet(self, controller, action, kind):
        """Collect event IO using the caller's already-open replay invocation."""
        # Reuse the established collector while avoiding a second BlockInvoke.
        packet = self._collect_event_io_packet_wrapper(action, kind, controller)
        return packet

    def _fixed_function_state(self, eid, controller=None):
        state = {
            "api": str(self.ctx.APIProps().pipelineType),
            "source_api": None,
            "limited_to_source_api": False,
            "blend": None,
            "depth": None,
            "rast": None,
            "unsupported": {},
        }

        def collect(controller):
            self._set_frame_event(controller, eid, force=False)
            if "D3D12" in state["api"]:
                state["source_api"] = "D3D12"
                getter_name = "GetD3D12PipelineState"
            elif "D3D11" in state["api"]:
                state["source_api"] = "D3D11"
                getter_name = "GetD3D11PipelineState"
            else:
                state["limited_to_source_api"] = True
                state["unsupported"]["fixed_function"] = "API is not supported: " + state["api"]
                return
            try:
                d3d11 = getattr(controller, getter_name)()
            except Exception as exc:
                state["limited_to_source_api"] = True
                state["unsupported"]["fixed_function"] = str(exc)
                self._warn_swallow("packets.fixed_function_state.get_d3d11_pipeline_state", exc)
                return
            if d3d11 is None:
                state["limited_to_source_api"] = True
                state["unsupported"]["fixed_function"] = "Native pipeline state is unavailable"
                return

            try:
                om = d3d11.outputMerger
                bs = om.blendState
                targets = []
                try:
                    for idx, blend in enumerate(bs.blends):
                        targets.append(
                            {
                                "slot": idx,
                                "enabled": bool(blend.enabled),
                                "logic_enabled": bool(blend.logicOperationEnabled),
                                "logic_op": str(blend.logicOperation).split(".")[-1],
                                "color": {
                                    "src": str(blend.colorBlend.source).split(".")[-1],
                                    "dst": str(blend.colorBlend.destination).split(".")[-1],
                                    "op": str(blend.colorBlend.operation).split(".")[-1],
                                },
                                "alpha": {
                                    "src": str(blend.alphaBlend.source).split(".")[-1],
                                    "dst": str(blend.alphaBlend.destination).split(".")[-1],
                                    "op": str(blend.alphaBlend.operation).split(".")[-1],
                                },
                                "write_mask": int(getattr(blend, "writeMask", 0) or 0),
                            }
                        )
                except Exception as exc:
                    self._warn_swallow("packets.fixed_function_state.blend_targets", exc)
                    raise
                state["blend"] = {
                    "alpha_to_coverage": bool(bs.alphaToCoverage),
                    "independent_blend": bool(bs.independentBlend),
                    "targets": targets,
                }
            except Exception as exc:
                state["unsupported"]["blend"] = str(exc)
                self._warn_swallow("packets.fixed_function_state.blend_state", exc)

            try:
                om = d3d11.outputMerger
                ds = om.depthStencilState
                state["depth"] = {
                    "enabled": bool(ds.depthEnable),
                    "func": str(ds.depthFunction).split(".")[-1],
                    "write": bool(ds.depthWrites),
                }
            except Exception as exc:
                state["unsupported"]["depth"] = str(exc)
                self._warn_swallow("packets.fixed_function_state.depth_state", exc)

            try:
                rast = d3d11.rasterizer.state
                state["rast"] = {
                    "fill": str(rast.fillMode).split(".")[-1],
                    "cull": str(rast.cullMode).split(".")[-1],
                    "front_ccw": bool(rast.frontCCW),
                }
            except Exception as exc:
                state["unsupported"]["rast"] = str(exc)
                self._warn_swallow("packets.fixed_function_state.rasterizer_state", exc)

        if controller is None:
            self._replay_invoke(collect)
        else:
            collect(controller)
        return state

    def _collect_fixed_function_state(self, controller, eid):
        return self._fixed_function_state(eid, controller)
