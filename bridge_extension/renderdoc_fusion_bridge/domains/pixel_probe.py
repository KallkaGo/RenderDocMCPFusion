"""Bounded, per-replay pixel evidence. Keep fragment order, including repeated EIDs."""
from math import isclose
import time

from .analysis import _ReplayFatalError
from .pixel_history_index import HistoryWindow
from .query_api import _integer, _json, _page
from .result_views import component, project, validate_view


FEATURES = ["probe_pixels_v1", "draw_diagnostics_v1", "descriptor_access_v1", "views_v1"]


def observation_conflicts(sample, rows, fmt, cast):
    layout, _, kind = fmt.partition("_")
    if (not rows or "pick_pixel" not in sample or cast != "Typeless" or not layout.startswith(("R", "B"))
            or kind not in {"UNORM", "SNORM", "FLOAT", "UINT", "SINT"}):
        return []
    picked = {"col": sample.get("pick_pixel", {}).get("value")}
    conflicts = []
    for key in "RGBA":
        if key not in layout:
            continue
        a = component(picked, key, fmt)
        b = component(rows[-1].get("postMod"), key, fmt)
        if a is not None and b is not None and a != b and (
                kind in {"UINT", "SINT"} or not isclose(a, b, rel_tol=1e-5, abs_tol=1e-7)):
            conflicts.append(key)
    return conflicts


def check_points(points, offsets=False):
    if not isinstance(points, list) or not 1 <= len(points) <= 8:
        raise ValueError("Expected 1 to 8 points")
    keys = {"x", "y", "offset"} if offsets else {"x", "y"}
    for point in points:
        if not isinstance(point, dict) or set(point) - keys:
            raise ValueError("Unexpected point fields")
        for name in ("x", "y", "offset"):
            if type(point.get(name, 0)) is not int:
                raise ValueError("Invalid point coordinate or offset")
            _integer(point, name, 0 if name == "offset" else None)


