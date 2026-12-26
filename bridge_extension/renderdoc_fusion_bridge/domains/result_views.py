"""Pure projections shared by GUI single/batch calls and gateway snapshots."""
from collections import Counter
import json

MODULES = {
    "diagnose_draw": ("targets", "state", "samples", "fragments", "overlays"),
    "probe_pixels": ("picks", "changes", "failures", "fragments"),
    "get_descriptor_access": ("locations", "resources", "evidence", "declarations"),
    "get_bindings": ("context", "counts", "pipe", "shader", "io", "state", "stage_textures"),
}
DEFAULT_VIEW = {"get_bindings": "full", "diagnose_draw": "brief"}


def validate_fields(name, fields):
    if (not isinstance(fields, list) or not fields
            or any(not isinstance(f, str) or f not in MODULES[name] for f in fields)
            or len(set(fields)) != len(fields)):
        raise ValueError("Select distinct fields from " + ", ".join(MODULES[name]))


def validate_view(name, args):
    if args.get("view", "full") not in ("brief", "standard", "full"):
        raise ValueError("Expected brief, standard or full view")
    if "fields" not in args:
        return
    fields = args["fields"]
    validate_fields(name, fields)
    if name == "probe_pixels":
        include = args.get("include", ["pick", "history"])
        if not isinstance(include, list) or ("picks" in fields and "pick" not in include) or (
                set(fields) - {"picks"} and "history" not in include):
            raise ValueError("Selected fields require corresponding pick/history operations")
    elif name == "diagnose_draw":
        if set(fields) & {"samples", "fragments"} and not args.get("points"):
            raise ValueError("Point evidence requires points")
        if "overlays" in fields and not args.get("overlays"):
            raise ValueError("Select overlay modes first")
    elif "stage_textures" in fields and not args.get("texture_stages"):
        raise ValueError("stage_textures requires texture_stages")


FAILURES = ("backfaceCulled", "depthClipped", "viewClipped", "scissorClipped", "sampleMasked",
            "shaderDiscarded", "depthTestFailed", "stencilTestFailed", "depthBoundsFailed",
            "predicationSkipped")


def failed(fragment):
    return [key for key in FAILURES if fragment.get(key) is True]


def component(mod, key, fmt):
    if not mod:
        return None
    if key in ("depth", "stencil"):
        value = mod.get(key)
        return value if type(value) in (int, float) and value >= 0 else None
    color = mod.get("col")
    if isinstance(color, dict):
        color = color.get("uintValue" if "UINT" in fmt else "intValue" if "SINT" in fmt else "floatValue")
    i = "RGBA".index(key)
    if isinstance(color, list) and i < len(color) and type(color[i]) in (int, float):
        return color[i]
    return None


def changed_channels(fragment, fmt):
    # As in Skill pixels.py, a failed depth/stencil test can still update stencil.
    failures = set(failed(fragment))
    channels = []
    for key in ("R", "G", "B", "A", "depth", "stencil"):
        if failures and (key != "stencil" or failures - {"depthTestFailed", "stencilTestFailed"}):
            continue
        before = component(fragment.get("preMod"), key, fmt)
        after = component(fragment.get("postMod"), key, fmt)
        if before is not None and after is not None and before != after:
            channels.append(key)
    return channels


def _sample(row, selected, fmt, brief):
    out = dict(row)
    if "picks" not in selected and not (row.get("pick_pixel") or {}).get("error"):
        out.pop("pick_pixel", None)
    history = row.get("pixel_history")
    if not history or "items" not in history:
        return out
    page = dict(history)
    items = page.pop("items")
    out.pop("changes", None)
    out.pop("failures", None)
    summarize = brief or bool(selected & {"changes", "failures"})
    if summarize or "fragments" not in selected:
        changes, failures = [], []
        direct_writes = 0
        serialization_errors = []
        for i, item in enumerate(items, page.get("offset", 0)):
            identity = {"eventId": item.get("eventId"), "history_index": i}
            if item.get("directShaderWrite"):
                direct_writes += 1
            if "serialization_error" in item:
                serialization_errors.append(dict(identity, error=item["serialization_error"]))
            if not summarize:
                continue
            channels = changed_channels(item, fmt)
            flags = failed(item)
            if channels:
                changes.append(dict(identity, channels=channels))
            if flags:
                failures.append(dict(identity, failed=flags))
        if brief:
            out["page_counts"] = {
                "changes": len(changes), "failures": len(failures),
                "channels": dict(Counter(key for row in changes for key in row["channels"])),
                "failed": dict(Counter(key for row in failures for key in row["failed"])),
            }
        if "fragments" not in selected:
            if direct_writes:
                out["direct_write_count"] = direct_writes
            if serialization_errors:
                out["serialization_errors"] = serialization_errors
        if "changes" in selected:
            out["changes"] = changes
        if "failures" in selected:
            out["failures"] = failures
    if "fragments" not in selected:
        out["pixel_history"] = page
    return out


