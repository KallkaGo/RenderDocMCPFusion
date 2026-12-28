from contextlib import asynccontextmanager
import json
import logging
import sys

import anyio

from mcp.server.lowlevel import Server
from mcp.types import CallToolResult, TextContent, Tool

from .artifacts import json_safe
from .config import Config
from .errors import FusionError
from .gui import EID, EXPORT_EID, STAGE, field, schema
from .shared_router import SharedRouter
from . import __version__
from .extended_api import COMPUTE_HASH, PUBLIC_EXTRA_SPECS, RETAIN, VIEW


EVENT = {"event_id": EID}
DEST = {"output_path": field("string", description="Fresh output path. Existing files are never overwritten. Default: Fusion artifacts directory.")}
FILE_DEST = {**DEST, "compute_hash": COMPUTE_HASH}
RESOURCE = {"event_id": EXPORT_EID, "resource_id": field("string", pattern=r"^(ResourceId::)?[0-9]+$", description="Exact resource ID from this session, supplied as a string.")}
TEXTURE_FORMAT = field("string", enum=["PNG", "HDR", "DDS"])
TEXTURE_FILE = schema({
    "resource_id": RESOURCE["resource_id"], "format": field("string", enum=["PNG", "HDR", "DDS", "TGA"]),
    "output_path": field("string", minLength=1, description="Fresh absolute file path with matching extension."),
}, ["resource_id", "format", "output_path"])
TEXTURE_ITEM = {"oneOf": [TEXTURE_FILE, schema({
    "resource_id": RESOURCE["resource_id"], "format": field("string", enum=["TGA"]),
    "preview_id": field("string", pattern="^[0-9a-f]{32}$", description="One-use local preview pipe ID, not a path."),
}, ["resource_id", "format", "preview_id"])]}
SPECS = [
    ("get_backend_status", "Discover available GUI windows, headless runtime, capability limits, and the pinned capture session.", schema()),
    ("open_capture", "Open .rdc and pin the backend/capture. For continuous analysis always keep headless_mode='persistent'; large captures must never downgrade to on_demand. auto reuses this MCP's private GUI or starts one when RenderDoc is installed, otherwise uses headless. External manual GUI windows require an explicit window_id. gui also starts its bridge automatically: no shell command or manual extension setup is needed. GUI launch/query failures never switch backend.", schema({"capture_path": field("string"), "backend": field("string", enum=["auto", "headless", "gui"], default="auto"), "window_id": field("string"), "headless_mode": field("string", enum=["on_demand", "persistent"], default="on_demand", description="Use persistent for continuous analysis and large files.")}, ["capture_path"])),
    ("get_capture_status", "Verify that the backend still holds this session's capture.", schema()),
    ("list_draws", "List capture draw/action events with bounded results. Inspect returned event kinds. Headless v0.3.0 names may be empty; event IDs are authoritative.", schema({"filter": field("string"), "limit": field("integer", minimum=1, maximum=10000, default=100), "action_types": field("array", items=field("string", enum=["Draw", "Dispatch", "Clear", "Copy", "Marker", "All"]), minItems=1, maxItems=6, uniqueItems=True), "after_event_id": field("integer", minimum=0), "eid_min": EID, "eid_max": EID})),
    ("get_pipeline_state", "Pipeline at an explicit event. GUI includes D3D12 fixed-function state; bundled headless returns a limited pipeline summary.", schema(EVENT, ["event_id"])),
    ("get_shader_info", "Read shader reflection, disassembly, source or source-with-disassembly fallback (code). GUI text is paginated with offset/max_lines. Headless supports reflect/disasm only.", schema({**EVENT, "stage": STAGE, "mode": field("string", enum=["reflect", "disasm", "source", "code"], default="reflect"), "offset": field("integer", minimum=0), "max_lines": field("integer", minimum=1, maximum=10000), "file_index": field("integer", minimum=0)}, ["event_id"])),
    ("read_result", "Read saved evidence from this handle without replay. Select modules captured with retain=true.",
     schema({"result_ref": field("string", minLength=1), "fields": VIEW["fields"],
             "offset": field("integer", minimum=0), "limit": field("integer", minimum=1, maximum=256)},
            ["result_ref", "fields"])),
    ("get_bindings", "Return actual GUI bound resources or explicitly labeled headless declarations. Never infer missing texture IDs.", schema({**EVENT, **VIEW, "retain": RETAIN,
        "texture_stages": field("string", enum=["auto", "all"], description=(
            "GUI only: include stage_textures in the same replay. auto reads bound PS/CS, or all bound stages "
            "when inputs/UAVs are truncated. Older bridges may omit stage_textures; use get_bound_textures then."))}, ["event_id"])),
    ("get_cbuffer_data", "Read actual constant-buffer values, binding ID and offset through GUI. Bundled headless v0.3.0 reports unsupported.", schema({**EVENT, "stage": STAGE, "slot": field("integer", minimum=0)}, ["event_id"])),
    ("export_buffer", "Export exact raw buffer bytes at an explicit event to a fresh file (supported on GUI and in-process Headless).", schema({**RESOURCE, **FILE_DEST, "offset": field("integer", minimum=0, maximum=2**64 - 1), "length": field("integer", minimum=0, maximum=2**64 - 1, description="0 means remaining bytes")}, ["event_id", "resource_id"])),
    ("export_texture", "Export a fresh image at an explicit event on GUI or in-process Headless. DDS defaults to all mips and array slices. PNG/HDR use mip and slice 0.", schema({**RESOURCE, **DEST, "compute_hash": field("boolean", default=False, description="Headless only: return SHA-256 instead of null. GUI image export is unchanged."), "format": TEXTURE_FORMAT}, ["event_id", "resource_id"])),
    ("export_textures", "GUI export_textures_v1: export 1–8 textures at one event. Files require distinct new paths. TGA (mip 0, slice 0, alpha preserved) requires export_textures_tga_v1. With export_textures_memory_v1 use preview_id instead of output_path for a TGA stream. Other formats use export_texture settings.",
     schema({"event_id": EXPORT_EID, "items": field("array", items=TEXTURE_ITEM, minItems=1, maxItems=8)}, ["event_id", "items"])),
    ("export_mesh", "Export post-transform GPU mesh data. GUI writes raw buffers/metadata to a fresh directory; headless writes OBJ positions/triangles. This does not recover the original rigged model.", schema({**EVENT, **DEST, "compute_hash": field("boolean", default=False, description="GUI only: include each Post-VS buffer's SHA-256 in manifest.json instead of null.")}, ["event_id"])),
    ("export_render_target", "Headless: export RT PNG in-process using the active replay session (only legacy binaries reopen via CLI).", schema({"event_id": EXPORT_EID, **FILE_DEST, "target": field("integer", minimum=0, maximum=7, default=0)}, ["event_id"])),
    ("list_backend_tools", "List permitted native operations with exact schemas. Does not change the selected capture/backend. backend may inspect a catalog before opening.", schema({"backend": field("string", enum=["gui", "headless"])})),
    ("call_backend_tool", "Call an allowed native tool in the current pinned session. Query list_backend_tools first. Pass event IDs explicitly. Lifecycle changes and unsafe default exports are blocked.", schema({"tool_name": field("string"), "arguments": field("object")}, ["tool_name"])),
    ("batch_query", "Run up to 64 read-only capture queries in one MCP call. Reduces LLM turn overhead; on GUI uses a single bridge TCP round-trip.", schema({"queries": field("array", items=schema({"tool": field("string"), "arguments": field("object")}, ["tool"]), minItems=1, maxItems=64), "stop_on_error": field("boolean", default=False)}, ["queries"])),
]
SPECS.extend(PUBLIC_EXTRA_SPECS)


