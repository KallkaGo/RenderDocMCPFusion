"""Replay-scoped pages. Store bytes, not SWIG objects or mutable client dictionaries."""
import json
from collections import OrderedDict


class PixelHistoryIndex:
    def __init__(self, budget=16 << 20, max_points=128, max_item=2 << 20):
        self.budget = budget
        self.max_points = max_points
        self.max_item = min(max_item, budget)
        self.rows = OrderedDict()
        self.clear()

    def clear(self):
        self.rows.clear()
        self.size = 0

    def get(self, key):
        raw = self.rows.get(key)
        if raw is not None:
            self.rows.move_to_end(key)
            return json.loads(raw)
        return None

    def put(self, key, items):
        raw = json.dumps(items, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > self.max_item or b'"serialization_error":' in raw or b'"serialization_limit":' in raw:
            return False
        if key in self.rows:
            self.size -= len(self.rows.pop(key))
        while self.size + len(raw) > self.budget or len(self.rows) >= self.max_points:
            self.size -= len(self.rows.popitem(last=False)[1])
        self.rows[key] = raw
        self.size += len(raw)
        return True
