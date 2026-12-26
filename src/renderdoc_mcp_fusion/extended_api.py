"""Explicit, capture-bound analysis catalog shared by both gateway layers."""
from copy import deepcopy


def field(kind, **options):
    return {"type": kind, **options}


def schema(properties=None, required=()):
    return {"type": "object", "properties": properties or {},
            "required": list(required), "additionalProperties": False}


UINT = field("integer", minimum=0, maximum=0xffffffff)
EID = field("integer", minimum=1, maximum=0xffffffff)
RID = field("string", pattern=r"^(ResourceId::)?[0-9]+$")
STAGE = field("string", enum=["vs", "hs", "ds", "gs", "ps", "cs"])
PAGE = {"offset": UINT, "limit": field("integer", minimum=1, maximum=1000, default=100)}
SUBRESOURCE = {"mip": UINT, "slice_index": UINT, "sample": UINT}
CAST = {"type_cast": field("string", enum=["Typeless", "Float", "UNorm", "SNorm", "UInt", "SInt", "Depth", "UNormSRGB"], default="Typeless")}
RESOURCE_EVENT = {"eid": EID, "rid": RID}
P3_FEATURES = {"diagnose_draw": "draw_diagnostics_v1", "probe_pixels": "probe_pixels_v1",
               "get_descriptor_access": "descriptor_access_v1"}
VIEW = {"view": field("string", enum=["brief", "standard", "full"]),
        "fields": field("array", items=field("string"), minItems=1, uniqueItems=True),
        "expected_epoch": field("string", minLength=1)}
RETAIN = field("boolean", description="Keep this page for read_result on this handle. Not available inside batch_query.")
OVERLAYS = ["drawcall", "wireframe", "depth", "stencil", "backface_cull", "viewport_scissor"]
COMPUTE_HASH = field("boolean", default=False, description=(
    "Compute SHA-256 for each exported file. By default sha256 is null."))
XY = {"x": UINT, "y": UINT}
RANGE = {"eid_min": EID, "eid_max": EID}
SEARCH = {**RANGE, "after_eid": UINT, "limit": field("integer", minimum=1, maximum=256, default=64)}
CODE = {"eid": EID, "stage": STAGE, "offset": UINT,
        "max_lines": field("integer", minimum=1, maximum=10000, default=400)}

