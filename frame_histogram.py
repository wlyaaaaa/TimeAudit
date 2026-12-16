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
    if advance > len(ring):
        return None, "rtss_advance_out_of_range"
    if (old_position + advance) % len(ring) != position:
        return None, "rtss_cursor_mismatch"
    values = [ring[i % len(ring)] for i in range(position - advance, position)]
    if any(us < 100 for us in values):
        return None, "rtss_zero_duration" if 0 in values else "rtss_duration_below_100us"
    return values, None


def rtss_histogram(start, end, values):
    result = histogram(start, end, "rtss", Counter(map(bucket, values)))
    if result["stutter_count"]:
        # The first new frame may have started before the previous ring read.
        # Its end and the last end are bracketed by the two stable reads.
        # Keep the measured distances from both ends, allowing 1 us per delta.
        first = values[0]
        total = sum(values) - first
        elapsed = -first
        bounds = []
        for i, us in enumerate(values):
            elapsed += us
            if us >= 50_000:
                bounds.append((elapsed - i, total - elapsed - (len(values) - i - 1), bucket(us)))
        result["long_frame_offsets"] = bounds
    return result


class PresentMonFrames:
    """One foreground PID and one continuous swap chain in native QPC time."""

    def __init__(self, key, wall, qpc):
        self.key, self.wall, self.qpc = key, wall, qpc
        self.chain = self.start = self.last = None
        self.bins = Counter()
        self.long_frames = []
        self.reject_reason = None

    def add(self, chain, at, ms):
        if at <= self.qpc or self.reject_reason:
            return
        if not chain or (self.chain and chain != self.chain):
            self.reject_reason = "presentmon_chain_changed" if chain else "presentmon_chain_missing"
            return
        if not math.isfinite(ms) or ms < 0.1:
            self.reject_reason = "presentmon_invalid_duration"
            return
        start = at - ms / 1000
        if self.last is not None and (at <= self.last or abs(start - self.last) > 0.00001):
            self.reject_reason = "presentmon_discontinuous"
        self.chain, self.last = chain, at
        if start >= self.qpc and not self.reject_reason:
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
