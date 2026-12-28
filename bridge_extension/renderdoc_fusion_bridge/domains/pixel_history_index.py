"""Replay-scoped pages. Store bytes, not SWIG objects or mutable client dictionaries."""
import json
import zlib
from collections import OrderedDict
from itertools import islice


# Match the normal probe page; don't build an entire long history just to encode it.
_BLOCK = 100


def _pack(raw):
    if len(raw) >= 4096:
        # These blocks are small; use a smaller match table than zlib's default.
        encoder = zlib.compressobj(1, zlib.DEFLATED, 15, 4)
        packed = encoder.compress(raw) + encoder.flush()
        if len(packed) < len(raw):
            return True, packed
    return False, raw


class HistoryWindow:
    """Random access for _page and the final observation, not the intervening rows."""

    def __init__(self, offsets, limit, need_last):
        self.blocks = set()
        for start in offsets:
            self.blocks.update(range(start // _BLOCK, (start + limit - 1) // _BLOCK + 1))
        self.need_last = need_last
        self.last = None
        self.total = 0
        self.kept = {}

    def __len__(self):
        return self.total

    def __getitem__(self, i):
        if i == -1:
            return self.last
        return self.kept[i // _BLOCK][i % _BLOCK]

    def add(self, number, rows):
        if self.need_last:
            self.last = rows[-1]
        if number in self.blocks:
            self.kept[number] = rows
        self.total += len(rows)


class PixelHistoryIndex:
    def __init__(self, budget=16 << 20, max_points=256, max_item=2 << 20):
        self.budget = budget
        self.max_points = max_points
        self.max_item = min(max_item, budget)
        self.rows = OrderedDict()
        self.clear()

    def clear(self):
        self.rows.clear()
        self.size = 0

    def get(self, key, window=None):
        cached = self.rows.get(key)
        if cached is None:
            return None
        self.rows.move_to_end(key)
        _, blocks = cached
        result = [] if window is None else window
        for number, (count, compressed, raw) in enumerate(blocks):
            if (window is not None and number not in window.blocks
                    and not (window.need_last and number == len(blocks) - 1)):
                window.total += count
                continue
            rows = json.loads(zlib.decompress(raw) if compressed else raw)
            if window is None:
                result.extend(rows)
            else:
                window.add(number, rows)
        return result

    def put(self, key, items, window=None):
        # Charge uncompressed bytes. Even a highly repetitive point must fit
        # the original limits. Keep consuming the requested page if it doesn't.
        blocks = []
        size = 0
        it = iter(items)
        cacheable = key is not None
        number = 0
        while True:
            rows = list(islice(it, _BLOCK))
            if not rows:
                break
            if window is not None:
                window.add(number, rows)
            number += 1
            if not cacheable:
                continue
            raw = json.dumps(rows, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
            size += len(raw)
            if size > self.max_item or b'"serialization_error":' in raw or b'"serialization_limit":' in raw:
                blocks.clear()
                cacheable = False
                continue
            blocks.append((len(rows), *_pack(raw)))
        if not size:
            size = 2  # Empty history: [].
        if not cacheable or size > self.max_item:
            return False
        if key in self.rows:
            self.size -= self.rows.pop(key)[0]
        while self.size + size > self.budget or len(self.rows) >= self.max_points:
            self.size -= self.rows.popitem(last=False)[1][0]
        self.rows[key] = (size, blocks)
        self.size += size
        return True