# Each definition names an implemented bridge method. Lifecycle and editor
# mutations are deliberately excluded from this capture analysis catalog.
DEFINITIONS = [
    ("probe_pixels", "probe_pixels", "Read up to 8 top-left pixels at one event. Full view returns raw per-point history pages. Continue unfinished points with offset and expected_epoch.",
     schema({**RESOURCE_EVENT, **SUBRESOURCE, **CAST, **VIEW,
             "points": field("array", minItems=1, maxItems=8, items=schema({**XY, "offset": UINT}, ["x", "y"])),
             "include": field("array", minItems=1, uniqueItems=True, items=field("string", enum=["pick", "history"])),
             "budget_ms": field("integer", minimum=1, maximum=60000), "limit": PAGE["limit"]},
            ["eid", "rid", "points"])),
    ("diagnose_draw", "diagnose_draw", "Check one draw's targets, tests and optional points through observation_event_id. Overlays are opt-in. Later changes do not prove full occlusion.",
     schema({**RESOURCE_EVENT, **SUBRESOURCE, **CAST, **VIEW,
             "color_slot": field("integer", minimum=0, maximum=7), "observation_event_id": EID,
             "points": field("array", minItems=1, maxItems=8, items=schema(XY, ["x", "y"])),
             "overlays": field("array", maxItems=2, items=field("string", enum=OVERLAYS))},
            ["eid"])),
    ("get_descriptor_access", "get_descriptor_access", "List descriptor evidence at a Draw or Dispatch. Static bindings do not establish dynamic or per-pixel access. Page within each scan window.",
     schema({**RESOURCE_EVENT, **VIEW, "stage": STAGE, "category": field("string", enum=["srv","uav","cbv","sampler"]),
             "set_or_space": UINT, "binding": UINT, "array_element": UINT,
             "evidence": field("string", enum=["all", "observed"]), "offset": UINT, "scan_offset": UINT,
             "limit": field("integer", minimum=1, maximum=256, default=64)}, ["eid"])),
    ("get_frame_summary", "get_frame_packet", "Summarize frame passes.", schema({"limit": field("integer", minimum=1, maximum=1000, default=100)})),
    ("get_draw_call_details", "get_draw_packet", "Inspect an explicit draw and its bindings.", schema({"eid": EID}, ["eid"])),
    ("get_textures", "get_textures", "List texture metadata with pagination.", schema(PAGE)),
    ("get_buffers", "get_buffers", "List buffer metadata with pagination.", schema(PAGE)),
    ("get_resources", "get_resources", "List resource metadata with pagination.", schema(PAGE)),
    ("get_texture_info", "get_texture_info", "Read exact texture metadata.", schema({"rid": RID}, ["rid"])),
    ("get_texture_data", "get_texture_data", "Read bounded base64 texture bytes. Native replay reads the selected subresource before the response is capped.", schema({**RESOURCE_EVENT, **SUBRESOURCE, "max_bytes": field("integer", minimum=1, maximum=1048576, default=4096)}, ["eid", "rid"])),
    ("get_buffer_contents", "get_buffer_contents", "Read bounded raw buffer bytes.", schema({**RESOURCE_EVENT, "offset": UINT, "length": field("integer", minimum=1, maximum=1048576, default=4096)}, ["eid", "rid"])),
    ("pick_pixel", "pick_pixel", "Read a pixel from an explicit texture and event.", schema({**RESOURCE_EVENT, **XY, **SUBRESOURCE}, ["eid", "rid", "x", "y"])),
    ("get_texture_minmax", "get_texture_minmax", "Read typed minimum and maximum texture values.", schema({**RESOURCE_EVENT, **SUBRESOURCE}, ["eid", "rid"])),
    ("pixel_history", "pixel_history", "Read pixel modifications up to an explicit event.", schema({**RESOURCE_EVENT, **XY, **SUBRESOURCE, **PAGE}, ["eid", "rid", "x", "y"])),
    ("debug_pixel", "debug_pixel", "Debug a pixel shader with a bounded trace; free replay debug resources after the query.", schema({"eid": EID, **XY, "sample": UINT, "primitive": UINT, "max_steps": field("integer", minimum=1, maximum=1000, default=50)}, ["eid", "x", "y"])),
    ("debug_vertex", "debug_vertex", "Debug a vertex shader with a bounded trace.", schema({"eid": EID, "vertex_id": UINT, "instance_id": UINT, "index": UINT, "view": UINT, "max_steps": field("integer", minimum=1, maximum=1000, default=50)}, ["eid", "vertex_id"])),
    ("get_post_vs_data", "get_post_vs_data", "Inspect post-transform mesh metadata. Use export_mesh to save GPU mesh data.", schema({"eid": EID, "instance_id": UINT, "view": UINT, "stage": field("string", enum=["VSOut", "GSOut"], default="VSOut")}, ["eid"])),
    ("get_debug_messages", "get_debug_messages", "List capture validation messages with pagination.", schema(PAGE)),
    ("get_bound_textures", "get_bound_textures", "Inspect actual texture bindings for a shader stage.", schema({"eid": EID, "stage": STAGE}, ["eid"])),
    ("analyze_lighting", "analyze_lighting", "Inspect shader and constant-buffer evidence for lighting. Model and role labels are heuristics.", schema({"eid": EID, "stage": STAGE, "limit": field("integer", minimum=1, maximum=256, default=64)}, ["eid"])),
    ("identify_drawcalls", "identify_drawcalls", "Inspect bounded draws and optional render-target changes. Content labels are heuristics.", schema({**RANGE, "after_eid": UINT, "limit": field("integer", minimum=1, maximum=128, default=16), "include_diff": field("boolean", default=True), "max_pixels": field("integer", minimum=1, maximum=4194304, default=1048576), "dest": field("string")})),
    ("enumerate_counters", "enumerate_counters", "List GPU counters supported by this replay device.", schema()),
    ("fetch_counters", "fetch_counters", "Fetch real GPU counter values and units.", schema({**RANGE, "counter_ids": field("array", items=UINT, minItems=1, maxItems=64, uniqueItems=True), "limit": field("integer", minimum=1, maximum=4096, default=256)}, ["counter_ids"])),
    ("get_action_timings", "get_action_timings", "Fetch the GPU duration counter. Unsupported hardware returns an explicit error.", schema({**RANGE, "limit": field("integer", minimum=1, maximum=4096, default=256)})),
    ("find_draws_by_shader", "find_draws_by_shader", "Find actual draws using a shader. Bounded scans return a continuation event.", schema({**SEARCH, "sid": RID, "stage": STAGE, "scan_limit": field("integer", minimum=1, maximum=4096, default=512)}, ["sid"])),
    ("search_shaders", "search_shaders",
     "Search disassembly for a case-insensitive literal in one stage (CS: dispatches). "
     "Returns first matching line per variant per page. Follow next_after_eid even on empty pages; inspect errors.",
     schema({**RANGE, "after_eid": UINT, "stage": STAGE,
             "pattern": field("string", minLength=1, maxLength=128, pattern=r"\S"),
             "limit": field("integer", minimum=1, maximum=32, default=8),
             "scan_limit": field("integer", minimum=1, maximum=512, default=128),
             "context_lines": field("integer", minimum=0, maximum=2, default=1)}, ["stage", "pattern"])),
    ("find_draws_by_resource", "find_draws_by_resource", "Find actual draw events from resource usage.", schema({**SEARCH, "rid": RID, "usage": field("string")}, ["rid"])),
    ("find_draws_by_texture", "find_draws_by_texture", "Find actual draw events that use a texture.", schema({**SEARCH, "rid": RID, "usage": field("string")}, ["rid"])),
    ("debug_vulkan_bindings", "debug_vulkan_bindings", "Inspect Vulkan descriptor binding evidence at an explicit event.", schema({"eid": EID, "stage": STAGE, "limit": field("integer", minimum=1, maximum=256, default=64)}, ["eid"])),
    ("export_drawcall", "export_drawcall", "Export shaders, textures, pipeline and mesh to a fresh bundle. The manifest reports partial failures.", schema({"eid": EID, "dest": field("string"), "compute_hash": COMPUTE_HASH}, ["eid"])),
    ("export_to_unity", "export_to_unity", "Export a Unity import bundle with OBJ, textures and an import script. This does not recover the original material or rig.", schema({"eid": EID, "dest": field("string"), "compute_hash": COMPUTE_HASH}, ["eid"])),
]
for _public, _native, _description, _spec in DEFINITIONS:
    if _native in {"pick_pixel", "get_texture_minmax", "pixel_history"}:
        _spec["properties"].update(deepcopy(CAST))
    if _native == "get_buffer_contents":
        _spec["properties"].update(offset=field("integer", minimum=0, maximum=0xffffffffffffffff),
            max_bytes=field("integer", minimum=1, maximum=1048576))
    if _native == "identify_drawcalls":
        _spec["properties"]["render_target"] = deepcopy(RID)

