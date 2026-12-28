import asyncio
from contextlib import ExitStack, suppress
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import uuid
import time

MCP_IDLE_TIMEOUT_SECONDS = 600.0

from .artifacts import Artifacts
from .errors import BackendTransportError, FusionError, require
from .gui import GuiBackend
from .headless import HeadlessBackend
from .extended_api import GUI_EXTRA_SCHEMAS, P3_FEATURES, PARAM_NAMES, PUBLIC_TO_NATIVE, VIEW, dispatch_extended


BATCH_READONLY_TOOLS = frozenset((
    "get_descriptor_access",
    "list_draws", "get_frame_summary", "get_draw_call_details", "get_pipeline_state",
    "get_shader_info", "get_bindings", "get_cbuffer_data", "get_textures", "get_buffers",
    "get_resources", "get_texture_info", "get_texture_data", "get_buffer_contents",
    "pick_pixel", "get_texture_minmax", "pixel_history", "get_post_vs_data",
    "get_debug_messages", "get_bound_textures", "analyze_lighting",
    "find_draws_by_shader", "find_draws_by_resource", "find_draws_by_texture",
    "debug_vulkan_bindings", "call_backend_tool",
))
BATCH_NATIVE_READONLY_TOOLS = frozenset((
    "get_descriptor_access",
    "list_passes", "list_events", "list_draws", "get_resource_usage", "get_resource_info",
    "get_log", "get_stats", "get_pass_info", "get_draw_info", "get_pipeline_state",
    "get_bindings", "get_shader", "list_shaders", "search_shaders", "list_resources",
    "get_texture_stats", "pixel_history", "pick_pixel", "get_pass_attachments",
    "get_pass_stats", "get_pass_dependencies", "find_pass_for_event",
    "find_events", "get_frame_packet", "get_pass_packet", "get_draw_packet",
    "inspect_pipeline_state", "inspect_shader", "inspect_cbuffer_values",
    "read_buffer", "get_shader_disasm", "get_shader_source", "get_shader_code",
    "inspect_texture_usage", "get_textures", "get_buffers", "get_resources",
    "get_texture_info", "get_texture_data", "get_buffer_contents",
    "get_texture_minmax", "get_post_vs_data", "get_debug_messages",
    "get_bound_textures", "analyze_lighting", "find_draws_by_shader",
    "find_draws_by_resource", "find_draws_by_texture", "debug_vulkan_bindings",
))


def validate_export(name, args):
    if name in ("export_buffer", "export_texture", "export_render_target", "export_mesh", "export_drawcall", "export_to_unity"):
        require(type(args.get("compute_hash", False)) is bool, "INVALID_ARGUMENT", "Expected boolean compute_hash")
    if name not in ("export_buffer", "export_texture", "export_textures", "export_render_target"):
        return
    eid = args.get("event_id")
    require(type(eid) is int and 1 <= eid < 2**32, "INVALID_ARGUMENT", "Expected event_id in 1..4294967295")
    if name == "export_buffer":
        for key in ("offset", "length"):
            value = args.get(key, 0)
            require(type(value) is int and 0 <= value < 2**64, "INVALID_ARGUMENT", f"Invalid {key}")
    elif name == "export_texture":
        fmt = args.get("format", "PNG")
        require(type(fmt) is str and fmt in ("PNG", "HDR", "DDS"), "INVALID_ARGUMENT", "Expected format in PNG, HDR, DDS")
    elif name == "export_textures":
        items = args.get("items")
        require(set(args) == {"event_id", "items"} and isinstance(items, list) and 1 <= len(items) <= 8,
                "INVALID_ARGUMENT", "Expected event_id and 1 to 8 texture items")
        previews = set()
        for index, item in enumerate(items):
            require(isinstance(item, dict) and set(item) in ({"resource_id", "format", "output_path"},
                                                             {"resource_id", "format", "preview_id"}),
                    "INVALID_ARGUMENT", f"items[{index}] needs one texture destination")
            rid, fmt = item["resource_id"], item["format"]
            require(isinstance(rid, str) and re.fullmatch(r"(?:ResourceId::)?[1-9][0-9]*", rid),
                    "INVALID_ARGUMENT", f"Invalid texture ID at items[{index}]")
            if "preview_id" in item:
                token = item["preview_id"]
                require(fmt == "TGA" and isinstance(token, str) and re.fullmatch("[0-9a-f]{32}", token)
                        and token not in previews, "INVALID_ARGUMENT", f"Invalid preview at items[{index}]")
                previews.add(token)
                continue
            dest = item["output_path"]
            require(fmt in ("PNG", "HDR", "DDS", "TGA") and isinstance(dest, str) and "\0" not in dest
                    and Path(dest).is_absolute() and os.path.splitext(dest)[1].lower() == "." + fmt.lower()
                    and (os.name != "nt" or ":" not in os.path.splitdrive(dest)[1]),
                    "INVALID_ARGUMENT", f"items[{index}] requires an absolute file path matching PNG, HDR, DDS or TGA")
    elif name == "export_render_target":
        target = args.get("target", 0)
        require(type(target) is int and 0 <= target <= 7, "INVALID_ARGUMENT", "Expected target in 0..7")


def file_digest(path):
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as source:
        while block := source.read(8 * 1024 * 1024):
            digest.update(block)
            size += len(block)
    return size, digest.hexdigest()


async def _measure(path, compute_hash):
    if not compute_hash:
        return path.stat().st_size, None
    # Cancellation of to_thread alone does not close an open Windows file handle.
    reader = asyncio.create_task(asyncio.to_thread(file_digest, path))
    try:
        size, sha = await asyncio.shield(reader)
    except asyncio.CancelledError:
        while not reader.done():
            with suppress(asyncio.CancelledError, OSError):
                await asyncio.shield(reader)
        raise
    require(size == path.stat().st_size, "EXPORT_FAILED", "Export size changed during hashing")
    return size, sha