def _binding_gaps(data, omitted):
    gaps = {}
    for key in ("pipe", "state"):
        if key in omitted and (data.get(key) or {}).get("unsupported"):
            gaps[key] = data[key]["unsupported"]
    if "io" in omitted:
        for key, meta in (data.get("io") or {}).items():
            if key.endswith("_meta") and (meta.get("errors") or meta.get("truncated")):
                gaps["io." + key] = meta
    if "stage_textures" in omitted:
        for stage, page in (data.get("stage_textures") or {}).items():
            if not page.get("complete") or page.get("errors"):
                gaps["stage_textures." + stage] = {k: v for k, v in page.items() if k != "textures"}
    return gaps


def binding_fields(args):
    validate_view("get_bindings", args)
    if "fields" in args:
        return set(args["fields"])
    fields = set(MODULES["get_bindings"])
    if args.get("view") in ("brief", "standard"):
        fields.discard("shader")
    if args.get("view") == "brief":
        fields.discard("pipe")
    return fields


def _binding_summary(out):
    # Keep resource identities, slot mappings, write masks and every failure.
    # Names, marker ancestry and full blend equations belong to the detail view.
    if out.get("context"):
        out["context"] = {"marker_path": out["context"].get("marker_path", "")}
    state = out.get("state") or {}
    blend = state.get("blend") or {}
    if blend.get("targets"):
        targets = [{k: row[k] for k in ("slot", "enabled", "write_mask", "logic_enabled") if k in row}
                   for row in blend["targets"]]
        out["state"] = dict(state, blend=dict(blend, targets=targets))
    if out.get("io"):
        io = out["io"] = dict(out["io"])
        for key, value in io.items():
            if key.endswith("_meta") and isinstance(value, dict):
                io[key] = {k: v for k, v in value.items() if k in (
                    "total_bindings", "unique_resources", "total_resources", "reported_uses", "truncated", "errors")}
            elif key in ("in_tex", "out_uav", "out_rt", "out_next"):
                io[key] = [{k: v for k, v in row.items() if k in (
                    "rid", "slot", "slots", "src", "eid", "usage", "errors", "complete")}
                    if isinstance(row, dict) else row for row in value]
            elif key == "out_ds" and value:
                io[key] = {"rid": value.get("rid")}
    out["summary_only"] = True


def _brief(name, out):
    # A soft byte target: never discard target identity, point outcomes or errors.
    candidates = []
    if name == "get_descriptor_access" and out.get("items"):
        out["page_evidence_counts"] = dict(Counter(row.get("evidence_kind", "unknown") for row in out["items"]))
        out["page_unresolved_count"] = sum(bool(row.get("unresolved")) for row in out["items"])
        candidates.append((out, "items", "items"))
    if name == "get_bindings":
        _binding_summary(out)
        if out.get("io"):
            io = out["io"] = dict(out["io"])
            for key in ("in_tex", "out_next", "out_uav"):
                candidates.append((io, key, "io." + key))
        if out.get("stage_textures"):
            stages = out["stage_textures"] = {k: dict(v) for k, v in out["stage_textures"].items()}
            for stage, page in stages.items():
                candidates.append((page, "textures", "stage_textures." + stage + ".textures"))
    for parent, key, path in candidates:
        rows = parent.get(key)
        if not rows:
            continue
        while len(parent[key]) > 1:
            if len(json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= 4096:
                return
            parent[key] = parent[key][:len(parent[key]) // 2]
            out.setdefault("omitted_rows", {})[path] = len(rows) - len(parent[key])


def project(name, data, args):
    view = args.get("view", "full" if "fields" in args else DEFAULT_VIEW.get(name, "standard"))
    modules = set(MODULES[name])
    selected = set(args.get("fields", modules))
    if name == "get_bindings":
        selected = binding_fields(args)
    elif "fields" not in args and view != "full":
        selected -= {"fragments", "declarations", "shader"}
        if view == "brief":
            selected -= {"pipe", "changes", "failures"}
    out = dict(data)
    omitted = modules - selected
    if name == "probe_pixels" and "samples" in data:
        out["samples"] = [_sample(row, selected, data.get("format") or "", view == "brief")
                          for row in data["samples"]]
    elif name == "get_descriptor_access" and "items" in data:
        columns = {"location": "locations", "resource": "resources",
                   "declaration": "declarations", "declarations": "declarations",
                   "reflection": "declarations", "source": "evidence"}
        out["items"] = [{k: v for k, v in row.items() if columns.get(k) not in omitted}
                        for row in data["items"]]
    else:
        if name != "get_bindings":
            omitted &= data.keys()
        elif "stage_textures" not in data and not args.get("texture_stages"):
            omitted.discard("stage_textures")
        for field in omitted:
            out.pop(field, None)
        if name == "get_bindings":
            gaps = _binding_gaps(data, omitted)
            if gaps:
                out["binding_gaps"] = gaps
    if omitted:
        out["omitted_fields"] = sorted(omitted.union(data.get("omitted_fields", ())))
    if view == "brief":
        _brief(name, out)
    return out