GUI_EXTRA_SCHEMAS = {native: deepcopy(spec) for _, native, _, spec in DEFINITIONS if native != "diagnose_draw"}
GUI_EXTRA_SCHEMAS["inspect_texture_usage"] = schema({
    "rid": RID, **RANGE, "limit": field("integer", minimum=1, maximum=1000),
    "timeline_only": field("boolean", description="Texture or buffer usage rows without binding contexts. Follow next_offset."),
    "offset": UINT,
}, ["rid"])
for _export in ("export_drawcall", "export_to_unity"):
    GUI_EXTRA_SCHEMAS[_export]["required"].append("dest")
for _method in ("get_shader_disasm", "get_shader_source", "get_shader_code"):
    _properties = deepcopy(CODE)
    if _method != "get_shader_disasm":
        _properties.update(file=field("string"), file_index=UINT)
    GUI_EXTRA_SCHEMAS[_method] = schema(_properties, ["eid", "stage"])

PUBLIC_TO_NATIVE = {public: native for public, native, _, _ in DEFINITIONS}
PARAM_NAMES = {"eid": "event_id", "rid": "resource_id", "sid": "shader_id", "dest": "output_path"}
PUBLIC_EXTRA_SPECS = []
for _public, _native, _description, _spec in DEFINITIONS:
    _public_schema = deepcopy(_spec)
    _public_schema["properties"] = {PARAM_NAMES.get(key, key): value for key, value in _public_schema["properties"].items()}
    _public_schema["required"] = [PARAM_NAMES.get(key, key) for key in _public_schema["required"]]
    if _public in P3_FEATURES:
        _public_schema["properties"]["retain"] = RETAIN
    PUBLIC_EXTRA_SPECS.append((_public, ("GUI and headless: " if _public in {"get_frame_summary","get_textures","get_buffers","get_resources","get_texture_info","find_draws_by_resource","find_draws_by_texture","get_debug_messages","get_texture_minmax"} else "GUI: ") + _description, _public_schema))


