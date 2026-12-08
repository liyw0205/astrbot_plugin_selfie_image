"""Bounded, ownership-safe caches, independent of durable retention."""

from collections import OrderedDict
import copy
import sys


def estimated_size(value, seen=None):
    seen = set() if seen is None else seen
    if id(value) in seen:
        return 0
    seen.add(id(value))
    size = sys.getsizeof(value)
    if isinstance(value, dict):
        size += sum(estimated_size(k, seen) + estimated_size(v, seen) for k, v in value.items())
    elif isinstance(value, (list, tuple, set)):
        size += sum(estimated_size(item, seen) for item in value)
    return size


class RecordDetailCache:
    def __init__(self, max_items=16, max_bytes=2 * 1024 * 1024):
        self.max_items = max_items
        self.max_bytes = max_bytes
        self.rows = OrderedDict()
        self.size_bytes = 0

    def discard(self, key):
        old = self.rows.pop(key, None)
        if old is not None:
            self.size_bytes -= old[1]

    def clear(self):
        self.rows.clear()
        self.size_bytes = 0

    def get(self, key):
        if key not in self.rows:
            return None
        self.rows.move_to_end(key)
        return copy.deepcopy(self.rows[key][0])

    def put(self, key, value):
        self.discard(key)
        size = estimated_size(value) + estimated_size(key)
        if size > self.max_bytes or self.max_items < 1:
            return
        while self.rows and (len(self.rows) >= self.max_items or self.size_bytes + size > self.max_bytes):
            self.discard(next(iter(self.rows)))
        self.rows[key] = (copy.deepcopy(value), size)
        self.size_bytes += size