# Every capture operation requires an explicit caller-bound handle.
for _index, (_name, _description, _spec) in enumerate(SPECS):
    if _name == "open_capture":
        _description = (
            "Open an RDC and return capture_id. auto/gui automatically launches RenderDoc and "
            "loads its bridge without installing or enabling an extension. Existing pooled RDCs and "
            "matching live windows from earlier Hubs are reused. Explicit window_id selects an existing bridge. GUI failures never switch "
            "backend. Pass capture_id to all subsequent analysis calls.")
        _spec["properties"]["recover_window"] = dict(schema({
            "window_id": field("string", minLength=1),
            "pid": field("integer", minimum=1, maximum=0xFFFFFFFF),
            "creation_time": field("string", pattern="^[1-9][0-9]{0,19}$"),
        }, ["window_id", "pid", "creation_time"]), description=(
            "GUI only: pass the last open_capture meta.gui_window instead of window_id. "
            "Reattach without switching files. Only a confirmed process exit allows another window."))
        _spec["properties"]["headless_mode"]["default"] = "persistent"
        _spec["properties"]["headless_mode"]["description"] = (
            "persistent retains replay until 300 idle seconds, explicit release, or shared service shutdown. "
            "on_demand explicitly releases replay after each call. The shared MCP service remains running.")
    else:
        _spec["properties"]["capture_id"] = field("string", minLength=1,
            description="Handle returned to this connection by open_capture.")
        if _name != "get_backend_status":
            _spec["required"].append("capture_id")
        if _name == "get_backend_status":
            _description = "Inspect the shared service or a caller-owned capture without starting replay."
        elif _name == "list_backend_tools":
            _description = "List the allowed native tools and exact schemas for capture_id."
    SPECS[_index] = (_name, _description, _spec)
