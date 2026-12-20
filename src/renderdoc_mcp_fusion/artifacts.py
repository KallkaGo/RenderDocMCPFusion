import hashlib
import json
import math
from pathlib import Path
import uuid


def json_safe(value):
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, int):
        return str(value) if abs(value) > 9007199254740991 else value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        return {"$float": "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")}
    if isinstance(value, dict):
        changed = False; result = {}
        for key, item in value.items():
            safe_key = str(key); safe = json_safe(item)
            changed |= safe_key != key or safe is not item
            result[safe_key] = safe
        return result if changed else value
    if isinstance(value, (list, tuple)):
        result = [json_safe(item) for item in value]
        return result if isinstance(value, tuple) or any(a is not b for a,b in zip(result,value)) else value
    return value


class Artifacts:
    def __init__(self, directory: Path, inline_bytes: int):
        self.directory = directory
        self.inline_bytes = inline_bytes

    def bound_result(self, data):
        safe = json_safe(data)
        raw = json.dumps(safe, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(raw) <= self.inline_bytes:
            return safe, {"inline_bytes": len(raw), "truncated": False}
        self.directory.mkdir(parents=True, exist_ok=True)
        destination = self.directory / ("result-" + uuid.uuid4().hex + ".json")
        temporary = destination.with_suffix(".tmp")
        temporary.write_bytes(raw)
        temporary.replace(destination)
        return {
            "artifact": str(destination),
            "format": "json",
            "byte_count": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "complete": True,
            "preview": raw[:2048].decode("utf-8", errors="ignore"),
        }, {"truncated": True, "full_result_in_artifact": True, "inline_limit_bytes": self.inline_bytes}