async def dispatch_extended(router, selected, name, arguments):
    from .errors import require
    headless_names = {
        "get_frame_summary", "get_textures", "get_buffers", "get_resources",
        "get_texture_info", "find_draws_by_resource", "find_draws_by_texture",
        "get_debug_messages", "get_texture_minmax",
    }
    if router.session.backend == "headless" and name in headless_names:
        a = arguments
        if name == "get_frame_summary":
            limit = int(a.get("limit", 100))
            raw = await selected.call("list_passes", {})
            passes = raw.get("passes", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            sliced = passes[:limit]
            return {
                "passes": sliced, "count": len(sliced), "total": len(passes),
                "truncated": len(passes) > limit,
                "semantics": "headless_pass_list",
                "missing_fields": ["gui_pass_packet_io", "representative_draw"],
            }
        if name in {"get_textures", "get_buffers", "get_resources"}:
            typ = {"get_textures": "Texture", "get_buffers": "Buffer"}.get(name)
            offset = int(a.get("offset", 0))
            limit = int(a.get("limit", 100))
            raw = await selected.call("list_resources", {"type": typ} if typ else {})
            all_items = raw.get("resources", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            total = len(all_items)
            end = min(total, offset + limit)
            out = {
                "items": all_items[offset:end],
                "offset": offset, "limit": limit, "total": total,
                "next_offset": end if end < total else None,
                "semantics": "headless_resource_summary",
            }
            if name == "get_textures":
                out["missing_fields"] = ["mips", "arraysize", "ms_samples", "depth"]
            return out
        if name == "get_texture_info":
            return {
                "result": await selected.call("get_resource_info", {"resourceId": a["resource_id"]}),
                "semantics": "headless_resource_info",
            }
        if name in {"find_draws_by_resource", "find_draws_by_texture"}:
            usage_res = await selected.call("get_resource_usage", {"resourceId": a["resource_id"]})
            entries = usage_res.get("entries", []) if isinstance(usage_res, dict) else (usage_res if isinstance(usage_res, list) else [])
            lo = int(a.get("eid_min", 0) or 0)
            hi = int(a.get("eid_max", 0xffffffff) if a.get("eid_max") is not None else 0xffffffff)
            after = int(a.get("after_eid", 0) or 0)
            limit = int(a.get("limit", 64) or 64)
            usage_filter = str(a.get("usage", "")).lower()

            # Cross-filter against real draw events (cached per headless session epoch)
            cache_key = (router.session.id, router.session.epoch)
            draw_cache = getattr(router, "_headless_draw_ids_cache", None)
            if draw_cache is None or draw_cache[0] != cache_key:
                draws_raw = await selected.call("list_draws", {"limit": 10000})
                draw_list = draws_raw.get("draws", []) if isinstance(draws_raw, dict) else []
                draw_ids = {int(d.get("eventId", 0)) for d in draw_list if isinstance(d, dict)}
                router._headless_draw_ids_cache = (cache_key, draw_ids)
            else:
                draw_ids = draw_cache[1]

            non_draw_tokens = ("clear", "copy", "resolve", "barrier", "discard", "genmips", "present")
            allow_non_draws = bool(usage_filter) and any(tok in usage_filter for tok in non_draw_tokens)
            grouped = {}
            non_draw_count = 0
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                eid_val = int(entry.get("eventId", 0) or 0)
                if not (lo <= eid_val <= hi and eid_val > after):
                    continue
                usage_str = str(entry.get("usage", ""))
                if usage_filter and usage_filter not in usage_str.lower():
                    continue
                is_draw = eid_val in draw_ids
                if not is_draw:
                    non_draw_count += 1
                    if not allow_non_draws:
                        continue
                grouped.setdefault(eid_val, []).append({"usage": usage_str})
            ordered_eids = sorted(grouped)
            selected_eids = ordered_eids[:limit]
            truncated = len(ordered_eids) > limit
            items = [{"eid": e, "usage": grouped[e], "is_draw": e in draw_ids} for e in selected_eids]
            return {
                "rid": a["resource_id"],
                "source": "headless.get_resource_usage",
                "items": items,
                "count": len(items),
                "total": len(ordered_eids),
                "non_draw_usage_count": non_draw_count,
                "includes_non_draw_events": allow_non_draws,
                "next_after_eid": selected_eids[-1] if truncated else None,
                "complete": not truncated,
                "semantics": "headless_resource_usage_filtered" if allow_non_draws else "headless_draw_filtered_usage",
            }
        if name == "get_debug_messages":
            offset = int(a.get("offset", 0))
            limit = int(a.get("limit", 100))
            raw = await selected.call("get_log", {})
            msgs = raw.get("messages", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
            total = len(msgs)
            end = min(total, offset + limit)
            return {
                "items": msgs[offset:end],
                "offset": offset, "limit": limit, "total": total,
                "next_offset": end if end < total else None,
                "semantics": "headless_log",
            }
        if name == "get_texture_minmax":
            require(a.get("sample", 0) == 0 and a.get("type_cast") in (None, "Typeless"),
                    "UNSUPPORTED_OPERATION", "Headless texture minmax supports only sample 0 and typeless cast")
            return {
                "result": await selected.call("get_texture_stats", {
                    "resourceId": a["resource_id"],
                    "eventId": a["event_id"],
                    "mip": int(a.get("mip", 0)),
                    "slice": int(a.get("slice_index", 0)),
                }),
                "semantics": "headless_texture_stats",
            }
    require(router.session.backend == "gui", "UNSUPPORTED_OPERATION",
            name + " requires GUI replay; open this capture with backend='gui'. "
            "Use list_backend_tools for available headless operations.")
    reverse_names = {value: key for key, value in PARAM_NAMES.items()}
    params = {reverse_names.get(key, key): value for key, value in arguments.items()}
    if name == "diagnose_draw" and params.get("overlays"):
        directory = router.export_path("overlays", "", directory=True)
        directory.mkdir()
        params["overlay_dir"] = str(directory)
    if name == "probe_pixels":
        params["budget_ms"] = min(params.get("budget_ms", 30000), int(router.config.timeout * 900))
    if name in {"export_drawcall", "export_to_unity"}:
        params["dest"] = str(router.export_path(name, "", params.get("dest"), directory=True))
    elif params.get("dest"):
        params["dest"] = str(router.export_path(name, ".json", params["dest"]))
    return await selected.call(PUBLIC_TO_NATIVE[name], params)


def list_capture_files(directory, offset=0, limit=100):
    """List local RDC files without starting replay or choosing a capture."""
    from pathlib import Path
    from .errors import FusionError, require
    require(isinstance(directory, str) and bool(directory), "INVALID_ARGUMENT", "directory is required")
    require(type(offset) is int and offset >= 0 and type(limit) is int and 1 <= limit <= 1000,
            "INVALID_ARGUMENT", "offset must be nonnegative and limit must be 1..1000")
    path = Path(directory).expanduser().resolve()
    try:
        require(path.is_dir(), "DIRECTORY_NOT_FOUND", "Expected an existing directory")
        files = sorted((p for p in path.iterdir() if p.suffix.lower() == ".rdc" and p.is_file()), key=lambda p: (p.name.casefold(), p.name))
        items = []
        for entry in files[offset:offset + limit]:
            stat = entry.stat()
            items.append({"name": entry.name, "path": str(entry), "size": stat.st_size, "modified_ns": stat.st_mtime_ns})
    except OSError as exc:
        raise FusionError("DIRECTORY_READ_FAILED", "Cannot read capture directory", str(exc)) from exc
    next_offset = offset + len(items)
    return {"directory": str(path), "items": items, "total": len(files),
            "next_offset": next_offset if next_offset < len(files) else None,
            "recursive": False}