SPECS.extend([
    ("list_captures", "List local RDC files in an explicit directory without opening replay. Does not recurse into subdirectories.",
     schema({"directory": field("string", minLength=1), "offset": field("integer", minimum=0), "limit": field("integer", minimum=1, maximum=1000, default=100)}, ["directory"])),
    ("list_instances", "List pooled RDC backends and recoverable GUI windows without starting replay.", schema()),
    ("release_capture", "Release this connection's capture handle. Other clients remain connected. "
     "GUI windows remain open; headless replay may stop when the last handle is released.",
     schema({"capture_id": field("string", minLength=1)}, ["capture_id"])),
])


def create_server(config=None, *, router=None, manage_lifespan=True):
    router = router if router is not None else SharedRouter(config or Config.from_environment())

    @asynccontextmanager
    async def lifespan(_server):
        try:
            yield router
        finally:
            if manage_lifespan:
                with anyio.CancelScope(shield=True):
                    await router.close()

    server = Server("RDC MCP", version=__version__, lifespan=lifespan,
        instructions="One shared local service routes explicit capture_id handles. Each connection "
        "must open its own handle. No implicit current capture exists. GUI opens automatically; "
        "no manual extension enablement is needed. Queries require explicit event IDs. "
        "Headless replay expires after 300 idle seconds. The Hub monitors connector processes. "
        "It begins shutdown 60 seconds after the last connector disconnects or exits. "
        "Reconnecting during that grace period keeps the service alive. "
        "Reopen explicitly after a capture handle expires or the service restarts.")

    @server.list_tools()
    async def list_tools():
        return [Tool(name=name, description=description, inputSchema=spec) for name, description, spec in SPECS]

    @server.call_tool()
    async def call_tool(name, arguments):
        try:
            response = await router.execute(name, arguments or {})
        except FusionError as exc:
            response = {"ok": False, "error": {"code": exc.code, "message": str(exc),
                "details": json_safe(exc.details)}, "capture_id": (arguments or {}).get("capture_id")}
        except Exception:
            logging.exception("Unhandled Fusion operation %s", name)
            response = {"ok": False, "error": {"code": "INTERNAL_ERROR",
                "message": "Operation failed; see the shared service log"}}
        return CallToolResult(content=[TextContent(type="text", text=json.dumps(response, ensure_ascii=False, separators=(",", ":"), allow_nan=False))],
            structuredContent=response, isError=not response["ok"])

    return server


def main():
    from .relay import main as relay_main
    relay_main()


if __name__ == "__main__":
    main()
