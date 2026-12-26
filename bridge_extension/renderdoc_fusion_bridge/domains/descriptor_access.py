"""Event-level descriptor evidence. No current backend has verified dynamic provenance."""

_GROUPS = {
    "srv": ("GetReadOnlyResources", "readOnlyResources"),
    "uav": ("GetReadWriteResources", "readWriteResources"),
    "cbv": ("GetConstantBlocks", "constantBlocks"),
    "sampler": ("GetSamplers", "samplers"),
}
_SLOTS = ("set_or_space", "binding", "array_element")
_WINDOW = 4096


def _id(value):
    return None if str(value) in ("None", "", "0", "ResourceId::Null", "ResourceId::0") else str(value)


def _number(obj, name):
    value = getattr(obj, name, None)
    return int(value) if value is not None and 0 <= int(value) < 0xffffffff else None


def _describe(item, stage, category, declarations, api):
    access = getattr(item, "access", None)
    index = _number(access, "index")
    if index == 0xffff:  # DescriptorAccess.NoShaderBinding (uint16)
        index = None
    decl = declarations[index] if index is not None and index < len(declarations) else None
    loc = dict(stage=stage, category=category, reflection_index=index,
               set_or_space=_number(decl, "fixedBindSetOrSpace"), binding=_number(decl, "fixedBindNumber"),
               array_element=_number(access, "arrayElement"),
               descriptor_store=_id(getattr(access, "descriptorStore", None)),
               byte_offset=_number(access, "byteOffset"), byte_size=_number(access, "byteSize"))
    desc = getattr(item, "sampler" if category == "sampler" else "descriptor", None)
    rid = _id(getattr(desc, "object" if category == "sampler" else "resource", None))
    resource = dict(rid=rid, view=_id(getattr(desc, "view", None)),
                    first_mip=_number(desc, "firstMip"), num_mips=_number(desc, "numMips"),
                    first_slice=_number(desc, "firstSlice"), num_slices=_number(desc, "numSlices"))
    unresolved = []
    if access is None:
        unresolved.append("binding lacks DescriptorAccess")
    elif index is None:
        unresolved.append("no shader binding index; only native storage is known")
    elif decl is None:
        unresolved.append("reflection index not found")
    if not rid:
        unresolved.append("no resource id in descriptor")
    if getattr(access, "staticallyUnused", False):
        kind, reason = "static_unused", "DescriptorAccess.staticallyUnused"
    elif api == "D3D11" and decl is not None:
        kind, reason = "static_reflection", "D3D11 shader reflection"
    else:
        kind, reason = "unknown", "binding does not identify verified runtime feedback"
    return dict(location=loc, resource=resource, bound=True if rid else None,
                declared=True if decl is not None else None,
                declaration=dict(name=decl.name, array_size=getattr(decl, "bindArraySize", None))
                if decl is not None else None,
                evidence_kind=kind, accessed=None, scope="event", reason=reason,
                source="PipeState." + _GROUPS[category][0], unresolved=unresolved)


def _sort_key(row):
    loc = row["location"]
    # Python's stable sort preserves native order for ties.
    return tuple((loc[k] is None, loc[k]) for k in (
        "stage", "category", "reflection_index", "array_element", "descriptor_store", "byte_offset", "byte_size"))


def _scan(pipe, stages, api, params, errors):
    start = params.get("scan_offset", 0)
    stop = start + _WINDOW
    total = unresolved = 0
    rows = []
    for stage, enum in stages:
        if not _id(pipe.GetShader(enum)):
            continue
        try:
            reflection = pipe.GetShaderReflection(enum)
        except RuntimeError as exc:
            errors.append(dict(stage=stage, operation="GetShaderReflection", error=str(exc)))
            reflection = None
        for category, (getter, field) in _GROUPS.items():
            try:
                # Each UsedDescriptor already pairs its native access (including
                # array element and store range) with the exact descriptor.
                bindings = getattr(pipe, getter)(enum, False)
            except (AttributeError, RuntimeError) as exc:
                errors.append(dict(stage=stage, operation=getter, error=str(exc)))
                continue
            base = total
            total += len(bindings)
            if params.get("stage", stage) != stage or params.get("category", category) != category:
                continue
            declarations = getattr(reflection, field, ())
            for pos in range(max(start, base), min(stop, total)):
                row = _describe(bindings[pos-base], stage, category, declarations, api)
                row["raw_index"] = pos
                unresolved += bool(row["unresolved"])
                if any(key in params and params[key] != row["location"][key] for key in _SLOTS):
                    continue
                if "rid" in params and str(params["rid"]).split("::")[-1] != str(row["resource"]["rid"]).split("::")[-1]:
                    continue
                rows.append(row)
    rows.sort(key=_sort_key)
    offset, limit = params.get("offset", 0), params.get("limit", 64)
    end = offset + limit
    return dict(raw_total=total, window_matches=len(rows), unresolved_count=unresolved,
                items=rows[offset:end], offset=offset, limit=limit, scan_offset=start,
                next_offset=end if end < len(rows) else None, next_scan_offset=stop if stop < total else None)


class DescriptorAccessMixin:
    def get_descriptor_access(self, params):
        def collect(controller):
            eid = int(params["eid"])  # validated by _p3_execute
            action = self.ctx.GetAction(eid)
            kind = self._action_type(action) if action and int(action.eventId) == eid else None
            if kind not in ("Draw", "Dispatch"):
                raise ValueError("descriptor access requires an exact Draw or Dispatch eid")
            for key in (*_SLOTS, "scan_offset", "offset", "limit"):
                value = params.get(key, 1 if key == "limit" else 0)
                if type(value) is not int or value < 0 or (key == "limit" and not 1 <= value <= 256):
                    raise ValueError("invalid " + key)
            stages = [(s.lower(), enum) for s, enum in self._binding_stages() if (s == "CS") == (kind == "Dispatch")]
            if "stage" in params and params["stage"] not in dict(stages):
                raise ValueError("invalid stage for " + kind)
            if "category" in params and params["category"] not in _GROUPS:
                raise ValueError("invalid descriptor category")
            evidence = params.get("evidence", "all")
            if evidence not in ("all", "observed"):
                raise ValueError("invalid evidence")
            self._set_frame_event(controller, eid, force=True)
            self._analysis_check_fatal(controller)
            api = str(controller.GetAPIProperties().pipelineType).split(".")[-1]
            errors, missing = [], []
            probe = getattr(controller, "GetDescriptorAccess", None)
            try:
                count = len(probe()) if probe else None
            except RuntimeError as exc:
                errors.append(dict(operation="GetDescriptorAccess", error=str(exc)))
                count = None
            reason = ("GetDescriptorAccess unavailable" if count is None else
                      api + ": no validated distinction between static and dynamic descriptor access")
            filters = {k: params[k] for k in ("stage", "category", "rid", *_SLOTS) if k in params}
            result = dict(eid=eid, api=api, evidence=evidence, filters=filters, native_access_count=count,
                          dynamic_supported=False, dynamic_reason=reason, errors=errors, missing=missing)
            if evidence == "observed":
                missing.append("dynamic_event")
                return dict(result, status="unsupported", complete=False, items=[], next_offset=None, next_scan_offset=None)
            result.update(_scan(controller.GetPipelineState(), stages, api, params, errors))
            if count is not None and count != result["raw_total"]:
                missing.append("native access count differs from pipeline bindings")
            if result["unresolved_count"]:
                missing.append("unresolved descriptor mappings")
            result["complete"] = not errors and not missing and result["next_scan_offset"] is None
            return result

        return self._p3_execute(params, collect, "get_descriptor_access")
