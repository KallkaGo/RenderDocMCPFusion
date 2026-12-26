"""Caller-scoped snapshots of normalized pages. All access runs on the router loop."""
from collections import OrderedDict
from dataclasses import dataclass
import json
import runpy
import secrets

from .artifacts import json_safe
from .config import resource_root
from .errors import FusionError, require


# The bridge also runs standalone in qrenderdoc; don't import its GUI package.
_views = runpy.run_path(str(resource_root() / "bridge_extension/renderdoc_fusion_bridge/domains/result_views.py"))
project = _views["project"]
validate_view = _views["validate_view"]
MODULES = _views["MODULES"]


def _available(name, data, args):
    if name == "probe_pixels":
        rows = data.get("samples", [])
        available = set()
        if any(row.get("pick_pixel") is not None for row in rows):
            available.add("picks")
        if any("items" in (row.get("pixel_history") or {}) for row in rows):
            available.update(("changes", "failures", "fragments"))
        return available
    if name == "get_descriptor_access":
        available = set(MODULES[name]) if "items" in data else set()
        if data.get("items") and not any("declaration" in row or "reflection" in row
                                         or "declarations" in row for row in data["items"]):
            available.discard("declarations")
        return available
    available = set(MODULES[name]).intersection(data)
    if name == "diagnose_draw":
        if not args.get("points"):
            available -= {"samples", "fragments"}
        if not args.get("overlays"):
            available.discard("overlays")
    return available


def _page(name, payload, fields, offset, limit):
    pages = {}

    def page(key, rows):
        part = rows[offset:offset + limit]
        end = offset + len(part)
        pages[key] = {"offset": offset, "count": len(part), "total": len(rows),
                      "next_offset": end if end < len(rows) else None}
        return part

    if name == "probe_pixels":
        # Keep point identities and native cursors beside the flattened local lists.
        samples = payload.get("samples", [])
        for sample in samples:
            history = sample.get("pixel_history")
            if history and "items" in history:
                rows = payload.setdefault("fragments", [])
                for i, item in enumerate(history.pop("items"), history.get("offset", 0)):
                    rows.append(dict(item, index=sample["index"], history_index=i))
            for field in ("changes", "failures"):
                if field in sample:
                    payload.setdefault(field, []).extend(dict(item, index=sample["index"])
                                                         for item in sample.pop(field))
        if "picks" in fields:
            payload["samples"] = page("samples", samples)
    if name == "get_bindings":
        # Page record collections, never vectors such as blend constants.
        for key in ("io", "shader", "shader.bindings", "shader.sig", "state.blend"):
            group = payload
            for part in key.split("."):
                group = group.get(part) if isinstance(group, dict) else None
            if isinstance(group, dict):
                for field, rows in group.items():
                    if isinstance(rows, list):
                        group[field] = page(key + "." + field, rows)
        for stage, group in (payload.get("stage_textures") or {}).items():
            if "textures" in group:
                group["textures"] = page("stage_textures." + stage + ".textures", group["textures"])
    for key in (*MODULES[name], "items"):
        if isinstance(payload.get(key), list):
            payload[key] = page(key, payload[key])
    return pages


@dataclass
class _Snapshot:
    caller: str
    handle: str
    expires: float
    raw: bytes


class Snapshots:
    MAX_ITEM = 2 << 20
    MAX_HANDLE = 8 << 20
    MAX_TOTAL = 32 << 20

    def __init__(self, clock):
        self.clock = clock
        self.rows = OrderedDict()
        self.total = 0
        self.sizes = {}

    def _drop(self, ref):
        row = self.rows.pop(ref)
        size = len(row.raw)
        self.total -= size
        self.sizes[row.handle] -= size
        if not self.sizes[row.handle]:
            del self.sizes[row.handle]

    def discard(self, *, caller=None, handle=None):
        for ref, row in list(self.rows.items()):
            if row.caller == caller or row.handle == handle:
                self._drop(ref)

    def expire(self):
        now = self.clock()
        for ref, row in list(self.rows.items()):
            if now >= row.expires:
                self._drop(ref)

    def save(self, caller, handle, epoch, name, data, args):
        if epoch is None:
            return {"retained": False, "reason": "EPOCH_UNAVAILABLE"}
        snapshot = {"source_tool": name, "source_epoch": epoch, "schema_version": 1,
                    "snapshot": True, "available": sorted(_available(name, data, args)), "payload": data}
        raw = json.dumps(json_safe(snapshot), ensure_ascii=False, allow_nan=False,
                         separators=(",", ":")).encode("utf-8")
        size = len(raw)
        if size > self.MAX_ITEM:
            return {"retained": False, "reason": "RESULT_TOO_LARGE", "snapshot_bytes": size}
        self.expire()
        while self.sizes.get(handle, 0) + size > self.MAX_HANDLE:
            self._drop(next(ref for ref, row in self.rows.items() if row.handle == handle))
        while self.total + size > self.MAX_TOTAL:
            self._drop(next(iter(self.rows)))
        ref = secrets.token_urlsafe(24)
        self.rows[ref] = _Snapshot(caller, handle, self.clock() + 600, raw)
        self.sizes[handle] = self.sizes.get(handle, 0) + size
        self.total += size
        return {"retained": True, "result_ref": ref, "source_epoch": epoch, "snapshot_bytes": size}

    def read(self, caller, handle, epoch, args):
        ref = args.get("result_ref")
        require(isinstance(ref, str) and ref and not args.keys() - {"result_ref", "fields", "offset", "limit"},
                "INVALID_ARGUMENT", "Pass result_ref, fields and optional offset/limit")
        row = self.rows.get(ref)
        require(row and row.caller == caller and row.handle == handle, "RESULT_NOT_FOUND", "Unknown result")
        snapshot = json.loads(row.raw)
        if self.clock() >= row.expires or snapshot["source_epoch"] != epoch:
            self._drop(ref)
            raise FusionError("RESULT_NOT_FOUND", "Unknown result")
        name = snapshot["source_tool"]
        fields = args.get("fields")
        try:
            _views["validate_fields"](name, fields)
        except ValueError as exc:
            raise FusionError("INVALID_ARGUMENT", str(exc)) from exc
        offset, limit = args.get("offset", 0), args.get("limit", 64)
        require(type(offset) is int and offset >= 0 and type(limit) is int and 1 <= limit <= 256,
                "INVALID_ARGUMENT", "Expected offset >= 0 and limit 1..256")
        missing = set(fields) - set(snapshot.pop("available"))
        if missing:
            raise FusionError("NOT_CAPTURED", "Modules not captured", {"fields": sorted(missing)})
        projection = {"fields": fields}
        if name == "get_bindings" and "stage_textures" in fields:
            projection["texture_stages"] = "all"
        payload = project(name, snapshot["payload"], projection)
        snapshot["payload"] = payload
        snapshot["pages"] = _page(name, payload, fields, offset, limit)
        self.rows.move_to_end(ref)
        return snapshot
