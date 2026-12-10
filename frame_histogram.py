"""Nonoverlapping measured frame batches for FPS history."""
from collections import Counter
from datetime import timedelta
import math


def histogram(start, end, source, bins):
    return {"start": start.isoformat(), "end": end.isoformat(), "source": source,
            "bins": list(bins.items()), "frame_count": sum(bins.values()),
            "stutter_count": sum(count for us, count in bins.items() if us >= 50_000)}


def bucket(us):
    return int(us) // 100 * 100


def rtss_delta(previous, current):
    old_count, old_position = previous
    count, position, ring = current
    advance = (count - old_count) & 0xffffffff
    if advance > len(ring) or (old_position + advance) % len(ring) != position:
        return None
    values = [ring[i % len(ring)] for i in range(position - advance, position)]
    if any(us < 100 for us in values):
        return None
    return Counter(map(bucket, values))


class PresentMonFrames:
    """One foreground PID and one continuous swap chain in native QPC time."""

    def __init__(self, key, wall, qpc):
        self.key, self.wall, self.qpc = key, wall, qpc
        self.chain = self.start = self.last = None
        self.bins = Counter()
        self.long_frames = []
        self.valid = True

    def add(self, chain, at, ms):
        if at <= self.qpc:
            return
        if not chain or not math.isfinite(ms) or ms < 0.1 or (self.chain and chain != self.chain):
            self.valid = False
            return
        start = at - ms / 1000
        if self.last is not None and (at <= self.last or abs(start - self.last) > 0.00001):
            self.valid = False
        self.chain, self.last = chain, at
        if start >= self.qpc and self.valid:
            if self.start is None:
                self.start = start
            us = bucket(ms * 1000)
            self.bins[us] += 1
            if us >= 50_000:
                self.long_frames.append((at, us))

    def drain(self):
        if not self.bins:
            return None
        def utc(at):
            return self.wall + timedelta(seconds=at - self.qpc)

        result = histogram(utc(self.start), utc(self.last), "presentmon", self.bins)
        result["long_frames"] = [(utc(at).timestamp(), us) for at, us in self.long_frames]
        self.start = self.last
        self.bins.clear()
        self.long_frames.clear()
        return result
