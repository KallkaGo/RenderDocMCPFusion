"""Shared base helpers for live bridge services."""

import sys
import os

def _rid_key(value):
    text = str(value)
    return text.split("::", 1)[-1] if text.startswith("ResourceId::") else text


class ReplayFatalBridgeError(RuntimeError):
    """Native replay became unusable during a request."""

class BridgeService:
    def __init__(self, ctx):
        self.ctx = ctx
        self._capture_cache = {"action_index": {}, "valid_eids": set(), "marker_paths": {},
                              "parent_marker": {}, "root_marker": {}, "disasm_cache": {},
                              "resource_names": {}, "textures": [], "textures_by_rid": {},
                              "buffers": [], "buffers_by_rid": {}}
        self._resources_ready = False
        self._last_replay_eid = None
        self._replay_dirty = True
        self._cached_capture_key = None
        self._fatal_callback = None

    def _ensure_capture_cache(self):
        key = self._capture_key()
        if key != self._cached_capture_key:
            self.invalidate_capture_cache()
            self._cached_capture_key = key
        return self._capture_cache

    def _capture_key(self):
        try:
            path = self.ctx.GetCaptureFilename()
            st = os.stat(path)
            return (path, st.st_mtime_ns, st.st_size)
        except (AttributeError, OSError):
            return None

    def invalidate_capture_cache(self):
        for key, value in self._capture_cache.items():
            if hasattr(value, "clear"):
                value.clear()
        self._resources_ready = False
        self._replay_dirty = True
        self._last_replay_eid = None

    def _get_action_index(self):
        self._ensure_capture_cache()
        index = self._capture_cache.get("action_index")
        if index:
            return index
        by_eid, valid, paths = {}, set(), {}
        def walk(actions, markers=()):
            for action in actions or ():
                eid = int(getattr(action, "eventId", 0) or 0)
                if eid:
                    by_eid[eid] = action; valid.add(eid)
                    paths[eid] = markers
                for item in getattr(action, "events", ()) or ():
                    ceid = int(getattr(item, "eventId", 0) or 0)
                    if ceid: valid.add(ceid)
                children = getattr(action, "children", ()) or ()
                for child in children:
                    walk((child,), markers + ((action,) if len(children) > 0 else ()))
        try: walk(self.ctx.CurRootActions())
        except Exception: pass
        index = {"by_eid": by_eid, "valid_eids": valid, "marker_path": paths}
        self._capture_cache["action_index"] = index
        return index

    def _get_resource_cache(self, controller=None):
        self._ensure_capture_cache()
        cache = self._capture_cache
        if self._resources_ready: return cache
        try:
            resources = controller.GetResources() if controller is not None else []
        except Exception: resources = []
        for resource in resources or ():
            rid = str(getattr(resource, "resourceId", "")); name = str(getattr(resource, "name", ""))
            if rid: cache["resource_names"][rid] = name
        if controller is not None:
            cache["textures"] = list(controller.GetTextures() or ())
            cache["textures_by_rid"] = {_rid_key(getattr(x, "resourceId", "")): x for x in cache["textures"]}
            cache["buffers"] = list(controller.GetBuffers() or ())
            cache["buffers_by_rid"] = {_rid_key(getattr(x, "resourceId", "")): x for x in cache["buffers"]}
            self._resources_ready = True
        return cache

    def _replay_invoke(self, fn):
        """Run one UI replay invocation and surface native replay failures."""
        result = [None]; failure = [None]
        def invoke(controller):
            try:
                from .analysis import replay_failure
                failure[0] = replay_failure(controller)
                if failure[0] is not None:
                    return
            except Exception:
                pass
            result[0] = fn(controller)
            try:
                from .analysis import replay_failure
                failure[0] = replay_failure(controller)
            except Exception:
                pass
        self.ctx.Replay().BlockInvoke(invoke)
        if failure[0] is not None:
            self._replay_dirty = True
            if callable(self._fatal_callback): self._fatal_callback(failure[0])
            raise ReplayFatalBridgeError(failure[0])
        return result[0]

    def _set_frame_event(self, controller, eid, force=False):
        if not force and not self._replay_dirty and self._last_replay_eid == eid:
            return False
        try:
            controller.SetFrameEvent(eid, bool(force or self._replay_dirty))
        except Exception:
            self._replay_dirty = True
            raise
        self._last_replay_eid = eid
        self._replay_dirty = False
        return True

    @staticmethod
    def _no_capture():
        return {
            "ok": False,
            "mode": "summary",
            "data": None,
            "err": {"code": "capture_not_loaded", "msg": "No capture loaded"},
            "meta": {"cap": None, "truncated": False},
        }

    @staticmethod
    def _warn_swallow(context, exc):
        print("[renderdoc-mcp-bridge] warn {}: {}".format(context, exc), file=sys.stderr)
