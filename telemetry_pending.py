"""Pending samples owned by the existing TimeAudit collector."""

import asyncio
from collections import deque
from datetime import datetime
from itertools import islice
import json
import os
from pathlib import Path
from uuid import uuid4


class _Slot:
    __slots__ = ("value", "saving")

    def __init__(self, value):
        self.value = value
        self.saving = None

    async def ready(self):
        # A publisher cancellation must not cancel a producer's file write.
        while self.saving is not None:
            await asyncio.wait((self.saving,))
        return self.value


class PendingTelemetry:
    MAX_DIRECT_PENDING = 4

    def __init__(self, root):
        self.root = Path(root)
        # A restart can interrupt the rename after a complete sample was flushed.
        for temporary in self.root.glob("*.tmp"):
            try:
                self._read(temporary)
            except (TypeError, ValueError):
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

    async def first(self):
        item = await self.pending[0].ready()
        if item is None or isinstance(item, tuple):
            return item
        return await asyncio.to_thread(self._read, item)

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
                        _, stamp, rows = json.load(handle)
                    at = datetime.fromisoformat(stamp)
                    if (at.timestamp() >= stale_before or not regular(rows)
                            or at.astimezone(timezone).timetuple()[:2] != month):
                        break
                    result.append((at, rows))
                except (OSError, TypeError, ValueError, AttributeError, OverflowError):
                    break  # Let first() report this file after the valid prefix.
            return result

        return await asyncio.to_thread(read_run)

    @staticmethod
    def _read(path):
        kind, stamp, rows = json.loads(path.read_text(encoding="utf-8"))
        return kind, datetime.fromisoformat(stamp), rows

    async def acknowledge(self):
        # A direct head can move to disk while its transaction commits.
        slot = self.pending[0]
        item = await slot.ready()
        if isinstance(item, tuple):
            self._buffered.pop(slot)
        else:
            await asyncio.to_thread(item.unlink)
        self.pending.popleft()