def _publish(source, destination):
    try:
        if os.name == "nt":
            os.rename(source, destination)  # Windows rename fails if destination exists.
        else:
            os.link(source, destination)  # POSIX rename would overwrite.
    except FileExistsError as exc:
        raise FusionError("OUTPUT_EXISTS", f"Output already exists: {destination}") from exc


def path_identity(path):
    return os.path.normcase(os.path.realpath(str(path)))


@dataclass
class CaptureSession:
    id: str
    backend: str
    epoch: int
    path: str
    size: int
    modified_ns: int


HEADLESS_BLOCKED = {
    "open_capture", "capture_frame", "export_render_target", "export_texture", "export_textures", "export_buffer", "export_snapshot",
    "shader_build", "shader_replace", "shader_restore", "shader_restore_all",
    "load_capture_b", "open_capture_b", "close_capture", "close_capture_b",
}


class Router:
    def __init__(self, config, headless=None, gui=None):
        self.config = config
        self.backends = {"headless": headless or HeadlessBackend(config), "gui": gui or GuiBackend(config)}
        self.session = None
        self.features = set()
        self.replay_epoch = None
        self.artifacts = Artifacts(config.output_dir, config.inline_bytes)
        self.lock = asyncio.Lock()
        # A client may initialize this server without ever opening a capture.
        self._idle_since = time.monotonic()
        self._headless_idle_start_count = 0
        self._session_verified = False
        self._caps = json.loads((config.root / "runtime/headless/capabilities.json").read_text(encoding="utf-8-sig"))

    def capabilities(self, backend):
        if backend == "headless":
            return self._caps
        return {
            "engine": "fusion-gui-bridge", "renderdocVersion": "host RenderDoc (tested 1.46)",
            "capabilities": {"constantBufferValues": True, "actualDescriptorResourceBindings": True,
                "pipelineState": True, "shaderReflection": True, "shaderRawBytes": True,
                "bufferExport": True, "textureExport": True, "postVSRawExport": True},
            "limitations": ["Requires the Fusion bridge in qrenderdoc; the existing legacy MCP bridge is not used",
                "Shader values may have anonymous names when capture debug information is absent",
                "Post-VS export is transformed GPU data, not the original rigged model"],
        }

    def idle_remaining(self):
        if self.backends["headless"].alive or self.backends["gui"]._watch_active:
            self._idle_since = None
            return None
        if self._idle_since is None:
            self._idle_since = time.monotonic()
        return max(0.0, MCP_IDLE_TIMEOUT_SECONDS - (time.monotonic() - self._idle_since))

    def idle_expired(self):
        remaining = self.idle_remaining()
        # Loading/replaying/exporting must finish before idle shutdown is allowed.
        return remaining is not None and remaining <= 0 and not self.lock.locked()

    def headless_idle_remaining(self):
        headless = self.backends["headless"]
        if not headless.on_demand or headless.start_count == 0:
            return None
        return self.idle_remaining()

    def lifecycle_status(self):
        remaining = self.idle_remaining()
        gui = self.backends["gui"].lifecycle_status()
        state = ("gui_bound" if gui["monitored_pid"] is not None else
                 "headless_running" if self.backends["headless"].alive else "idle")
        return {"process_id": os.getpid(), "state": state,
                "bound_gui_pid": gui["monitored_pid"],
                "idle_timeout_seconds": MCP_IDLE_TIMEOUT_SECONDS,
                "idle_remaining_seconds": remaining}

    def status(self):
        return {"session": vars(self.session) if self.session else None,
            "backends": {name: {"available": backend.available, "connected": backend.alive,
                **self.capabilities(name)} for name, backend in self.backends.items()},
            "gui_windows": self.backends["gui"].windows(),
            "gui_startup": {
                "enabled": self.config.gui_autostart,
                "can_auto_start": getattr(self.backends["gui"], "can_autostart", False),
                "renderdoc_path": str(self.config.gui_executable) if self.config.gui_executable else None,
                "visible": self.config.gui_visible,
                "last_launch": getattr(self.backends["gui"], "launch_status", None),
            },
            "gui_lifecycle": self.backends["gui"].lifecycle_status(),
            "mcp_lifecycle": self.lifecycle_status(),
            "headless_runtime": {"mode": "on_demand" if self.backends["headless"].on_demand else "persistent",
                "state": "running" if self.backends["headless"].alive else "idle",
                "engine_running": self.backends["headless"].alive,
                "capture_remembered": bool(self.session and self.session.backend == "headless"),
                "idle_timeout_seconds": MCP_IDLE_TIMEOUT_SECONDS,
                "idle_remaining_seconds": self.headless_idle_remaining()},
            "output_directory": str(self.config.output_dir),
            "selection_policy": "Matching automatically launched GUI windows can be reused after a Hub restart. External manual windows require an explicit window_id. Headless on_demand releases its engine after each call and reopens the pinned file for the next query."}

    async def open_capture(self, capture_path, backend="auto", window_id=None, headless_mode="on_demand", allow_capture_switch=True):
        path = Path(capture_path).expanduser().resolve()
        require(path.is_file() and path.suffix.lower() == ".rdc", "CAPTURE_NOT_FOUND", "Expected an existing .rdc file")
        require(backend in ("auto", "headless", "gui"), "INVALID_BACKEND", "backend must be auto, headless, or gui")
        if backend == "auto":
            gui = self.backends["gui"]
            backend = "gui" if gui.available or getattr(gui, "can_autostart", False) or window_id else "headless"
        require(not window_id or backend == "gui", "INVALID_ARGUMENT", "window_id is only valid for the GUI backend")
        require(headless_mode in ("on_demand", "persistent"), "INVALID_ARGUMENT", "headless_mode must be on_demand or persistent")
        if backend == "headless":
            self.backends["gui"].deactivate_monitor()
            self.backends["headless"].on_demand = headless_mode == "on_demand"
        # Keep the previous GUI binding until connect successfully selects its
        # replacement. A failed GUI reconnect must not discard the exit watcher.
        # A failed open must not leave an apparently valid previous capture.
        self.session = None
        other = "gui" if backend == "headless" else "headless"
        if other == "headless":
            await self.backends[other].close()
        selected = self.backends[backend]
        if backend == "gui":
            await selected.connect(window_id)
            self._idle_since = None
            status = await selected.call("get_capture_status", {})
            current = status["data"]
            if current.get("loaded") and path_identity(current.get("path", "")) == path_identity(path):
                result = status
            else:
                require(allow_capture_switch, "CAPTURE_MISMATCH", "The selected external GUI must already hold the requested capture; Fusion will not change its file")
                result = await selected.call("open_capture", {"path": str(path), "wait": int(self.config.timeout)})
                status = await selected.call("get_capture_status", {})
            body = status["data"]
            require(body.get("loaded") and path_identity(body.get("path", "")) == path_identity(path), "CAPTURE_MISMATCH", "GUI did not load the requested capture")
        else:
            await selected.connect()
            result = await selected.call("open_capture", {"path": str(path)})
            # Check the open result rather than assuming a successful transport is a successful replay.
            require(isinstance(result, dict) and not result.get("error"), "OPEN_FAILED", "Headless did not confirm opening the capture")
        stat = path.stat()
        self.session = CaptureSession(uuid.uuid4().hex, backend, selected.epoch, str(path), stat.st_size, stat.st_mtime_ns)
        self.features = set(body.get("features", [])) if backend == "gui" else set()
        # An older Hub forwards unknown bridge features unchanged. Advertise the
        # public format only when both this router and the live bridge support it.
        if "save_tga_v1" in self.features:
            self.features.remove("save_tga_v1")
            if "export_textures_v1" in self.features:
                self.features.add("export_textures_tga_v1")
                if "save_tga_pipe_v1" in self.features:
                    self.features.add("export_textures_memory_v1")
        self.features.discard("save_tga_pipe_v1")
        self.replay_epoch = body.get("replay_epoch") if backend == "gui" else None
        opened = {"session": vars(self.session), "capabilities": self.capabilities(backend), "result": result}
        if self.features:
            opened.update(features=sorted(self.features), replay_epoch=self.replay_epoch)
        return opened

    async def require_session(self, *, reopen_headless=True, verify_gui_capture=True):
        require(self.session is not None, "NO_CAPTURE", "Open a capture first")
        session = self.session
        selected = self.backends[session.backend]
        path = Path(session.path)
        try:
            stat = path.stat()
        except OSError:
            self.session = None
            raise FusionError("CAPTURE_CHANGED", "The capture file is no longer accessible")
        if (stat.st_size, stat.st_mtime_ns) != (session.size, session.modified_ns):
            self.session = None
            raise FusionError("CAPTURE_CHANGED", "The capture file changed on disk; open it again")
        if session.backend == "headless" and selected.suspended and selected.epoch == session.epoch:
            if not reopen_headless:
                return selected
            try:
                await selected.connect()
                opened = await selected.call("open_capture", {"path": session.path})
                require(isinstance(opened, dict) and not opened.get("error"), "OPEN_FAILED", "Headless replay did not reopen the pinned capture")
                session.epoch = selected.epoch
            except BaseException:
                self.session = None
                raise
        if not selected.alive or selected.epoch != session.epoch:
            self.session = None
            raise FusionError("SESSION_LOST", "Backend session changed; open the capture again")
        if session.backend == "gui" and verify_gui_capture:
            status = await selected.call("get_capture_status", {})
            body = status["data"]
            self.replay_epoch = body.get("replay_epoch")
            if not body.get("loaded") or path_identity(body.get("path", "")) != path_identity(session.path):
                self.session = None
                raise FusionError("CAPTURE_CHANGED", "The GUI changed capture; open the intended capture again")
        return selected

    def export_path(self, filename, suffix, output_path=None, directory=False):
        if output_path:
            requested = Path(output_path).expanduser()
            path = requested.parent.resolve() / requested.name
        else:
            path = self.config.output_dir / (filename + "-" + uuid.uuid4().hex[:10] + suffix)
        require(not os.path.lexists(path), "OUTPUT_EXISTS", "Refusing to overwrite an existing output: " + str(path))
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    async def raw_tools(self, backend=None, *, reopen_headless=True):
        if backend:
            require(backend in self.backends, "INVALID_BACKEND", "Choose gui or headless")
            selected = self.backends[backend]
            if backend == "headless" and not selected.tools:
                require(reopen_headless, "BACKEND_UNAVAILABLE", "The remembered backend catalog is unavailable")
                await selected.connect()
        else:
            selected = await self.require_session(reopen_headless=reopen_headless)
            backend = self.session.backend
        tools = selected.tools
        if backend == "headless":
            tools = {name: spec for name, spec in tools.items() if name not in HEADLESS_BLOCKED and not name.startswith("diff_")}
        return {"backend": backend, "tools": list(tools.values()), "blocked_tools": sorted(HEADLESS_BLOCKED) if backend == "headless" else [],
            "note": "Native parameters and native result shapes; capture lifetime is managed by Fusion open_capture."}

    def _check_features(self, name, args, backend):
        feature = P3_FEATURES.get(name)
        if not feature and name == "get_bindings" and VIEW.keys() & args.keys():
            feature = "views_v1"
        if feature:
            require(backend == "gui" and feature in self.features, "UNSUPPORTED_OPERATION",
                    f"{feature} requires an updated GUI bridge")

    def _binding_args(self, args, backend):
        self._check_features("get_bindings", args, backend)
        require("event_id" in args, "INVALID_ARGUMENT", "event_id is required")
        if "texture_stages" in args:
            require(backend == "gui", "UNSUPPORTED_OPERATION", "texture_stages requires a GUI replay")
            require(args["texture_stages"] in ("auto", "all"), "INVALID_ARGUMENT", "Expected auto or all")
        if backend != "gui":
            return {"eventId": args["event_id"]}
        params = {"eid": args["event_id"], "include_shader_code": False}
        params.update({k: args[k] for k in VIEW if k in args})
        if "texture_stages" in args:
            params["texture_stages"] = args["texture_stages"]
        return params

    def _gui_native_for_batch(self, tool, qa):
        """Translate a read-only top-level tool to a native GUI bridge call, or None."""
        if tool == "call_backend_tool" and qa["tool_name"] in ("inspect_texture_usage", "get_descriptor_access"):
            # Do not bypass the native schema when skipping the per-item dispatcher.
            import jsonschema
            params = qa.get("arguments", {})
            spec = GUI_EXTRA_SCHEMAS[qa["tool_name"]]
            if not jsonschema.Draft202012Validator(spec).is_valid(params):
                return None
            return qa["tool_name"], params, None
        reverse_names = {value: key for key, value in PARAM_NAMES.items()}
        if tool == "list_draws":
            params = {"q": qa.get("filter", ""), "limit": qa.get("limit", 100)}
            for key in ("action_types", "eid_min", "eid_max"):
                if key in qa:
                    params[key] = qa[key]
            if "after_event_id" in qa and "eid_min" not in params:
                params["eid_min"] = qa["after_event_id"] + 1
            return "find_events", params, None
        if tool == "get_pipeline_state":
            require("event_id" in qa, "INVALID_ARGUMENT", "event_id is required")
            return "inspect_pipeline_state", {"eid": qa["event_id"]}, None
        if tool == "get_shader_info":
            require("event_id" in qa, "INVALID_ARGUMENT", "event_id is required")
            mode = qa.get("mode", "reflect")
            method = {"reflect": "inspect_shader", "disasm": "get_shader_disasm",
                      "source": "get_shader_source", "code": "get_shader_code"}.get(mode)
            require(method is not None, "INVALID_ARGUMENT", "Unknown shader mode")
            params = {"eid": qa["event_id"], "stage": qa.get("stage", "ps")}
            if mode != "reflect":
                params.update({k: qa[k] for k in ("offset", "max_lines") if k in qa})
                if mode in {"source", "code"} and "file_index" in qa:
                    params["file_index"] = qa["file_index"]
            return method, params, None
        if tool == "get_bindings":
            return "get_draw_packet", self._binding_args(qa, "gui"), "bindings"
        if tool == "get_cbuffer_data":
            require("event_id" in qa, "INVALID_ARGUMENT", "event_id is required")
            params = {"eid": qa["event_id"], "stage": qa.get("stage", "ps")}
            if "slot" in qa:
                params["slot"] = qa["slot"]
            return "inspect_cbuffer_values", params, None
        if tool in PUBLIC_TO_NATIVE and tool not in {"export_drawcall", "export_to_unity"} and not qa.get("output_path"):
            params = {reverse_names.get(key, key): value for key, value in qa.items()}
            return PUBLIC_TO_NATIVE[tool], params, None
        return None

    async def _dispatch_batch(self, selected, backend, args):
        queries = args.get("queries")
        require(isinstance(queries, list) and 1 <= len(queries) <= 64, "INVALID_ARGUMENT",
                "queries must be a list of 1 to 64 read-only items")
        stop_on_error = bool(args.get("stop_on_error", False))
        validated = []
        for idx, query in enumerate(queries):
            require(isinstance(query, dict), "INVALID_ARGUMENT", f"query[{idx}] must be an object")
            tool = query.get("tool")
            require(isinstance(tool, str) and tool in BATCH_READONLY_TOOLS and tool != "batch_query",
                    "INVALID_ARGUMENT", f"batch_query rejects non-readonly or recursive tool: {tool}")
            require(isinstance(query.get("arguments", {}), dict), "INVALID_ARGUMENT", "Expected object arguments")
            qa = dict(query.get("arguments") or {})
            require("retain" not in qa, "INVALID_ARGUMENT", "Snapshot retention is top-level only")
            self._check_features(tool, qa, backend)
            if tool == "get_descriptor_access":
                import jsonschema
                params = {
                    {"event_id": "eid", "resource_id": "rid"}.get(k, k): v for k, v in qa.items()}
                require(jsonschema.Draft202012Validator(GUI_EXTRA_SCHEMAS["get_descriptor_access"]).is_valid(params),
                        "INVALID_ARGUMENT", "Invalid descriptor batch item")
            if tool == "call_backend_tool":
                native_name = qa.get("tool_name")
                require(isinstance(native_name, str) and native_name in BATCH_NATIVE_READONLY_TOOLS,
                        "INVALID_ARGUMENT", f"batch_query rejects native tool: {native_name}")
                if native_name == "get_descriptor_access":
                    self._check_features(native_name, {}, backend)
            validated.append((idx, tool, qa))

        # Single-TCP-round-trip fast path on new GUI bridge when all sub-queries map cleanly.
        if backend == "gui" and getattr(selected, "supports_inline_capture_check", False):
            mapped = []
            can_native_batch = True
            for idx, tool, qa in validated:
                try:
                    entry = self._gui_native_for_batch(tool, qa)
                except FusionError:
                    can_native_batch = False
                    break
                if entry is None:
                    can_native_batch = False
                    break
                mapped.append((idx, tool, entry[0], entry[1], entry[2]))
            if can_native_batch:
                try:
                    native_res = await asyncio.wait_for(
                        selected.call("batch", {
                            "calls": [{"method": m, "params": p} for _, _, m, p, _ in mapped],
                            "stop_on_error": stop_on_error,
                            "timeout_seconds": float(self.config.timeout),
                        }),
                        timeout=float(self.config.timeout) + 1.0,
                    )
                except asyncio.TimeoutError as exc:
                    raise FusionError("BATCH_TIMEOUT", f"batch_query exceeded {self.config.timeout:g}s budget") from exc
                except FusionError as exc:
                    if isinstance(exc.details, dict) and exc.details.get("code") == "batch_timeout":
                        raise FusionError("BATCH_TIMEOUT", exc.details.get("msg") or f"batch_query exceeded {self.config.timeout:g}s budget", exc.details) from exc
                    raise
                raw_items = (native_res.get("data") or {}).get("items", [])
                items = []
                for pos, raw in enumerate(raw_items):
                    idx, tool, _, _, wrapper = mapped[pos]
                    sub_res = raw.get("result")
                    if raw.get("ok"):
                        data = {"binding_kind": "actual_resources", "result": sub_res} if wrapper == "bindings" else sub_res
                        items.append({"index": idx, "tool": tool, "ok": True, "data": data})
                    else:
                        err = (sub_res or {}).get("err") or {"code": "BACKEND_ERROR", "msg": "Sub-query failed"}
                        items.append({"index": idx, "tool": tool, "ok": False, "error": {
                            "code": str(err.get("code", "BACKEND_ERROR")),
                            "message": str(err.get("msg", err.get("message", "Sub-query failed"))),
                        }})
                succeeded = sum(1 for x in items if x["ok"])
                return {
                    "items": items, "count": len(items), "succeeded": succeeded,
                    "failed": len(items) - succeeded,
                    "stopped_early": bool((native_res.get("data") or {}).get("stopped_early", False)),
                    "transport": "gui_native_batch",
                }

        # Sequential in-session execution (Headless or legacy/mixed GUI), zero extra require_session calls.
        deadline = time.monotonic() + self.config.timeout
        prev_verified = self._session_verified
        self._session_verified = True
        items = []
        stopped_early = False
        try:
            for idx, tool, qa in validated:
                if time.monotonic() >= deadline:
                    raise FusionError("BATCH_TIMEOUT", f"batch_query exceeded {self.config.timeout:g}s budget at index {idx}")
                try:
                    data = await self.dispatch(tool, qa)
                    items.append({"index": idx, "tool": tool, "ok": True, "data": data})
                except BackendTransportError:
                    raise
                except FusionError as exc:
                    if exc.code in {"CAPTURE_CHANGED", "SESSION_LOST"}:
                        raise
                    items.append({"index": idx, "tool": tool, "ok": False, "error": {
                        "code": exc.code, "message": str(exc),
                    }})
                    if stop_on_error:
                        stopped_early = True
                        break
        finally:
            self._session_verified = prev_verified
        succeeded = sum(1 for x in items if x["ok"])
        return {
            "items": items, "count": len(items), "succeeded": succeeded,
            "failed": len(items) - succeeded, "stopped_early": stopped_early,
        }

    async def dispatch(self, name, args):
        if name == "get_backend_status":
            return self.status()
        if name == "open_capture":
            return await self.open_capture(**args)
        if name == "list_backend_tools":
            return await self.raw_tools(**args)
        if name == "get_capture_status" and self.session is None:
            return {"loaded": False, "session": None}
        if name == "get_capture_status" and self.session.backend == "headless" and self.backends["headless"].suspended:
            session = self.session
            try:
                stat = Path(session.path).stat()
            except OSError:
                self.session = None
                raise FusionError("CAPTURE_CHANGED", "The capture file is no longer accessible")
            if (stat.st_size, stat.st_mtime_ns) != (session.size, session.modified_ns):
                self.session = None
                raise FusionError("CAPTURE_CHANGED", "The capture file changed on disk; open it again")
            return {"loaded": False, "session": vars(session), "replay_state": "idle",
                "engine_running": False, "will_reopen_on_query": True}
        validate_export(name, args)
        selected = await self.require_session(reopen_headless=name != "export_textures",
                                              verify_gui_capture=not self._session_verified)
        backend = self.session.backend
        if name == "batch_query":
            return await self._dispatch_batch(selected, backend, args)
        eid = args.get("event_id")
        if name in PUBLIC_TO_NATIVE:
            self._check_features(name, args, backend)
            return await dispatch_extended(self, selected, name, args)
        if name == "get_capture_status":
            return {"session": vars(self.session), "capture": await selected.call("get_capture_status" if backend == "gui" else "get_capture_info", {})}
        if name == "list_draws":
            limit, offset = args.get("limit", 100), args.get("offset", 0)
            if backend == "gui":
                params = {"q": args.get("filter", ""), "limit": limit}
                for key in ("action_types", "eid_min", "eid_max"):
                    if key in args:
                        params[key] = args[key]
                if "after_event_id" in args and "eid_min" not in params:
                    params["eid_min"] = args["after_event_id"] + 1
                return await selected.call("find_events", params)
            filtered = any(k in args for k in ("action_types", "eid_min", "eid_max", "after_event_id"))
            if filtered:
                native = await selected.call("list_events", {"filter": args.get("filter", "")})
                rows = native if isinstance(native, list) else (native.get("events", []) if isinstance(native, dict) else [])
                wanted = set(args.get("action_types") or ["Draw"])
                def kind(row):
                    flags = str(row.get("flags", "")).lower()
                    if "dispatch" in flags:
                        return "Dispatch"
                    if "drawcall" in flags or "draw" in flags:
                        return "Draw"
                    if "clear" in flags:
                        return "Clear"
                    if "copy" in flags or "resolve" in flags:
                        return "Copy"
                    if "pushmarker" in flags or "setmarker" in flags or "marker" in flags:
                        return "Marker"
                    return "Action"
                out = []
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    eidv = int(row.get("eventId", row.get("eid", 0)) or 0)
                    if args.get("eid_min") is not None and eidv < args["eid_min"]:
                        continue
                    if args.get("eid_max") is not None and eidv > args["eid_max"]:
                        continue
                    if args.get("after_event_id") is not None and eidv <= args["after_event_id"]:
                        continue
                    k = kind(row)
                    if "All" not in wanted and k not in wanted:
                        continue
                    out.append({**row, "action_type": k})
                    if len(out) >= limit:
                        break
                has_outputs = any("outputs" in r for r in out)
                return {
                    "actions": out, "items": out, "count": len(out),
                    "truncated": len(out) >= limit,
                    "outputs_available": has_outputs,
                    "semantics": "headless_list_events_filtered",
                }
            result = await selected.call("list_draws", {"filter": args.get("filter", ""), "limit": limit})
            return {"result": result, "limit": limit, "truncation": "upstream does not report total; a full page may have more results", "known_issue": "v0.3.0 draw names/drawIndex can be empty/zero; eventId is authoritative"}
        if name == "get_pipeline_state":
            return await selected.call("inspect_pipeline_state" if backend == "gui" else name, {"eid" if backend == "gui" else "eventId": eid})
        if name == "get_shader_info":
            mode = args.get("mode", "reflect")
            if backend == "gui":
                method = {"reflect": "inspect_shader", "disasm": "get_shader_disasm", "source": "get_shader_source", "code": "get_shader_code"}.get(mode)
                require(method is not None, "INVALID_ARGUMENT", "Unknown shader mode")
                params = {"eid": eid, "stage": args.get("stage", "ps")}
                if mode != "reflect":
                    params.update({key: args[key] for key in ("offset", "max_lines") if key in args})
                    if mode in {"source", "code"} and "file_index" in args:
                        params["file_index"] = args["file_index"]
                return await selected.call(method, params)
            require(mode in {"reflect", "disasm"}, "UNSUPPORTED_OPERATION", "Headless shader queries support reflect/disasm only")
            require(not any(key in args for key in ("offset", "max_lines", "file_index")), "UNSUPPORTED_OPERATION", "Headless shader queries do not support text pagination or source selection")
            return await selected.call("get_shader", {"eventId": eid, "stage": args.get("stage", "ps"), "mode": args.get("mode", "reflect")})
        if name == "get_bindings":
            params = self._binding_args(args, backend)
            result = await selected.call("get_draw_packet" if backend == "gui" else name, params)
            return {"binding_kind": "actual_resources" if backend == "gui" else "declarations_only", "result": result}
        if name == "get_cbuffer_data":
            require(backend == "gui", "UNSUPPORTED_OPERATION", "The bundled headless v0.3.0 cannot read constant values; explicitly reopen with backend='gui'")
            return await selected.call("inspect_cbuffer_values", {"eid": eid, "stage": args.get("stage", "ps"), **({"slot": args["slot"]} if "slot" in args else {})})
        compute_hash = args.get("compute_hash", False)
        if name == "export_buffer":
            if backend != "gui":
                require(self._headless_supports_prop(selected, "export_buffer", "outputPath"),
                        "UNSUPPORTED_OPERATION", "This headless engine does not support explicit-destination buffer export; reopen with backend='gui'")
            path = self.export_path("buffer", ".bin", args.get("output_path"))
            if backend == "gui":
                return await selected.call("export_buffer", {"eid": eid, "rid": args["resource_id"], "dest": str(path),
                    "offset": args.get("offset", 0), "length": args.get("length", 0), "overwrite": False,
                    "compute_hash": compute_hash})
            return await self._export_file(selected, name, path, ".bin", {
                "eventId": eid,
                "resourceId": self._headless_rid(args["resource_id"]),
                "offset": args.get("offset", 0),
                "size": args.get("length", 0),
            }, compute_hash=compute_hash)
        if name == "export_textures":
            require(backend == "gui" and "export_textures_v1" in self.features, "UNSUPPORTED_OPERATION",
                    "export_textures requires a GUI window with the export_textures_v1 bridge feature")
            if any(item["format"] == "TGA" for item in args["items"]):
                require("export_textures_tga_v1" in self.features, "UNSUPPORTED_OPERATION",
                        "TGA requires a GUI window with export_textures_tga_v1")
            if any("preview_id" in item for item in args["items"]):
                require("export_textures_memory_v1" in self.features, "UNSUPPORTED_OPERATION",
                        "Memory previews require export_textures_memory_v1")
            return await self._export_textures(selected, eid, args["items"])
        if name == "export_texture":
            fmt = args.get("format", "PNG")
            if backend != "gui":
                require(self._headless_supports_prop(selected, "export_texture", "outputPath"),
                        "UNSUPPORTED_OPERATION", "This headless engine does not support explicit-destination texture export; use export_render_target or reopen with backend='gui'")
            path = self.export_path("texture", "." + fmt.lower(), args.get("output_path"))
            if backend == "gui":
                return await selected.call("debug_save_texture", {"eid": eid, "rid": args["resource_id"], "dest": str(path), "format": fmt, "overwrite": False})
            return await self._export_file(selected, name, path, "." + fmt.lower(), {
                "eventId": eid,
                "resourceId": self._headless_rid(args["resource_id"]),
                "format": fmt,
            }, compute_hash=compute_hash)
        if name == "export_mesh":
            if backend == "gui":
                path = self.export_path("postvs", "", args.get("output_path"), directory=True)
                return await selected.call("export_postvs", {"eid": eid, "dest": str(path), "compute_hash": compute_hash})
            require(not compute_hash, "UNSUPPORTED_OPERATION", "compute_hash for export_mesh requires GUI replay")
            path = self.export_path("postvs", ".obj", args.get("output_path"))
            result = await selected.call("export_mesh", {"eventId": eid, "stage": "vs-out", "format": "obj", "outputPath": str(path)})
            return {"result": result, "semantics": "post-transform xyz/triangles only; no UV, normal, skeleton or original model coordinates"}
        if name == "export_render_target":
            require(backend == "headless", "UNSUPPORTED_OPERATION", "GUI: use get_bindings then export_texture with the desired output resource ID")
            return await self.export_render_target(selected, eid, args.get("target", 0), args.get("output_path"),
                                                   compute_hash=compute_hash)
        if name == "call_backend_tool":
            native, params = args["tool_name"], dict(args.get("arguments", {}))
            if native in P3_FEATURES:
                self._check_features(native, params, backend)
            catalog = (await self.raw_tools())["tools"]
            allowed = {tool["name"]: tool for tool in catalog}
            require(native in allowed, "UNSUPPORTED_TOOL", "Native tool is not in this session's allowed catalog")
            import jsonschema
            try:
                jsonschema.validate(params, allowed[native]["inputSchema"])
            except jsonschema.ValidationError as exc:
                raise FusionError("INVALID_ARGUMENT", exc.message) from exc
            if "eventId" in allowed[native]["inputSchema"].get("properties", {}):
                require("eventId" in params, "EVENT_REQUIRED", "Pass eventId explicitly; Fusion does not use implicit GUI/current-event state")
            if backend == "gui" and "dest" in params:
                params["dest"] = str(self.export_path("native", "", params["dest"]))
                if "overwrite" in params:
                    params["overwrite"] = False
            if native == "export_mesh" and backend == "headless":
                path = self.export_path("postvs", ".obj", params.get("outputPath"))
                params["outputPath"] = str(path)
            if native == "assert_image" and backend == "headless":
                if params.get("diffOutputPath"):
                    params["diffOutputPath"] = str(self.export_path("diff", ".png", params["diffOutputPath"]))
                for key in ("expectedPath", "actualPath"):
                    params[key] = str(Path(params[key]).expanduser().resolve())
            return await selected.call(native, params)
        raise FusionError("UNKNOWN_TOOL", name)

    @staticmethod
    def _headless_supports_prop(selected, tool_name, prop_name):
        tool = (getattr(selected, "tools", None) or {}).get(tool_name) or {}
        props = (tool.get("inputSchema") or {}).get("properties") or {}
        return prop_name in props

    @staticmethod
    def _headless_rid(rid):
        text = str(rid)
        return text if text.startswith("ResourceId::") else "ResourceId::" + text

    async def _export_textures(self, selected, eid, items):
        # Keep SaveTexture away from final paths, even if the GUI outlives the
        # request. Same-volume staging allows exclusive publication without copying.
        try:
            paths = [Path(item["output_path"]) for item in items if "output_path" in item]
            paths = [path.parent.resolve() / path.name for path in paths]
            destinations = set(paths)
            require(len(destinations) == len(paths) and all(destinations.isdisjoint(p.parents) for p in paths),
                    "INVALID_ARGUMENT", "Duplicate or conflicting texture output paths")
            for path in paths:
                require(not os.path.lexists(path), "OUTPUT_EXISTS", f"Output already exists: {path}")
            with ExitStack() as staging:
                folders, native = {}, []
                file_paths = iter(paths)
                for index, item in enumerate(items):
                    if "preview_id" in item:
                        native.append({"rid": item["resource_id"], "format": "TGA", "preview_id": item["preview_id"]})
                        continue
                    path = next(file_paths)
                    if path.parent not in folders:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        folders[path.parent] = staging.enter_context(
                            tempfile.TemporaryDirectory(prefix=".fusion-", dir=path.parent))
                    source = Path(folders[path.parent]) / f"{index}{path.suffix}"
                    native.append({"rid": item["resource_id"], "format": item["format"], "dest": str(source)})
                result = await selected.call("export_textures", {"eid": eid, "items": native})
                data = result.get("data")
                rows = data.get("items") if isinstance(data, dict) else None
                require(isinstance(rows, list) and len(rows) == len(items), "EXPORT_FAILED",
                        "GUI returned an incomplete texture batch")
                files = []
                for index, (row, request) in enumerate(zip(rows, native)):
                    message = f"Invalid texture result at items[{index}]"
                    require(isinstance(row, dict) and row.get("rid") == request["rid"]
                            and row.get("format") == request["format"] and not row.get("error"),
                            "EXPORT_FAILED", message)
                    if "preview_id" in request:
                        require(row.get("preview_id") == request["preview_id"] and "path" not in row,
                                "EXPORT_FAILED", message)
                        continue
                    source = Path(request["dest"])
                    require(row.get("path") == str(source) and not source.is_symlink() and source.is_file()
                            and source.stat().st_size > 0, "EXPORT_FAILED", message)
                    path = paths[len(files)]
                    require(not os.path.lexists(path), "OUTPUT_EXISTS", f"Output already exists: {path}")
                    files.append((row, path))
                for row, path in files:
                    _publish(Path(row["path"]), path)
                    row.update(path=str(path), requested_dest=str(path))
                return result
        except OSError as exc:
            raise FusionError("EXPORT_FAILED", str(exc)) from exc

    async def _export_file(self, selected, name, path, extension, params, *, compute_hash):
        # The engine creates an exclusive sibling and publishes without replacement to
        # this request-specific name. Only Fusion can publish to the user's final name.
        staged = path.with_name(".fusion-" + uuid.uuid4().hex + extension)
        require(not os.path.lexists(staged), "OUTPUT_EXISTS", "Export staging path exists")
        owned = True
        try:
            try:
                result = await selected.call(name, {**params, "outputPath": str(staged)})
            except FusionError as exc:
                if exc.code == "OUTPUT_EXISTS" or "OUTPUT_EXISTS:" in str(exc.details):
                    owned = False
                    raise FusionError("OUTPUT_EXISTS", "Export staging path exists") from exc
                raise
            require(staged.is_file() and not staged.is_symlink(), "EXPORT_FAILED", "Missing export file")
            size, sha = await _measure(staged, compute_hash)
            declared = result.get("byteSize") if isinstance(result, dict) else None
            require(type(declared) is int and declared == size,
                    "EXPORT_FAILED", "Export byteSize does not match file")
            require(not params.get("size") or params["size"] == size,
                    "EXPORT_FAILED", "Export did not return the requested number of bytes")
            require(name == "export_buffer" or size > 0, "EXPORT_FAILED", "Empty texture")
            _publish(staged, path)
            owned = os.name != "nt"
            return {"path": str(path), "byte_count": size, "sha256": sha,
                    "transport": "headless_in_process", "result": {**result, "path": str(path)}}
        except OSError as exc:
            raise FusionError("EXPORT_FAILED", str(exc)) from exc
        finally:
            # HeadlessBackend.call drains/closes its worker on timeout or cancellation.
            if owned:
                with suppress(OSError):
                    staged.unlink(missing_ok=True)

    async def export_render_target(self, selected, event_id, target, output_path, *, compute_hash=False):
        in_process = self._headless_supports_prop(selected, "export_render_target", "outputDir")
        if not in_process:
            require(self.config.cli_path.is_file(), "BACKEND_UNAVAILABLE", "Headless CLI not found")
        directory = self.export_path("rt", "", output_path, directory=True)
        try:
            directory.mkdir()
        except FileExistsError as exc:
            raise FusionError("OUTPUT_EXISTS", f"Output already exists: {directory}") from exc
        created = directory.stat()
        try:
            if in_process:
                await selected.call("export_render_target", {
                    "eventId": event_id, "index": target, "outputDir": str(directory)})
            else:
                await self._legacy_rt(directory, event_id, target)
            file = directory / f"rt_{event_id}_{target}.png"
            require(file.is_file() and not file.is_symlink(), "EXPORT_FAILED", "Missing render target PNG")
            size, sha = await _measure(file, compute_hash)
            require(size > 0, "EXPORT_FAILED", "Empty render target PNG")
            return {
                "files": [{"path": str(file), "byte_count": size, "sha256": sha}],
                "transport": "headless_in_process" if in_process else "headless_cli_fallback",
                "note": ("Exported using the active headless replay session." if in_process else
                         "CLI reopens the capture. Timing includes replay startup."),
            }
        except BaseException as exc:
            with suppress(OSError):
                if os.path.samestat(created, directory.lstat()):
                    directory.rmdir()  # Never remove nonempty or pre-existing directories.
            if isinstance(exc, OSError):
                raise FusionError("EXPORT_FAILED", str(exc)) from exc
            raise

    async def _legacy_rt(self, directory, event_id, target):
        process = await asyncio.create_subprocess_exec(str(self.config.cli_path), self.session.path,
            "export-rt", str(target), "-o", str(directory), "-e", str(event_id),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, cwd=str(self.config.cli_path.parent))
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), self.config.timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            await process.wait()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise FusionError("EXPORT_TIMEOUT", "One-shot CLI export did not complete") from exc
        require(process.returncode == 0, "EXPORT_FAILED", stderr.decode("utf-8", "replace")[-4000:])

    async def release_headless_after_call(self):
        selected = self.backends["headless"]
        if not selected.on_demand:
            return
        session = self.session
        resumable = (session is not None and session.backend == "headless"
                     and session.epoch == selected.epoch and (selected.alive or selected.suspended))
        started = selected.start_count
        await selected.close()
        if started != self._headless_idle_start_count:
            self._headless_idle_start_count = started
            self._idle_since = time.monotonic()
        if resumable and self.session is session:
            selected.suspended = True
            session.epoch = selected.epoch

    def _note_epoch(self, name, value):
        if name == "batch_query":
            for item in value["items"]:
                if item["ok"]:
                    self._note_epoch(item["tool"], item["data"])
        elif name in P3_FEATURES or name in {"get_bindings", "get_capture_status", "call_backend_tool", "export_textures"}:
            inner = value.get("result", value) if name == "get_bindings" else value
            if name == "get_capture_status":
                inner = value.get("capture", {})
            data = inner.get("data") if isinstance(inner, dict) else None
            if isinstance(data, dict) and "replay_epoch" in data:
                self.replay_epoch = data["replay_epoch"]

    async def execute(self, name, arguments, *, session_verified=False, retain=False):
        async with self.lock:
            started = time.perf_counter()
            try:
                if name != "open_capture" and self.session and self.session.backend == "gui":
                    self.backends["gui"]._expected_capture_path = self.session.path
                else:
                    self.backends["gui"]._expected_capture_path = None
                self._session_verified = session_verified
                if retain:
                    arguments = dict(arguments, view="full")
                    arguments.pop("fields", None)
                value = await self.dispatch(name, arguments)
                if self.session and self.session.backend == "gui":
                    self._note_epoch(name, value)
                await self.release_headless_after_call()
                bound_started = time.perf_counter()
                bounded, meta = (value, {}) if retain else self.artifacts.bound_result(value)
                if os.environ.get("RENDERDOC_FUSION_PROFILE") == "1":
                    now = time.perf_counter()
                    bound_ms = (now - bound_started) * 1000
                    total = (now - started) * 1000
                    meta["timings_ms"] = {"dispatch_ms": total - bound_ms, "bound_ms": bound_ms, "total_ms": total}
                if self.session and self.session.backend == "headless":
                    meta["headless_runtime"] = {"mode": "on_demand" if self.backends["headless"].on_demand else "persistent",
                        "state": "running" if self.backends["headless"].alive else "idle",
                        "engine_running": self.backends["headless"].alive,
                        "idle_remaining_seconds": self.headless_idle_remaining()}
                return {"ok": True, "backend": self.session.backend if self.session else None,
                    "session_id": self.session.id if self.session else None, "data": bounded, "meta": meta}
            except BackendTransportError:
                self.session = None
                await self.release_headless_after_call()
                raise
            except Exception:
                await self.release_headless_after_call()
                raise
            except asyncio.CancelledError:
                self.session = None
                await asyncio.shield(self.backends["headless"].close())
                raise
            finally:
                self._session_verified = False
                self.backends["gui"]._expected_capture_path = None
                # Arm a fresh idle period after a backend is released or lost;
                # status/catalog calls alone never extend an existing deadline.
                self.idle_remaining()

    async def close(self):
        await self.backends["headless"].close()
        await self.backends["gui"].close()
