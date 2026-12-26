"""Bounded resource history, scoped to one replay generation."""
from bisect import bisect_left, bisect_right
from collections import namedtuple, OrderedDict


Use = namedtuple("Use", "eid usage view kind version_eid")


class History:
    def __init__(self, entries, classify):
        # Never retain a replay-owned EventUsage, or rely on order within an EID.
        rows = sorted(((int(u.eventId), str(u.usage), str(getattr(u, "view", "")))
                       for u in entries), key=lambda row: row[0])
        self.eids = []
        self.items = []
        previous = current = None
        for eid, usage, view in rows:
            if not self.eids or self.eids[-1] != eid:
                previous = current
            name = usage.split(".")[-1]
            kind = classify(name)
            if name == "Discard":
                current = None
            elif kind == "write":
                current = eid
            self.eids.append(eid)
            version = current if kind == "write" else previous if kind == "read" else None
            self.items.append(Use(eid, usage, view, kind, version))

    def bounds(self, minimum, maximum):
        return bisect_left(self.eids, minimum), bisect_right(self.eids, maximum)

    def page(self, minimum, maximum, offset, limit):
        start, end = self.bounds(minimum, maximum)
        count = end - start
        stop = min(offset + limit, count)
        rows = self.items[start + offset:start + stop]
        return ([dict(eid=u.eid, usage=u.usage.split(".")[-1], view=u.view,
                      type=u.kind, version_eid=u.version_eid) for u in rows],
                count, stop if stop < count else None)


class UsageIndex:
    def __init__(self, budget=262144):
        self.budget = budget
        self.clear()

    def clear(self):
        self.histories = OrderedDict()
        self.size = 0

    def read(self, controller, rid, classify):
        key = str(rid)
        if key in self.histories:
            self.histories.move_to_end(key)
            return self.histories[key], True
        history = History(controller.GetUsage(rid), classify)
        cost = len(history.items) + 1  # Bound empty histories as well.
        if cost <= self.budget:
            while self.size + cost > self.budget:
                self.size -= len(self.histories.popitem(last=False)[1].items) + 1
            self.histories[key] = history
            self.size += cost
        return history, False
