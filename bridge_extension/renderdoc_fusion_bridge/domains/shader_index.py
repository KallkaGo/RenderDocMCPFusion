"""Value-only snapshots for a single GUI replay generation."""

from bisect import bisect_left, bisect_right
from collections import namedtuple, OrderedDict


Variant = namedtuple("Variant", "pipeline shader_id stage entry target")


class ShaderIndex:
    def __init__(self, budget=64 * 1024 * 1024):
        self.budget = budget
        self.clear()

    def clear(self):
        self.events = {}
        self.ids = {}       # (EID, stage) -> string, None means confirmed unbound
        self.variants = {}  # (EID, stage) -> Variant
        self.texts = OrderedDict()
        self.size = 0

    def candidates(self, controller, flag, minimum, maximum, after, scan_limit):
        key = int(flag)
        if key not in self.events:
            ids = []

            def visit(actions):
                for action in actions:
                    if action.flags & flag:
                        ids.append(int(action.eventId))
                    visit(action.children)

            visit(controller.GetRootActions())
            self.events[key] = sorted(ids)
        ids = self.events[key]
        start = bisect_left(ids, max(minimum, after + 1))
        stop = bisect_right(ids, maximum, lo=start)
        return ids[start:min(start + scan_limit, stop)], stop - start

    def lookup(self, variant):
        if variant in self.texts:
            self.texts.move_to_end(variant)
            return dict(self.texts[variant][0])
        return None

    def remember(self, variant, result):
        size = len(result["text"].encode("utf-8"))
        if not size or size > self.budget:
            return
        if variant in self.texts:
            self.size -= self.texts.pop(variant)[1]
        while self.size + size > self.budget:
            self.size -= self.texts.popitem(last=False)[1][1]
        self.texts[variant] = (dict(result), size)
        self.size += size


def match_lines(text, pattern, context):
    """Match normalized disassembly lines, as numbered by get_shader_disasm."""
    lines = text.splitlines()
    first = None
    count = 0
    for i, line in enumerate(lines):
        pos = line.casefold().find(pattern)
        if pos >= 0:
            count += 1
            if first is None:
                first, column = i, pos
    if first is None:
        return None
    snippet = []
    for i in range(max(0, first - context), min(len(lines), first + context + 1)):
        line = lines[i]
        start = max(0, min(column - 96, len(line) - 384)) if i == first else 0
        snippet.append({"line": i + 1, "text": line[start:start + 384], "clipped": len(line) > 384})
    return {"line": first + 1, "matching_lines": count, "lines": snippet}
