"""Publish one TimeAudit sample to Windows shared-memory consumers."""

import ctypes
from contextlib import contextmanager
import logging
import mmap
import struct


MAPPING_NAME = r"Local\TimeAudit.LiveMetrics.v2"
SERVICE_MAPPING_NAME = r"Global\TimeAudit.LiveMetrics.v1"
PAYLOAD = struct.Struct("<Q12d")
SAMPLE_TIME = struct.Struct("<d")  # Unix seconds, captured by the collector
PAYLOAD_OFFSET = 8  # uint32 sequence, then four bytes of alignment padding
HARDWARE_FIELDS = (
    "cpu_total_usage", "system_ram_usage_pct", "cpu_clock_mhz", "cpu_package_power",
    "gpu_core_clock", "gpu_board_power", "gpu_mem_clock", "cpu_package_temp", "gpu_core_temp",
    "network_ping_ms",
)


@contextmanager
def realtime_thread_priority():
    """Give the current Windows thread one step for realtime sampling."""
    kernel = ctypes.windll.kernel32
    kernel.GetCurrentThread.restype = ctypes.c_void_p
    thread = ctypes.c_void_p(kernel.GetCurrentThread())
    previous = kernel.GetThreadPriority(thread)
    raised = previous < 1 and kernel.SetThreadPriority(thread, 1)
    try:
        yield
    finally:
        if raised:
            kernel.SetThreadPriority(thread, previous)


class LiveMetrics:
    def __init__(self):
        self._tick_count = ctypes.WinDLL("kernel32").GetTickCount64
        self._tick_count.argtypes = []
        self._tick_count.restype = ctypes.c_uint64
        self._view = mmap.mmap(-1, PAYLOAD_OFFSET + PAYLOAD.size, tagname=MAPPING_NAME)
        try:
            self._service_view = mmap.mmap(
                -1, PAYLOAD_OFFSET + PAYLOAD.size + SAMPLE_TIME.size, tagname=SERVICE_MAPPING_NAME
            )
        except OSError as error:
            self._service_view = None
            logging.warning("TimeAudit service live metrics unavailable: %s", error)

    @staticmethod
    def _commit(view, payload):
        # One writer (the collector singleton). On Windows x64 these aligned
        # uint32 stores are atomic and visible in order with the payload stores.
        sequence = ctypes.c_uint32.from_buffer(view)
        writing = (sequence.value + 1) | 1
        sequence.value = writing
        view[PAYLOAD_OFFSET:] = payload
        sequence.value = writing + 1

    def publish(self, network_rates, hardware, sampled_at):
        values = (*network_rates, *(hardware[key] for key in HARDWARE_FIELDS))
        payload = PAYLOAD.pack(
            self._tick_count(), *(float("nan") if value is None else value for value in values)
        )
        self._commit(self._view, payload)
        if self._service_view is not None:
            self._commit(self._service_view, payload + SAMPLE_TIME.pack(sampled_at))

    def close(self):
        self._commit(self._view, bytes(PAYLOAD.size))
        self._view.close()
        if self._service_view is not None:
            self._commit(self._service_view, bytes(PAYLOAD.size + SAMPLE_TIME.size))
            self._service_view.close()
