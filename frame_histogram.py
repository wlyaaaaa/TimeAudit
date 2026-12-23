"""Nonoverlapping measured frame batches for FPS history."""
from collections import Counter, deque
from datetime import timedelta
import math

# Spacing between observations, separate from the duration of a counter batch.
FRAME_GAP_SECONDS = 2.5


def histogram(start, end, source, seconds, count, bins, timing_error=None):
    batch = dict(start=start.isoformat(), end=end.isoformat(), source=source,
                 seconds=seconds, frame_count=count)
    if timing_error:
        batch["timing_reject_reason"] = timing_error
    else:
        batch.update(bins=list(bins.items()),
                     stutter_count=sum(n for us, n in bins.items() if us >= 50_000))
    return batch


class GameRates:
    """Publish only whole, adjacent measurement windows for this foreground run."""

    def __init__(self):
        self.samples = deque()

    def update(self, quality, batch):
        samples = self.samples
        if not batch or not 0.5 <= batch["seconds"] <= 2:
            samples.clear()
            quality["game_displayed_fps"] = None
            quality.setdefault("game_frame_reject_reason",
                               "frame_interval_out_of_range" if batch else "waiting_frames")
            return
        if samples and (samples[-1]["end"] != batch["start"] or samples[-1]["source"] != batch["source"]):
            samples.clear()
        samples.append(batch)
        quality["game_displayed_fps"] = batch["frame_count"] / batch["seconds"]
        duration = sum(row["seconds"] for row in samples)
        while duration - samples[0]["seconds"] >= 10:
            duration -= samples.popleft()["seconds"]
        if len(samples) >= 2:
            quality["game_fps_10s"] = sum(row["frame_count"] for row in samples) / duration


def bucket(us):
    return int(us) // 100 * 100


def rtss_delta(previous, current):
    old_count, old_position = previous
    count, position, ring = current
    advance = (count - old_count) & 0xffffffff
    if advance > 10000:
        return None, "rtss_counter_reset"
    if (old_position + advance) % len(ring) != position:
        return None, "rtss_cursor_mismatch"
    if advance > len(ring):
        return None, "rtss_ring_overwritten"
    values = [ring[i % len(ring)] for i in range(position - advance, position)]
    if any(us < 100 for us in values):
        return None, "rtss_zero_duration" if 0 in values else "rtss_duration_below_100us"
    return Counter(map(bucket, values)), None


class PresentMonFrames:
    """One foreground PID and one continuous swap chain in native QPC time."""

    def __init__(self, key, wall, qpc):
        self.key, self.wall, self.qpc = key, wall, qpc
        self.chain = self.start = self.last = None
        self.bins = Counter()
        self.count = 0
        self.timing_error = None
        self.long_frames = []
        self.reject_reason = None

    def add(self, chain, at, ms):
        if at <= self.qpc or self.reject_reason:
            return
        if not chain or (self.chain and chain != self.chain):
            self.reject_reason = "presentmon_chain_changed" if chain else "presentmon_chain_missing"
            return
        if not math.isfinite(ms) or ms < 0:
            self.reject_reason = "presentmon_invalid_duration"
            return
        start = at - ms / 1000
        if self.last is not None and (at <= self.last or abs(start - self.last) > 0.00001):
            self.reject_reason = "presentmon_discontinuous"
        self.chain, self.last = chain, at
        if start >= self.qpc and not self.reject_reason:
            if self.start is None:
                self.start = start
            self.count += 1
            if ms < 0.1:
                self.timing_error = "presentmon_duration_below_100us"
                return
            us = bucket(ms * 1000)
            self.bins[us] += 1
            if us >= 50_000:
                self.long_frames.append((at, us))

    def drain(self):
        if not self.count:
            return None
        def utc(at):
            return self.wall + timedelta(seconds=at - self.qpc)

        result = histogram(utc(self.start), utc(self.last), "presentmon", self.last - self.start,
                           self.count, self.bins, self.timing_error)
        if not self.timing_error:
            result["long_frames"] = [(utc(at).timestamp(), us) for at, us in self.long_frames]
        self.count = 0
        self.timing_error = None
        self.start = self.last
        self.bins.clear()
        self.long_frames.clear()
        return result
