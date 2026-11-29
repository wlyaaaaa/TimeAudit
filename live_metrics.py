"""One Windows shared-memory snapshot for the TrafficMonitor plugin."""

import ctypes
import mmap
import struct


MAPPING_NAME = r"Local\TimeAudit.LiveMetrics.v2"
PAYLOAD = struct.Struct("<Q12d")
PAYLOAD_OFFSET = 8  # uint32 sequence, then four bytes of alignment padding
HARDWARE_FIELDS = (
    "cpu_total_usage", "system_ram_usage_pct", "cpu_clock_mhz", "cpu_package_power",
    "gpu_core_clock", "gpu_board_power", "gpu_mem_clock", "cpu_package_temp", "gpu_core_temp",
    "network_ping_ms",
)


class LiveMetrics:
    def __init__(self):
        self._tick_count = ctypes.WinDLL("kernel32").GetTickCount64
        self._tick_count.argtypes = []
        self._tick_count.restype = ctypes.c_uint64
        self._view = mmap.mmap(-1, PAYLOAD_OFFSET + PAYLOAD.size, tagname=MAPPING_NAME)

    def _commit(self, payload):
        # One writer (the collector singleton). On Windows x64 these aligned
        # uint32 stores are atomic and visible in order with the payload stores.
        sequence = ctypes.c_uint32.from_buffer(self._view)
        writing = (sequence.value + 1) | 1
        sequence.value = writing
        self._view[PAYLOAD_OFFSET:] = payload
        sequence.value = writing + 1

    def publish(self, network_rates, hardware):
        values = (*network_rates, *(hardware[key] for key in HARDWARE_FIELDS))
        self._commit(PAYLOAD.pack(
            self._tick_count(), *(float("nan") if value is None else value for value in values)
        ))

    def close(self):
        self._commit(bytes(PAYLOAD.size))
        self._view.close()
