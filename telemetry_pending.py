"""Pending samples owned by the existing TimeAudit collector."""

import asyncio
from collections import deque
from datetime import datetime
from itertools import islice
import json
import os
from pathlib import Path
from uuid import uuid4


class MissingSampleField(KeyError):
    """A required field was absent from the saved JSON, not a DB result."""


class _SavedRow(dict):
    def __missing__(self, key):
        raise MissingSampleField(key)


class _Slot:
    __slots__ = ("value", "saving", "kind")

    def __init__(self, value):
        self.value = value
        self.saving = None
        self.kind = value[0] if isinstance(value, tuple) else None

    async def ready(self):
        # A publisher cancellation must not cancel a producer's file write.
        while self.saving is not None:
            await asyncio.wait((self.saving,))
        return self.value


class PendingTelemetry:
    MAX_DIRECT_PENDING = 4
    MAX_CATCHUP = 32

    def __init__(self, root):
        self.root = Path(root)
        # A restart can interrupt the rename after a complete sample was flushed.
        for temporary in self.root.glob("*.tmp"):
            try:
                # Recover complete JSON before applying the replay schema.
                json.loads(temporary.read_text(encoding="utf-8"))
            except ValueError:
                temporary.unlink()
                continue
            published = temporary.with_suffix(".json")
            if published.exists():
                temporary.unlink()
            else:
                os.replace(temporary, published)
        self.pending = deque(_Slot(path) for path in sorted(self.root.glob("*.json")))
        self._direct = False
        self._buffered = {}
        self._startup_writer = asyncio.Lock()

    def record_startup(self, timestamp, rows):
        # Reserve each observed tick in order. A cold start can hand over a
        # minute of counters at once. Only one such flush may use a worker at
        # a time, leaving the sampler free to collect live hardware and PIDs.
        slot = _Slot(("hardware", timestamp, rows))
        self.pending.append(slot)
        self._buffered[slot] = None
        slot.saving = asyncio.create_task(self._persist_startup(slot))

    async def _persist_startup(self, slot):
        async with self._startup_writer:
            await self._persist(slot)

    async def record(self, kind, timestamp, rows, *, durable=False):
        # Reserve FIFO position before yielding. Each producer waits for its
        # own file, even when a different producer has a slower flush.
        slot = _Slot((kind, timestamp, rows))
        self.pending.append(slot)
        if not durable and self._direct and len(self._buffered) < self.MAX_DIRECT_PENDING:
            self._buffered[slot] = None
            return
        if not durable:
            self._protect_direct()
        save = slot.saving = asyncio.create_task(self._persist(slot))
        try:
            await asyncio.shield(save)
        except asyncio.CancelledError:
            await save
            raise

    async def _persist(self, slot):
        try:
            sample = slot.value
            if slot in self._buffered and sample[0] == "activity":
                # An in-flight DB writer can still fill in process_key.
                sample = (sample[0], sample[1], [row.copy() for row in sample[2]])
            slot.value = await asyncio.to_thread(self._save, sample)
            self._buffered.pop(slot, None)
        except Exception as exc:
            if slot in self._buffered:
                # Keep the direct sample for the writer or the next flush.
                print(f"[本机采样] 保存待确认样本失败 ({type(exc).__name__})。")
                return
            self.pending.remove(slot)
            slot.value = None
            raise
        finally:
            slot.saving = None

    def allow_direct(self):
        if not self.pending:
            self._direct = True

    def _protect_direct(self):
        """Protect the unconfirmed head as well as samples behind it."""
        self._direct = False
        for slot in self._buffered:
            if slot.saving is None:
                slot.saving = asyncio.create_task(self._persist(slot))

    async def defer(self):
        self._protect_direct()
        if self._buffered:
            await asyncio.wait([slot.saving for slot in self._buffered])

    def _save(self, sample):
        kind, timestamp, rows = sample
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / f"{timestamp:%Y%m%dT%H%M%S%f}-{uuid4().hex}.json"
        temporary = path.with_suffix(".tmp")
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                json.dump([kind, timestamp.isoformat(), rows], handle, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return path

    async def first(self, slot=None, *, lifecycle=False):
        slot = slot or self.pending[0]
        item = await slot.ready()
        if item is None or isinstance(item, tuple):
            return item
        try:
            sample = await asyncio.to_thread(self._read, item)
            if (sample[0] == "lifecycle") != lifecycle:
                raise ValueError("wrong queue")
        except (TypeError, ValueError, OverflowError, RecursionError) as exc:
            await self.quarantine(slot, exc)
            return None
        slot.kind = sample[0]
        return sample

    async def quarantine(self, slot, exc):
        # Rename first. Sharing violations and other I/O errors, including
        # a failed rename, must reach the publisher with the slot intact.
        slot = slot or self.pending[0]
        path = slot.value
        target = path.with_suffix(f".json.{uuid4().hex}.corrupt")
        await asyncio.to_thread(path.rename, target)
        self.pending.remove(slot)
        print(f"[本机采样] 采集缺口：待写文件 {path.name} 损坏 ({type(exc).__name__})，已原样隔离为 {target.name}。")

    async def hardware_catchup(self):
        # Freeze a bounded window before yielding. Restarted slots learn their
        # kind once, so older activity files cannot hide hardware forever.
        possible = (s for s in self.pending if s.kind in (None, "hardware"))
        candidates = list(islice(possible, self.MAX_CATCHUP))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2.0
        for slot in candidates:
            if slot.saving is not None or loop.time() >= deadline:
                break
            sample = await self.first(slot)
            if sample is not None and sample[0] == "hardware":
                yield slot, sample

    async def following_hardware(self, first_at, first_rows, stale_before, timezone):
        """Peek at a contiguous, durable run behind the head without claiming it."""
        def regular(rows):
            return ("collector_sample_seq" in rows and
                    (rows.get("measurement_quality") or {}).get("source") != "windows_startup_counters")

        if not isinstance(self.pending[0].value, Path) or not regular(first_rows):
            return []
        # Snapshot only published files on the event loop. A producer that is
        # still saving a slot can remove it on failure, so never look past it.
        paths = []
        for slot in islice(self.pending, 1, 8):
            if not isinstance(slot.value, Path):
                break
            paths.append(slot.value)

        def read_run():
            result = []
            month = first_at.astimezone(timezone).timetuple()[:2]
            for path in paths:
                try:
                    with path.open("rb") as handle:
                        # Avoid parsing a large process batch twice. Older file
                        # formats still go through first() when they reach it.
                        if not handle.peek(12).startswith(b'["hardware",'):
                            break
                        _, at, rows = self._decode(json.load(handle))
                    if (at.timestamp() >= stale_before or not regular(rows)
                            or at.astimezone(timezone).timetuple()[:2] != month):
                        break
                    result.append((at, rows))
                except (OSError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
                    break  # Let first() report this file after the valid prefix.
            return result

        return await asyncio.to_thread(read_run)

    @staticmethod
    def _read(path):
        return PendingTelemetry._decode(json.loads(path.read_text(encoding="utf-8"), object_hook=_SavedRow))

    @staticmethod
    def _decode(value):
        if not isinstance(value, list) or len(value) != 3:
            raise ValueError("invalid sample")
        kind, stamp, rows = value

        def timestamp(text):
            at = datetime.fromisoformat(text)
            if at.tzinfo is None:
                raise ValueError("missing sample offset")
            return at

        at = timestamp(stamp)
        if kind == "hardware":
            if not isinstance(rows, dict) or not isinstance(rows.get("measurement_quality"), (dict, type(None))):
                raise ValueError("invalid hardware")
        elif kind in ("activity", "lifecycle"):
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError("invalid rows")
            if kind == "lifecycle":
                if not rows:
                    raise ValueError("empty event file")
                for row in rows:
                    timestamp(row.get("timestamp"))
                    if (row.get("type") not in ("START", "EXIT") or "os_pid" not in row
                            or not isinstance(row.get("instance_key"), list) or len(row["instance_key"]) != 2):
                        raise ValueError("invalid process instance")
            elif rows and "hang_probe" in rows[-1]:
                probe = rows[-1]["hang_probe"]
                if not isinstance(probe, list) or len(probe) != 3:
                    raise ValueError("invalid hang probe")
                for seconds in probe[:2]:
                    try:
                        datetime.fromtimestamp(seconds, at.tzinfo)
                    except OSError as exc:  # Windows reports invalid epoch values this way.
                        raise ValueError("invalid probe time") from exc
        elif kind == "context":
            if not isinstance(rows, list) or len(rows) != 2:
                raise ValueError("invalid context")
            for batch, required in zip(rows, (("window_title", "window_mode"), ("end_timestamp", "duration_ms"))):
                if not isinstance(batch, list):
                    raise ValueError("invalid context batch")
                for row in batch:
                    if not isinstance(row, dict) or not all(k in row for k in ("os_pid", *required)):
                        raise ValueError("invalid context row")
                    if row.get("metadata") is not None and not isinstance(row["metadata"], dict):
                        raise ValueError("invalid context metadata")
                    timestamp(row.get("timestamp"))
                    if "end_timestamp" in row:
                        timestamp(row["end_timestamp"])
        else:
            raise ValueError("unknown sample kind")
        return kind, at, rows

    async def acknowledge(self, slot=None):
        # A direct head can move to disk while its transaction commits.
        slot = slot or self.pending[0]
        item = await slot.ready()
        if isinstance(item, tuple):
            self._buffered.pop(slot)
        else:
            await asyncio.to_thread(item.unlink)
        self.pending.remove(slot)