class PixelProbeMixin:
    def _p3_execute(self, params, collect, name):
        # Validate before crossing the replay boundary. Some SWIG builds do not
        # propagate exceptions raised inside BlockInvoke back to Python.
        if not self.ctx.IsCaptureLoaded():
            return self._no_capture()
        try:
            validate_view(name, params)
            if "points" in params or name == "probe_pixels":
                check_points(params.get("points"), name == "probe_pixels")
            if "rid" in params:
                rid = str(params["rid"]).split("ResourceId::")[-1]
                if not rid.isdigit() or int(rid) == 0:
                    raise ValueError("A non-null resource is required")
            _integer(params, "eid", minimum=1)
        except (ValueError, TypeError) as exc:
            return self._analysis_envelope(code="invalid_params", message=str(exc))

        self._ensure_capture_cache()
        epoch = self._replay_epoch
        if "expected_epoch" in params and (not epoch or epoch != params["expected_epoch"]):
            return self._analysis_envelope(code="STALE_EVIDENCE", message="Restart from the first page")
        before = self._replay_seeks

        def run(controller):
            try:
                self._query_eid(controller, params)
                data = collect(controller)
                data.update(schema_version=1, replay_epoch=epoch)
                data.setdefault("event_id", params["eid"])
                data.setdefault("errors", [])
                data.setdefault("missing", [])
                data.setdefault("complete", not (data["errors"] or data["missing"]))
                return self._analysis_envelope(data)
            except _ReplayFatalError:
                raise
            except (ValueError, TypeError, KeyError) as exc:
                code = "TARGET_MISMATCH" if str(exc).startswith("TARGET_MISMATCH") else "invalid_params"
                return self._analysis_envelope(code=code, message=str(exc))
            except Exception as exc:
                return self._analysis_envelope(code="replay_error", message=str(exc))

        result = self._analysis_execute(run, restore=lambda: self._replay_seeks != before)
        if not result.get("ok") or (self._replay_dirty and self._replay_seeks != before):
            self._capture_cache["pixel_history"].clear()
            if result and not result.get("ok"):
                return result
            return self._analysis_envelope(code="replay_error", message="Replay did not finish or restore")
        self._ensure_capture_cache()
        if epoch != self._replay_epoch:
            return self._analysis_envelope(code="STALE_EVIDENCE", message="Capture changed during query")
        data = result["data"]
        result["meta"].update(replay_seeks=self._replay_seeks - before,
                              restore_seeks=int(self._replay_seeks != before and hasattr(self.ctx, "CurEvent")))
        result["data"] = project(name, data, params)
        return result

    def probe_pixels(self, params):
        return self._p3_execute(params, lambda controller: self._p3_pixels(controller, params), "probe_pixels")

    def _pixel_rows(self, controller, texture, sub, cast, eid, x, y, stats, prepare=None, window=None):
        key = (eid, str(texture.resourceId), sub.mip, sub.slice, sub.sample, str(cast), x, y)
        index = self._capture_cache["pixel_history"]
        if self._replay_epoch:
            cached = index.get(key, window)
            if cached is not None:
                stats["history_hits"] += 1
                return cached
        if prepare:
            prepare()
        stats["history_calls"] += 1
        history = controller.PixelHistory(texture.resourceId, x, y, sub, cast)
        self._analysis_check_fatal(controller)
        items = (_json(item) for item in history if int(item.eventId) <= eid)
        if window is None:
            # Draw diagnostics need every fragment, not just the returned page.
            items = list(items)
            del history
            if not self._replay_epoch:
                return items
        stored = index.put(key if self._replay_epoch else None, items, window)
        if self._replay_epoch and not stored:
            stats["uncached"] += 1
        return items if window is None else window

    def _p3_pixels(self, controller, params, *, full_history=False, positioned=False):
        points = params["points"]
        check_points(points, not full_history)
        include = params.get("include", ["pick", "history"])
        if (not isinstance(include, list) or not include or len(include) != len(set(include))
                or set(include) - {"pick", "history"}):
            raise ValueError("include must select pick and/or history")
        limit = _integer(params, "limit", 100, 1000, 1)
        if "history" in include and limit * len(points) > 2000:
            raise ValueError("At most 2000 history rows per request")
        if any(p.get("offset") for p in points) and not params.get("expected_epoch"):
            raise ValueError("History continuation requires expected_epoch")
        eid = self._query_eid(controller, params)
        texture = self._query_resource(controller, params, "texture")
        if texture.msSamp > 1 and "sample" not in params:
            raise ValueError("Select an explicit MSAA sample")
        sub = self._query_subresource(params, texture)
        cast = self._query_cast(params)
        rid = str(texture.resourceId)
        width, height = max(1, texture.width >> sub.mip), max(1, texture.height >> sub.mip)
        stats = dict(pick_calls=0, history_calls=0, history_hits=0, uncached=0)
        pending, errors, unique = [], [], {}
        deadline = time.monotonic() + _integer(params, "budget_ms", 30000, 60000, 1) / 1000
        for point in points:
            x, y = point["x"], point["y"]
            unique[x, y] = {"x": x, "y": y}
            if not (0 <= x < width and 0 <= y < height):
                unique[x, y]["error"] = "OUTSIDE_TEXTURE"

        # Pick from the selected event before PixelHistory can run internal replays.
        def prepare():
            nonlocal positioned
            if not positioned:
                self._set_frame_event(controller, eid, force=True)
                self._analysis_check_fatal(controller)
                positioned = True

        def collect_history(x, y, row):
            # One native read per coordinate, even for nonadjacent continuation pages.
            offsets = {p.get("offset", 0) for p in points if (p["x"], p["y"]) == (x, y)}
            window = None if full_history else HistoryWindow(offsets, limit, "pick_pixel" in row)
            rows = self._pixel_rows(controller, texture, sub, cast, eid, x, y, stats, prepare, window)
            row["conflicts"] = observation_conflicts(
                row, rows, texture.format.Name(), params.get("type_cast", "Typeless"))
            if full_history:
                return {0: dict(items=rows, offset=0, count=len(rows), total=len(rows), next_offset=None)}
            pages = {}
            for offset in offsets:
                page, _ = _page(dict(offset=offset, limit=limit), rows, lambda item: item)
                page["count"] = len(page["items"])
                pages[offset] = page
            return pages

        for operation in ("pick", "history"):
            if operation not in include:
                continue
            for (x, y), row in unique.items():
                if "error" in row:
                    continue
                if time.monotonic() >= deadline:
                    row["error"] = "QUERY_BUDGET"
                    continue
                try:
                    if operation == "pick":
                        prepare()
                        stats["pick_calls"] += 1
                        value = controller.PickPixel(texture.resourceId, x, y, sub, cast)
                        self._analysis_check_fatal(controller)
                        row["pick_pixel"] = dict(x=x, y=y, rid=rid, value=_json(value))
                    else:
                        row["pages"] = collect_history(x, y, row)
                except _ReplayFatalError:
                    raise
                except Exception as exc:
                    self._analysis_check_fatal(controller)
                    positioned = False
                    row["pick_pixel_error" if operation == "pick" else "pixel_history_error"] = str(exc)

        samples, missing = [], []
        for index, point in enumerate(points):
            x, y = point["x"], point["y"]
            row = unique[x, y]
            sample = dict(index=index, **{k: v for k, v in row.items() if k != "pages"})
            for key in ("error", "pick_pixel_error", "pixel_history_error"):
                if key in sample:
                    errors.append(dict(scope=key, index=index, code=sample[key] if key == "error" else "READ_FAILED",
                                       message=sample[key]))
            if sample.get("error") == "QUERY_BUDGET":
                pending.append(index)
            if "pages" in row:
                if sample["conflicts"]:
                    missing.append(dict(scope="sample", index=index, code="VALUE_CONFLICT"))
                page = row["pages"][point.get("offset", 0)]
                sample["pixel_history"] = dict(page, x=x, y=y, rid=rid, complete=True)
            samples.append(sample)
        return dict(event_id=eid, rid=rid, format=texture.format.Name(), samples=samples,
                    subresource=dict(mip=sub.mip, slice_index=sub.slice, sample=sub.sample,
                                     type_cast=params.get("type_cast", "Typeless")),
                    errors=errors, missing=missing, complete=not (errors or missing), pending_indices=pending, stats=stats)
