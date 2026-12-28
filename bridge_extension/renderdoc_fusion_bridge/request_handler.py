"""Request routing for the qrenderdoc bridge extension."""

import os
import time

from .observe import CaptureStatusService, ObserveService
from .domains.camera import ReplayCameraService
from .domains.analysis import replay_failure
from .domains.export import BATCH_TEXTURE_FORMATS
from .domains.pixel_probe import FEATURES as ANALYSIS_FEATURES


FEATURES = ANALYSIS_FEATURES + ["export_textures_v1"]
if "TGA" in BATCH_TEXTURE_FORMATS:
    FEATURES.append("save_tga_v1")
    if os.name == "nt":
        FEATURES.append("save_tga_pipe_v1")


class RequestHandler:
    """Routes bridge requests to compact extension services."""

    _BATCH_ALLOWED_METHODS = frozenset((
        "get_capture_status", "find_events", "list_passes", "get_frame_packet", "get_pass_packet", "get_draw_packet",
        "inspect_pipeline_state", "inspect_shader", "inspect_cbuffer_values", "read_buffer", "get_shader_disasm",
        "get_shader_source", "get_shader_code", "inspect_texture_usage", "get_textures", "get_buffers", "get_resources",
        "get_texture_info", "get_texture_data", "get_buffer_contents", "pick_pixel", "get_texture_minmax", "pixel_history",
        "get_post_vs_data", "get_debug_messages", "get_bound_textures", "analyze_lighting", "find_draws_by_shader",
        "find_draws_by_resource", "find_draws_by_texture", "debug_vulkan_bindings", "get_descriptor_access",
    ))

    def __init__(self, ctx):
        self._ctx = ctx
        capture_service = CaptureStatusService(ctx)
        observe_service = ObserveService(ctx)
        camera_service = ReplayCameraService(ctx)
        self._handlers = {
            "ping": lambda _params: {"status": "ok", "message": "pong"},
            "get_capture_status": self._capture_status,
            "probe_pixels": observe_service.probe_pixels,
            "diagnose_draw": observe_service.diagnose_draw,
            "get_descriptor_access": observe_service.get_descriptor_access,
            "get_replay_camera_state": camera_service.get_replay_camera_state,
            "configure_replay_camera": camera_service.configure_replay_camera,
            "reset_replay_camera": camera_service.reset_replay_camera,
            "configure_replay_camera_recipe": camera_service.configure_replay_camera_recipe,
            "apply_replay_camera_recipe": camera_service.apply_replay_camera_recipe,
            "open_capture": capture_service.open_capture,
            "close_capture": capture_service.close_capture,
            "find_latest_capture": capture_service.find_latest_capture,
            "load_latest_capture": capture_service.load_latest_capture,
            "wait_for_new_capture": capture_service.wait_for_new_capture,
            "find_events": observe_service.run,
            "batch": self._handle_batch,
            "list_passes": observe_service.list_passes,
            "get_frame_packet": observe_service.get_frame_packet,
            "get_pass_packet": observe_service.get_pass_packet,
            "get_draw_packet": observe_service.get_draw_packet,
            "debug_resource_ctx": observe_service.debug_resource_ctx,
            "debug_resource_info": observe_service.debug_resource_info,
            "debug_save_texture": observe_service.debug_save_texture,
            "export_textures": observe_service.export_textures,
            "export_buffer": observe_service.export_buffer,
            "export_texture_raw": observe_service.export_texture_raw,
            "save_event_output_texture": observe_service.save_event_output_texture,
            "debug_save_overlay": observe_service.debug_save_overlay,
            "inspect_pipeline_state": observe_service.inspect_pipeline_state,
            "inspect_shader": observe_service.inspect_shader,
            "get_target_shader_encodings": observe_service.get_target_shader_encodings,
            "apply_shader_edit": observe_service.apply_shader_edit,
            "revert_shader_edit": observe_service.revert_shader_edit,
            "export_shader_raw_bytes": observe_service.export_shader_raw_bytes,
            "inspect_cbuffer_values": observe_service.inspect_cbuffer_values,
            "read_buffer": observe_service.read_buffer,
            "get_shader_disasm": observe_service.get_shader_disasm,
            "get_shader_source": observe_service.get_shader_source,
            "get_shader_code": observe_service.get_shader_code,
            "inspect_texture_usage": observe_service.inspect_texture_usage,
            "inspect_mesh": observe_service.inspect_mesh,
            "export_mesh": observe_service.export_mesh,
            "export_postvs": observe_service.export_postvs,
            "export_capture_inventory": observe_service.export_capture_inventory,
            "export_pixel_history": observe_service.export_pixel_history,
            "export_shader_debug_trace": observe_service.export_shader_debug_trace,
        }
        for method in (
            "get_textures", "get_buffers", "get_resources", "get_texture_info",
            "get_texture_data", "get_buffer_contents", "pick_pixel", "get_texture_minmax",
            "pixel_history", "debug_pixel", "debug_vertex", "get_post_vs_data",
            "get_debug_messages", "get_bound_textures", "analyze_lighting",
            "identify_drawcalls", "enumerate_counters", "fetch_counters", "get_action_timings",
            "find_draws_by_shader", "search_shaders", "find_draws_by_resource", "find_draws_by_texture",
            "debug_vulkan_bindings", "export_drawcall", "export_to_unity",
        ):
            self._handlers[method] = getattr(observe_service, method)
        self._capture_service = capture_service
        self._observe_service = observe_service
        self._fatal_replay = None
        observe_service._fatal_callback = self._record_fatal_replay
        capture_service._fatal_callback = self._record_fatal_replay

    def _capture_status(self, params):
        status = self._capture_service.run(params)
        data = status.get("data")
        if data and data.get("loaded"):
            self._observe_service._ensure_capture_cache()
            data.update(features=FEATURES, replay_epoch=self._observe_service._replay_epoch)
        return status

    def _record_fatal_replay(self, message):
        self._observe_service.invalidate_capture_cache()
        self._fatal_replay = {"ok": False, "mode": "summary", "data": None,
            "err": {"code": "replay_fatal_error", "msg": str(message)},
            "meta": {"cap": "invalid", "truncated": False}}

    @staticmethod
    def _batch_error(code, msg):
        return {"ok": False, "mode": "summary", "data": None,
                "err": {"code": code, "msg": msg},
                "meta": {"cap": "active", "truncated": False}}

    def _handle_batch(self, params, expected_capture_path=None):
        calls = params.get("calls") if isinstance(params, dict) else None
        if not isinstance(calls, list) or not calls or len(calls) > 64:
            return self._batch_error("invalid_params", "calls must be a non-empty list of at most 64 items")
        stop_on_error = bool(params.get("stop_on_error", False))
        timeout_raw = params.get("timeout_seconds")
        deadline = None
        if timeout_raw is not None:
            try:
                timeout_val = float(timeout_raw)
                if timeout_val > 0:
                    deadline = time.monotonic() + timeout_val
            except (TypeError, ValueError):
                return self._batch_error("invalid_params", "timeout_seconds must be a positive number")
        for call in calls:
            if not isinstance(call, dict) or call.get("method") not in self._BATCH_ALLOWED_METHODS or not isinstance(call.get("params"), dict):
                return self._batch_error("invalid_params", "each call must contain an allowed method and dict params")

        items = []
        stopped_early = False
        for idx, call in enumerate(calls):
            if deadline is not None and time.monotonic() >= deadline:
                return self._batch_error("batch_timeout", "batch exceeded timeout budget at index {}".format(idx))
            if expected_capture_path:
                actual = self._ctx.GetCaptureFilename() if self._ctx.IsCaptureLoaded() else None
                if not actual or not self._capture_service._same_path(actual, expected_capture_path):
                    return {"ok": False, "mode": "summary", "data": None,
                            "err": {"code": "capture_changed", "msg": "The GUI changed capture; open the intended capture again"},
                            "meta": {"cap": "invalid", "truncated": False}}
            if self._fatal_replay is not None:
                return self._fatal_replay
            sub_method = call["method"]
            try:
                res = self._handlers[sub_method](call["params"])
                if (res.get("err") or {}).get("code") == "replay_fatal_error":
                    self._fatal_replay = res
                    return res
                ok = bool(res.get("ok", True))
            except Exception as exc:
                if exc.__class__.__name__ == "ReplayFatalBridgeError":
                    if self._fatal_replay is None:
                        self._record_fatal_replay(exc)
                    return self._fatal_replay
                res = self._batch_error("request_failed", str(exc))
                ok = False
            items.append({"index": idx, "method": sub_method, "ok": ok, "result": res})
            if stop_on_error and not ok:
                stopped_early = True
                break
        succeeded = sum(1 for item in items if item["ok"])
        return {"ok": True, "mode": "summary", "data": {"items": items, "count": len(items),
                "succeeded": succeeded, "failed": len(items) - succeeded, "stopped_early": stopped_early},
                "err": None, "meta": {"cap": "active", "truncated": False}}

    def _replay_failure(self):
        if self._fatal_replay is not None:
            return self._fatal_replay
        if not self._ctx.IsCaptureLoaded():
            return None
        failure = [None]
        def check(controller):
            failure[0] = replay_failure(controller)
        self._ctx.Replay().BlockInvoke(check)
        if failure[0] is None:
            return None
        self._fatal_replay = {"ok": False, "mode": "summary", "data": None,
                "err": {"code": "replay_fatal_error", "msg": failure[0]},
                "meta": {"cap": "invalid", "truncated": False}}
        return self._fatal_replay

    def describe_instance(self):
        """Return lightweight metadata for bridge discovery."""
        try:
            loaded = bool(self._ctx.IsCaptureLoaded())
            path = self._ctx.GetCaptureFilename() if loaded else None
            return {
                "loaded": loaded,
                "capture_path": path,
                "api": (str(self._ctx.APIProps().pipelineType) if loaded else None),
            }
        except Exception as exc:
            return {
                "loaded": False,
                "status_error": str(exc),
            }

    def handle(self, request):
        request_id = request.get("id")
        method = request.get("method")
        params = request.get("params", {})

        expected = request.get("expected_capture_path")
        recovery = method in {"ping", "open_capture", "close_capture", "load_latest_capture", "wait_for_new_capture"}
        if expected and not recovery:
            actual = self._ctx.GetCaptureFilename() if self._ctx.IsCaptureLoaded() else None
            if not actual or not self._capture_service._same_path(actual, expected):
                return {"id": request_id, "result": {"ok": False, "mode": "summary", "data": None,
                    "err": {"code": "capture_changed", "msg": "The GUI changed capture; open the intended capture again"},
                    "meta": {"cap": "invalid", "truncated": False}}}

        if method not in self._handlers:
            return {
                "id": request_id,
                "error": {
                    "code": "method_not_found",
                    "message": "Unknown method: {}".format(method),
                },
            }

        try:
            # A fatal native error can leave a loaded capture backed by a dummy
            # driver. Its empty arrays are not valid analysis results.
            failure = None if recovery else self._fatal_replay
            if failure is not None:
                return {"id": request_id, "result": failure}
            if not hasattr(self._ctx, "ResourceNameCacheID"):
                # Old frontends cannot signal same-path reload or GUI replacements.
                self._observe_service.invalidate_capture_cache()
            if method == "batch":
                result = self._handle_batch(params, expected_capture_path=expected)
            else:
                result = self._handlers[method](params)
            if method in {"open_capture", "close_capture", "load_latest_capture", "wait_for_new_capture"}:
                self._fatal_replay = None
                self._observe_service.invalidate_capture_cache()
                self._capture_service.invalidate_capture_cache()
            if (result.get("err") or {}).get("code") == "replay_fatal_error":
                self._observe_service.invalidate_capture_cache()
                self._fatal_replay = result
            return {"id": request_id, "result": result}
        except Exception as exc:
            if exc.__class__.__name__ == "ReplayFatalBridgeError":
                return {"id": request_id, "result": self._fatal_replay}
            return {
                "id": request_id,
                "error": {
                    "code": "request_failed",
                    "message": str(exc),
                },
            }
