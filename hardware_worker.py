import json
import uuid
# -*- coding: utf-8 -*-
import warnings
warnings.filterwarnings("ignore", category=FutureWarning, module="pynvml")
warnings.filterwarnings("ignore", category=FutureWarning)

import datetime
import asyncio
import subprocess
import threading
import sys
import logging
import re
import math
import time
import socket
import ctypes
from ctypes import wintypes  # 【修复】网络探针线程使用 wintypes.HANDLE/BOOL/WORD/DWORD 等，缺此导入会让
                            # ICMP 初始化必抛 NameError → has_icmp=False → 永远退化为 TCP connect 测延迟。
import os
import struct
from collections import defaultdict
import psutil
import pynvml
import atexit
from frame_histogram import GameRates, PresentMonFrames, histogram, rtss_delta
from live_metrics import realtime_thread_priority
from public_network import _Interface, _Route, _ip_table

NETWORK_PING_TARGETS = (
    "223.5.5.5",
    "119.29.29.29",
    "223.6.6.6",
    "180.76.76.76",
    "8.8.8.8",
)
_INVALID_ICMP_HANDLES = (None, 0, -1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF)


class _UnicastIpRow(ctypes.Structure):  # MIB_UNICASTIPADDRESS_ROW (Windows x64)
    _fields_ = [
        ("address", ctypes.c_uint32 * 7),
        ("_pad0", ctypes.c_uint32),
        ("luid", ctypes.c_uint64),
        ("index", ctypes.c_uint32),
        ("prefix_origin", ctypes.c_uint32),
        ("suffix_origin", ctypes.c_uint32),
        ("valid_lifetime", ctypes.c_uint32),
        ("preferred_lifetime", ctypes.c_uint32),
        ("on_link_prefix_length", ctypes.c_uint8),
        ("skip_as_source", ctypes.c_uint8),
        ("_pad1", ctypes.c_uint16),
        ("dad_state", ctypes.c_uint32),
        ("scope_id", ctypes.c_uint32),
        ("creation_timestamp", ctypes.c_int64),
    ]


def _active_physical_ipv4():
    """Return the preferred IPv4 address of the highest-priority online physical NIC."""
    try:
        iphlp = ctypes.windll.iphlpapi
        hw_ifaces = {}
        for row in _ip_table(iphlp.GetIfTable2, _Interface):
            if (row.flags & 1) and row.status[0] == 1:
                hw_ifaces[row.index] = row.medium[1]  # IF_TYPE_ETHERNET_CSMACD == 6
        if not hw_ifaces:
            return None

        routes = []
        for route in _ip_table(iphlp.GetIpForwardTable2, _Route, socket.AF_INET):
            if route.index in hw_ifaces and route.prefix == 0:
                metric = route.lifetimes_metric_protocol[2]
                is_wired = 0 if hw_ifaces[route.index] == 6 else 1
                routes.append((metric, is_wired, route.index))
        if not routes:
            return None
        routes.sort()

        primary_ips = {}
        fallback_ips = {}
        for row in _ip_table(iphlp.GetUnicastIpAddressTable, _UnicastIpRow, socket.AF_INET):
            if row.index not in hw_ifaces or row.dad_state != 4:
                continue
            ip = socket.inet_ntoa(bytes(row.address)[4:8])
            if ip.startswith(("127.", "169.254.")):
                continue
            if row.skip_as_source == 0:
                primary_ips.setdefault(row.index, ip)
            else:
                fallback_ips.setdefault(row.index, ip)

        for _, _, idx in routes:
            ip = primary_ips.get(idx) or fallback_ips.get(idx)
            if ip:
                return ip
    except Exception:
        return None
    return None


def _icmp_ping_once(iphlpapi, ws2_32, target_host, source_ip, timeout_ms=600):
    """Send a single real ICMP Echo strictly bound to a physical IPv4 source (never TUN)."""
    if not source_ip:
        return None
    handle = None
    try:
        handle = iphlpapi.IcmpCreateFile()
        if handle in _INVALID_ICMP_HANDLES:
            return None
        dst_addr = ws2_32.inet_addr(target_host.encode("ascii"))
        src_addr = ws2_32.inet_addr(source_ip.encode("ascii"))
        if dst_addr == 0xFFFFFFFF or src_addr in (0, 0xFFFFFFFF):
            return None
        reply_buffer = ctypes.create_string_buffer(256)
        res = iphlpapi.IcmpSendEcho2Ex(
            handle, None, None, None,
            src_addr, dst_addr,
            b"PING_DATA", 9, None,
            reply_buffer, 256, timeout_ms,
        )
        if res > 0:
            reply_addr, status, rtt = struct.unpack_from("<III", reply_buffer, 0)
            if status == 0 and reply_addr == dst_addr:
                return float(rtt)
    except Exception:
        return None
    finally:
        if handle not in _INVALID_ICMP_HANDLES:
            try:
                iphlpapi.IcmpCloseHandle(handle)
            except Exception:
                pass
    return None

NVML_PCIE_UTIL_TX_BYTES = 0
NVML_PCIE_UTIL_RX_BYTES = 1

LIMIT_REASON_IDLE = 0x0000000000000001
LIMIT_REASON_SW_POWER = 0x0000000000000004
LIMIT_REASON_HW_SLOWDOWN = 0x0000000000000008
LIMIT_REASON_SW_THERMAL = 0x0000000000000020
LIMIT_REASON_HW_THERMAL = 0x0000000000000040

NVML_CLOCK_GRAPHICS = getattr(pynvml, 'NVML_CLOCK_GRAPHICS', 0)
NVML_CLOCK_MEM = getattr(pynvml, 'NVML_CLOCK_MEM', 2)

# ==========================================
# 【新增】：全局 NVML 互斥锁，序列化所有 NVML 相关的 C 语言底层跨线程调用
# ==========================================
NVML_LOCK = threading.Lock()


class PdhValue(ctypes.Structure):
    _fields_ = [("status", wintypes.DWORD), ("value", ctypes.c_double)]


class PdhCounterItem(ctypes.Structure):
    _fields_ = [("name", wintypes.LPWSTR), ("counter", PdhValue)]


def physical_disk_busy(pdh, counter):
    """Highest active-time share of the physical disks in the PDH sample."""
    if not counter:
        return None
    size, count = wintypes.DWORD(), wintypes.DWORD()
    read = pdh.PdhGetFormattedCounterArrayW
    if (read(counter, 0x200, ctypes.byref(size), ctypes.byref(count), None) & 0xffffffff) != 0x800007d2:
        return None
    buf = ctypes.create_string_buffer(size.value)
    if read(counter, 0x200, ctypes.byref(size), ctypes.byref(count), buf) != 0:
        return None
    return max((100.0 - item.counter.value for item in (PdhCounterItem * count.value).from_buffer(buf)
                if item.name and item.name.casefold() != "_total" and item.counter.status in (0, 1)
                and 0 <= item.counter.value <= 100), default=None)


class DpcLatencyChecker:
    def __init__(self):
        self.max_jitter_us = 0.0
        self.stop_event = threading.Event()
        self.thread = None
        self.sample_started = None
        self.reported_sample = None

    def _report_stalled_sample(self):
        started = self.sample_started
        if started is None or started == self.reported_sample:
            return
        elapsed = time.monotonic() - started
        if elapsed <= 5:
            return
        frame = sys._current_frames().get(threading.main_thread().ident)
        locations = []
        while frame and len(locations) < 4:
            locations.append(f"{frame.f_code.co_name}:{frame.f_lineno}")
            frame = frame.f_back
        if locations and self.sample_started == started:
            self.reported_sample = started
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            print(f"[{now}] hardware_gap elapsed={elapsed:.3f}s main={' <- '.join(locations)}")

    def start(self):
        def loop():
            winmm = ctypes.windll.winmm
            winmm.timeBeginPeriod.argtypes = [ctypes.c_uint]
            winmm.timeBeginPeriod.restype = ctypes.c_uint
            winmm.timeEndPeriod.argtypes = [ctypes.c_uint]
            winmm.timeEndPeriod.restype = ctypes.c_uint

            winmm.timeBeginPeriod(1)
            last_reset = time.perf_counter()
            while not self.stop_event.is_set():
                t0 = time.perf_counter()
                time.sleep(0.001)  
                t1 = time.perf_counter()

                elapsed_us = (t1 - t0) * 1000000.0
                jitter_us = max(0.0, elapsed_us - 1000.0)

                # 【数据质量修复】这是用户态 time.sleep 抖动(受 Python GIL 争用/系统睡眠/GC 停顿污染)，
                # 并非真实内核 DPC 延迟。单次溢出 > 1 秒几乎必是系统睡眠/挂起的伪值(实测出现过 8.5 秒)，丢弃；
                # 其余封顶 100ms，使其退化为有界的"用户态调度抖动"代理，杜绝垃圾尖刺污染稳定性大盘。
                if jitter_us > 1000000.0:
                    jitter_us = 0.0
                elif jitter_us > 100000.0:
                    jitter_us = 100000.0

                if jitter_us > self.max_jitter_us:
                    self.max_jitter_us = jitter_us

                if t1 - last_reset >= 1.0:
                    self.max_jitter_us = jitter_us
                    if t1 - last_reset < 2.0:  # Skip the first tick after a suspended observer.
                        self._report_stalled_sample()
                    last_reset = t1
            winmm.timeEndPeriod(1)

        self.thread = threading.Thread(target=loop, daemon=True)
        self.thread.start()

    def get_latency_us(self):
        return self.max_jitter_us

    def stop(self):
        self.stop_event.set()

class HardwareTelemetryWorker:
    # 【PresentMon 门控】只在"活跃渲染"(游戏/3D)时运行 PresentMon。GPU 占用超此阈值即判定在渲染；
    # 渲染停止后再多保活 RENDER_HYSTERESIS_SEC 秒(滞回)避免抖动。这样桌面/窗口化轻载时 PresentMon 关闭，
    # 既省资源、又规避其 24x7 系统级 ETW present 捕获对 DWM 合成(窗口化呈现)的潜在扰动(灰屏嫌疑)。
    RENDER_GPU_THRESHOLD = 18.0
    RENDER_HYSTERESIS_SEC = 75.0
    PRESENTMON_SESSION_NAME = "TimeAuditPresentMon"
    # PresentMon reports frame intervals in milliseconds.  Values outside this
    # broad, physically useful range are malformed/overflow samples rather than
    # a meaningful current frame interval (0.1 ms = 10,000 FPS; 2 s = 0.5 FPS).
    PRESENTMON_FRAME_TIME_MIN_MS = 0.1
    PRESENTMON_FRAME_TIME_MAX_MS = 2000.0
    PRESENTMON_FRAME_FRESH_SECONDS = 5.0
    _next_window_cleanup = 0.0
    PRESENTMON_STARTING_GRACE_SEC = 10.0
    PRESENTMON_SESSION_CLEANUP_TIMEOUT_SEC = 3.0
    DISK_IO_MAX_DT_SECONDS = 30.0
    RTSS_SHARED_MEMORY_NAME = "RTSSSharedMemoryV2"
    RTSS_SHARED_MEMORY_SIGNATURE = 0x52545353
    RTSS_SHARED_MEMORY_MIN_VERSION = 0x00020005
    RTSS_FRAME_FRESH_MILLISECONDS = 2000
    RTSS_PRESENTMON_SUPPRESS_SECONDS = 3.0
    RTSS_DESKTOP_RENDERERS = frozenset({"wallpaper32.exe", "wallpaper64.exe"})
    RTSS_IGNORED_OVERLAYS = frozenset({
        "quickclipboard.exe",
        "clickshow.exe",
        "pixpin.exe",
        "dwm.exe",
    })
    _overlay_probe = _overlay_key = _overlay_observation = None

    def __init__(self):
        self._last_render_ts = 0.0   # 最近一次检测到活跃渲染的 monotonic 时刻
        self._render_gate_started_monotonic = None
        self._gpu_render_source_available = False
        self._gpu_metrics_source = None
        self._fps_state_lock = threading.Lock()
        self._presentmon_started_monotonic = None
        self._presentmon_error = None
        self._presentmon_session_cleanup_done = False
        self._rtss_frame_seen_monotonic = 0.0
        self._rtss_frame_seen_pid = None
        self._rtss_mapping_available = False
        self._rtss_pending = None
        self.nvml_initialized = False
        self.gpu_handle = None
        self.presentmon_process = None
        self._presentmon_process_lock = threading.Lock()
        self._presentmon_process_condition = threading.Condition(
            self._presentmon_process_lock
        )
        self._presentmon_claims_inflight = 0
        self.presentmon_thread = None
        self._presentmon_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "PresentMonConsole.exe"
        )
        
        self.active_foreground_app = ""
        self.active_foreground_pid = None
        self.last_ts = time.monotonic()
        self._disk_io_prev = None
        
        self.network_metrics = {"ping_ms": None, "packet_loss": False, "jitter": 0.0}
        
        self.app_windows = defaultdict(list)
        self.app_last_update = {}
        self.lock = threading.Lock()
        self._rtss_frame_boundary = None
        self._presentmon_frames = None
        self._game_rates = GameRates()
        self._game_segment = self._overlay_sample = None
        self._overlay_ready = threading.Event()
        self._presentmon_qpc_frequency = None
        
        self.wmi_lock = threading.Lock()
        self._lhm_sample_monotonic = None
        self._pdh_sample_monotonic = None
        self._collector_instance_id = uuid.uuid4().hex
        self._collector_sample_seq = 0
        self.cached_wmi_temp = None        # CPU 封装温度 (LHM: Core (Tctl/Tdie))
        self.cached_wmi_power = None        # CPU 封装功率 (LHM: Powers/Package)
        self.cached_cpu_vcore = None        # CPU Vcore (LHM: 主板 Super I/O 真实读数)
        self.cached_gpu_voltage = None      # NVIDIA GPU 核心电压 (LHM/NVAPI; NVML 在 GeForce 上无法提供)
        self.cached_gpu_hotspot = None      # NVIDIA GPU 核心热点实测温度 (LHM)
        self.cached_gpu_hotspot_supported = None  # None=endpoint unknown, False=sensor absent
        self.cached_disk_temperature = None
        self.cached_lhm_gpu_usage = None    # LHM: Load/GPU Core，NVML 失效时的门控回退
        self.cached_lhm_gpu_core_temp = None
        self.cached_lhm_gpu_board_power = None
        self.cached_lhm_clocks = {}
        self.stop_event = threading.Event()
        
        self.pdh_lock = threading.Lock()
        self.cached_pdh_data = {
            "cpu_mhz": None,
            "cpu_package_temp": None,
            "cpu_package_power": None,
            "system_hard_page_faults": None,
            "system_context_switches_rate": None,
            "disk_max_latency_ms": None,
            "disk_busy_pct": None,
            "pagefile_usage_pct": None,
            
            "cpu_percents": [],
            "cpu_total_usage": None,
            
            # ``None`` means unavailable.  Do not turn a lost NVML handle into
            # a plausible-looking zero GPU sample: that used to suppress the
            # render gate while a game was visibly running.
            "gpu_usage": None,
            "gpu_metrics_source": None,
            "gpu_core_voltage": None,
            "gpu_core_clock": None,
            "gpu_mem_clock": None,
            "gpu_core_temp": None,
            "gpu_hotspot_temp": None,
            "gpu_board_power": None,
            "gpu_throttling_reasons": None,
            "pcie_bus_utilization": None
        }
        
        self.dpc_checker = DpcLatencyChecker()
        self.dpc_checker.start()

        self._init_nvml()
        self._init_pdh_cppc_engine()
        self._start_native_socket_network_stream()
        self._start_presentmon_listener()
        self.overlay_thread = threading.Thread(target=self._run_game_overlay, daemon=True)
        self.overlay_thread.start()

        # 只负责准备外部硬件监视器文件；运行中的 LHM 由独立计划任务/外部
        # telemetry watchdog 统一拥有，避免本进程与计划任务各拉起一个 NVML
        # 实例。多个 LHM 实例会在显示拓扑/HDR 切换时放大 NVIDIA 驱动竞态。
        self.lhm_download_thread = threading.Thread(target=self._auto_prepare_lhm_async, daemon=True)
        self.lhm_download_thread.start()

        self.wmi_thread = threading.Thread(target=self._background_lhm_loop, daemon=True)
        self.wmi_thread.start()

        self.pdh_thread = threading.Thread(target=self._background_pdh_loop, daemon=True)
        self.pdh_thread.start()

        atexit.register(self.terminate)

    def _run_game_overlay(self):
        try:
            from game_overlay import run
            run(self)
        except Exception:
            logging.exception("游戏浮窗停止，采集继续")

    def _init_nvml(self):
        with NVML_LOCK:
            try:
                pynvml.nvmlInit()
                try:
                    self.gpu_handle = pynvml.nvmlDeviceGetHandleByIndex(0)
                except Exception:
                    pynvml.nvmlShutdown()
                    raise
                self.nvml_initialized = True
                print("[🛸 硬件探针] NVIDIA NVML 驱动内核初始化成功。")
            except Exception as e:
                print(f"[⚠️ 硬件探针] 显卡驱动初始化暂歇性失败: {e}")
                self.nvml_initialized = False
                self.gpu_handle = None

    def _init_pdh_cppc_engine(self):
        try:
            self.pdh_query = ctypes.c_void_p()
            if ctypes.windll.pdh.PdhOpenQueryW(None, 0, ctypes.byref(self.pdh_query)) == 0:
                
                def add_first_working_counter(paths, english=False):
                    add = ctypes.windll.pdh.PdhAddEnglishCounterW if english else ctypes.windll.pdh.PdhAddCounterW
                    for path in paths:
                        h = ctypes.c_void_p()
                        res = add(self.pdh_query, path, 0, ctypes.byref(h))
                        if res == 0:
                            return h
                    return None

                self.h_base_freq = add_first_working_counter([
                    "\\Processor Information(_Total)\\Processor Frequency",
                    "\\Processor Information(0,_Total)\\Processor Frequency"
                ])
                self.h_perf_pct = add_first_working_counter([
                    "\\Processor Information(_Total)\\% Processor Performance",
                    "\\Processor Information(0,_Total)\\% Processor Performance"
                ])
                self.h_temp = add_first_working_counter([
                    "\\Thermal Zone Information(*)\\High Precision Temperature",
                    "\\Thermal Zone Information(\\_TZ.TZ00)\\High Precision Temperature",
                    "\\Thermal Zone Information(*)\\Temperature"
                ])
                self.h_power = add_first_working_counter([
                    "\\Power Meter(*)\\Power",
                    "\\Processor Information(_Total)\\Total Power",
                    "\\Processor Information(0,_Total)\\Total Power"
                ])
                self.h_hard_faults = add_first_working_counter([
                    "\\Memory\\Pages Input/sec",
                    "\\Memory\\Page Reads/sec"
                ])
                self.h_context_switches = add_first_working_counter([
                    "\\System\\Context Switches/sec"
                ])
                self.h_disk_latency = add_first_working_counter([
                    "\\PhysicalDisk(*)\\Avg. Disk sec/Transfer",
                    "\\PhysicalDisk(_Total)\\Avg. Disk sec/Transfer"
                ])
                self.h_cpu_usage = add_first_working_counter([r"\Processor Information(_Total)\% Processor Utility"], english=True)
                self.h_disk_idle = add_first_working_counter([r"\PhysicalDisk(*)\% Idle Time"], english=True)
                self.h_pagefile = add_first_working_counter([r"\Paging File(_Total)\% Usage"], english=True)
                
                ctypes.windll.pdh.PdhCollectQueryData(self.pdh_query)
                time.sleep(0.05)
                ctypes.windll.pdh.PdhCollectQueryData(self.pdh_query)
                print("[🛸 硬件探针] Win11 CPPC 增强型多轨性能监控并网预热成功。")
        except Exception as e:
            print(f"[❌ 硬件探针] PDH 频率底座并网严重卡顿: {e}")
            self.pdh_query = None

    def _start_native_socket_network_stream(self):
        @realtime_thread_priority()
        def network_sensor_thread():
            target_hosts = NETWORK_PING_TARGETS
            host_index = 0
            latency_window = []
            source_ip = None
            source_refreshed_at = 0.0
            overseas_fallback_index = len(target_hosts) - 1
            last_primary_retry_at = 0.0

            try:
                iphlpapi = ctypes.windll.iphlpapi
                ws2_32 = ctypes.windll.ws2_32
                iphlpapi.IcmpCreateFile.restype = wintypes.HANDLE
                iphlpapi.IcmpCloseHandle.argtypes = [wintypes.HANDLE]
                iphlpapi.IcmpCloseHandle.restype = wintypes.BOOL
                iphlpapi.IcmpSendEcho2Ex.argtypes = [
                    wintypes.HANDLE, wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                    ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p, wintypes.WORD,
                    ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                ]
                iphlpapi.IcmpSendEcho2Ex.restype = wintypes.DWORD
                ws2_32.inet_addr.argtypes = [ctypes.c_char_p]
                ws2_32.inet_addr.restype = ctypes.c_ulong
            except Exception:
                return

            # 只用真实 ICMP 探测（优先经物理网卡源地址发包绕开 TUN 假握手），
            # 绝不回退到 TCP:53 connect_ex（会被本机 TUN dns-hijack 在断网时伪造出 1-10ms 假延迟）。
            while not self.stop_event.is_set():
                tick_start = time.monotonic()
                if source_ip is None or (tick_start - source_refreshed_at) >= 5.0:
                    source_ip = _active_physical_ipv4()
                    source_refreshed_at = tick_start

                # 无在线物理网卡 IPv4 默认路由时直接判定断网丢包，绝不以源地址 0 落入虚拟 TUN 伪造 0ms 延迟。
                if not source_ip:
                    latency_window.clear()
                    self.network_metrics = {
                        "ping_ms": None,
                        "packet_loss": True,
                        "jitter": 0.0,
                    }
                    self.stop_event.wait(1.0)
                    continue

                # 偶发全断恢复时若落到末尾海外兜底节点（8.8.8.8），每 60 秒自动尝试切回国内主目标，避免延迟基线长期虚高。
                if host_index == overseas_fallback_index and (tick_start - last_primary_retry_at) >= 60.0:
                    last_primary_retry_at = tick_start
                    primary_ping = _icmp_ping_once(
                        iphlpapi, ws2_32, target_hosts[0], source_ip=source_ip, timeout_ms=600
                    )
                    if primary_ping is not None:
                        host_index = 0
                        latency_window.clear()
                        current_ping = primary_ping
                    else:
                        current_ping = _icmp_ping_once(
                            iphlpapi, ws2_32, target_hosts[host_index], source_ip=source_ip, timeout_ms=600
                        )
                else:
                    current_ping = _icmp_ping_once(
                        iphlpapi, ws2_32, target_hosts[host_index], source_ip=source_ip, timeout_ms=600
                    )

                if current_ping is None and not self.stop_event.is_set():
                    source_ip = _active_physical_ipv4()
                    source_refreshed_at = time.monotonic()
                    next_index = (host_index + 1) % len(target_hosts)
                    backup_ping = _icmp_ping_once(
                        iphlpapi, ws2_32, target_hosts[next_index], source_ip=source_ip, timeout_ms=600
                    )
                    if backup_ping is not None:
                        host_index = next_index
                        latency_window.clear()
                        current_ping = backup_ping

                if current_ping is not None:
                    latency_window.append(current_ping)
                    if len(latency_window) > 15:
                        latency_window.pop(0)
                    if len(latency_window) > 1:
                        diffs = [abs(latency_window[i] - latency_window[i - 1]) for i in range(1, len(latency_window))]
                        jitter = float(sum(diffs) / len(diffs))
                    else:
                        jitter = 0.0
                    self.network_metrics = {
                        "ping_ms": current_ping,
                        "packet_loss": False,
                        "jitter": jitter,
                    }
                else:
                    host_index = (host_index + 1) % len(target_hosts)
                    latency_window.clear()
                    self.network_metrics = {
                        "ping_ms": None,
                        "packet_loss": True,
                        "jitter": 0.0,
                    }

                wait_seconds = max(0.2, 1.0 - (time.monotonic() - tick_start))
                self.stop_event.wait(wait_seconds)

        t = threading.Thread(target=network_sensor_thread, daemon=True)
        t.start()

    def _render_active(self):
        with self._fps_state_lock:
            return (
                self._gpu_render_source_available
                and (time.monotonic() - self._last_render_ts)
                < self.RENDER_HYSTERESIS_SEC
            )

    def _presentmon_needed(self):
        with self._fps_state_lock:
            frame_pid = self._rtss_frame_seen_pid
            rtss_recent = (
                time.monotonic() - self._rtss_frame_seen_monotonic
                < self.RTSS_PRESENTMON_SUPPRESS_SECONDS
            )
        # Background frames or frames from the previous foreground window do not replace PresentMon.
        game = self._overlay_key
        rendering = self._render_active()
        if not game and not rendering:
            return False
        foreground = self._read_foreground_pid()
        if game and game[0] == foreground:
            return True  # Keep submission observations ready for games without RTSS.
        if rtss_recent and frame_pid and frame_pid == foreground:
            return False
        return rendering

    @classmethod
    def _map_fps_capture_state(
        cls,
        source_available,
        render_active,
        has_frame,
        started_monotonic,
        now_monotonic,
        error_detail=None,
    ):
        if has_frame:
            return "active", "foreground_frame_observed"
        if not source_available:
            return "source_unavailable", "gpu_source_unavailable"
        if error_detail:
            return "error", error_detail
        if not render_active:
            return "gated_idle", "render_gate_idle"
        if started_monotonic is None:
            return "starting", "presentmon_starting"
        elapsed = max(0.0, float(now_monotonic) - float(started_monotonic))
        if elapsed < cls.PRESENTMON_STARTING_GRACE_SEC:
            return "starting", "presentmon_starting"
        return "waiting_frames", "no_fresh_foreground_frame"

    @classmethod
    def _resolve_fps_capture_state(
        cls,
        rtss_mapping_available,
        rtss_has_frame,
        source_available,
        render_active,
        presentmon_has_frame,
        started_monotonic,
        now_monotonic,
        error_detail=None,
    ):
        if rtss_has_frame:
            return "active", "rtss_shared_memory_frame"
        if rtss_mapping_available and source_available and not render_active and not presentmon_has_frame:
            return "gated_idle", "rtss_no_active_frame"
        return cls._map_fps_capture_state(
            source_available,
            render_active,
            presentmon_has_frame,
            started_monotonic,
            now_monotonic,
            error_detail,
        )

    def _update_gpu_render_gate(self, source, gpu_usage, now_monotonic=None):
        """Update the gate only from a validated NVML or LHM utilisation reading."""
        try:
            usage = float(gpu_usage)
        except (TypeError, ValueError):
            usage = None
        source_available = (
            source in {"nvml", "lhm"}
            and usage is not None
            and math.isfinite(usage)
            and 0.0 <= usage <= 100.0
        )
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        with self._fps_state_lock:
            was_render_active = (
                self._gpu_render_source_available
                and (now - self._last_render_ts) < self.RENDER_HYSTERESIS_SEC
            )
            self._gpu_metrics_source = source if source_available else None
            self._gpu_render_source_available = source_available
            if not source_available:
                self._render_gate_started_monotonic = None
                return
            if usage > self.RENDER_GPU_THRESHOLD:
                if not was_render_active:
                    self._render_gate_started_monotonic = now
                self._last_render_ts = now
            elif not was_render_active:
                self._render_gate_started_monotonic = None
        if not was_render_active and usage > self.RENDER_GPU_THRESHOLD:
            with self._presentmon_process_condition:
                self._presentmon_process_condition.notify_all()

    def _begin_presentmon_active_boundary(self):
        with self._fps_state_lock:
            if self._presentmon_session_cleanup_done:
                self._presentmon_session_cleanup_done = False
                if self._presentmon_error == "presentmon_session_cleanup_failed":
                    self._presentmon_error = None

    def _mark_presentmon_started(self):
        with self._fps_state_lock:
            self._presentmon_started_monotonic = time.monotonic()
            self._presentmon_error = None

    def _mark_presentmon_error(self, detail):
        with self._fps_state_lock:
            self._presentmon_error = detail

    @classmethod
    def _presentmon_terminate_session_command(cls, presentmon_path):
        """Terminate only this worker's named ETW session, then exit."""
        return [
            presentmon_path,
            "--session_name",
            cls.PRESENTMON_SESSION_NAME,
            "--terminate_existing_session",
            "--no_console_stats",
        ]

    def _cleanup_presentmon_session_once(self):
        """Best-effort cleanup for an orphaned named session; never sweep by process name."""
        presentmon_path = getattr(self, "_presentmon_path", None)
        if not presentmon_path:
            return True

        with self._fps_state_lock:
            if self._presentmon_session_cleanup_done:
                return self._presentmon_error != "presentmon_session_cleanup_failed"
            self._presentmon_session_cleanup_done = True

        logger = logging.getLogger("PresentMon_Debugger")
        try:
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = 0
            result = subprocess.run(
                self._presentmon_terminate_session_command(presentmon_path),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=self.PRESENTMON_SESSION_CLEANUP_TIMEOUT_SEC,
                startupinfo=startupinfo,
                creationflags=subprocess.CREATE_NO_WINDOW,
                check=False,
            )
            if result.returncode == 0:
                return True
            # This bundled console also returns 7 for a clean boot. Match
            # the specific diagnostic, never treat the exit code alone as OK.
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            missing = f"error: no existing sessions found: {self.PRESENTMON_SESSION_NAME}"
            errors = [line for line in detail.splitlines() if not line.startswith("warning: ")]
            if result.returncode == 7 and errors == [missing]:
                return True
            logger.warning("PresentMon 会话清理失败 (exit=%s): %s", result.returncode, detail)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("PresentMon 会话清理失败: %s", exc)
        self._mark_presentmon_error("presentmon_session_cleanup_failed")
        return False

    @staticmethod
    def _rtss_u32(data, offset):
        if offset < 0 or offset + 4 > len(data):
            raise ValueError("rtss_field_out_of_bounds")
        return struct.unpack_from("<I", data, offset)[0]

    @classmethod
    def _parse_rtss_app_entry(cls, entry, tick_count_milliseconds):
        """Parse one exact-PID RTSS entry using the installed SDK v2 layout."""
        if len(entry) < 284:
            return None
        time0 = cls._rtss_u32(entry, 268)
        time1 = cls._rtss_u32(entry, 272)
        frames = cls._rtss_u32(entry, 276)
        frame_time_us = cls._rtss_u32(entry, 280)
        if not time1:
            return None
        age_milliseconds = (int(tick_count_milliseconds) - time1) & 0xFFFFFFFF
        if age_milliseconds > cls.RTSS_FRAME_FRESH_MILLISECONDS:
            return None
        valid_time = 100 <= frame_time_us <= 2_000_000
        if not valid_time and (len(entry) < 5028 or not cls._rtss_u32(entry, 920)):
            return None

        current_fps = 1_000_000.0 / frame_time_us if valid_time else None
        frame_times_us = []
        frame_time_jitter = 0.0
        frame_ring = None
        if len(entry) >= 5028:
            count = cls._rtss_u32(entry, 920)
            buffer_count = min(count, 1024)
            raw_buffer = struct.unpack_from("<1024I", entry, 924)
            buffer_position = cls._rtss_u32(entry, 5020) & 1023
            frame_ring = (count, buffer_position, raw_buffer)
            frame_times_us = [
                value for value in raw_buffer
                if 100 <= value <= 2_000_000
            ]
            if buffer_count and len(frame_times_us) > buffer_count:
                frame_times_us = frame_times_us[-buffer_count:]
            if buffer_count >= 2:
                last_value = raw_buffer[(buffer_position - 1) & 1023]
                previous_value = raw_buffer[(buffer_position - 2) & 1023]
                if (
                    100 <= last_value <= 2_000_000
                    and 100 <= previous_value <= 2_000_000
                ):
                    frame_time_jitter = abs(last_value - previous_value) / 1000.0

        period = (time1 - time0) & 0xFFFFFFFF
        average_frames = frames if frames >= 2 and period else 0
        average_fps = 1000.0 * frames / period if average_frames else None
        if average_fps is None and len(frame_times_us) >= 2:
            average_frames = len(frame_times_us)
            buffer_fps_tenths = cls._rtss_u32(entry, 5024)
            if 5 <= buffer_fps_tenths <= 100_000:
                average_fps = buffer_fps_tenths / 10.0
            else:
                average_fps = 1_000_000.0 * average_frames / sum(frame_times_us)

        one_percent_low_fps = None
        if len(entry) >= 9180:
            low_tenths = cls._rtss_u32(entry, 9176)
            if 5 <= low_tenths <= 100_000:
                one_percent_low_fps = low_tenths / 10.0
        if one_percent_low_fps is None and frame_times_us:
            sorted_frame_times = sorted(frame_times_us)
            low_index = min(
                len(sorted_frame_times) - 1,
                int(len(sorted_frame_times) * 0.99),
            )
            one_percent_low_fps = 1_000_000.0 / sorted_frame_times[low_index]

        return {
            "current_fps": current_fps,
            "average_fps": average_fps,
            "fps_average_frames": average_frames,
            "one_percent_low_fps": one_percent_low_fps,
            "frametime_ms": frame_time_us / 1000.0 if valid_time else None,
            "frametime_jitter": frame_time_jitter,
            "frame_ring": frame_ring,
        }

    @classmethod
    def _rtss_candidate_pids(cls, header, process_id):
        candidates = []
        try:
            target_pid = int(process_id)
        except (TypeError, ValueError):
            target_pid = 0
        if target_pid > 0:
            candidates.append(target_pid)
        if len(header) >= 72 and cls._rtss_u32(header, 4) >= 0x00020010:
            rtss_foreground_pid = cls._rtss_u32(header, 68)
            if rtss_foreground_pid > 0 and rtss_foreground_pid not in candidates:
                candidates.append(rtss_foreground_pid)
        return candidates

    @staticmethod
    def _rtss_entry_executable(entry_prefix):
        raw_name = bytes(entry_prefix[4:264]).split(b"\x00", 1)[0]
        try:
            name = raw_name.decode("mbcs", errors="ignore")
        except LookupError:
            name = raw_name.decode(errors="ignore")
        return name.replace("\\", "/").rsplit("/", 1)[-1]

    @classmethod
    def _rtss_entry_is_desktop_renderer(cls, entry_prefix):
        return cls._rtss_entry_executable(entry_prefix).casefold() in cls.RTSS_DESKTOP_RENDERERS

    @classmethod
    def _rtss_entry_is_ignored_overlay(cls, entry_prefix):
        return cls._rtss_entry_executable(entry_prefix).casefold() in cls.RTSS_IGNORED_OVERLAYS

    async def rtss_for_tick(self, process_id):
        """One in-flight read. Never carry a late frame into another sample."""
        if self._rtss_pending is not None and not self._rtss_pending.done():
            return None
        loop = asyncio.get_running_loop()
        # Leave 50 ms for wake-up and foreground lookup before the next
        # anchored tick would appear less than 0.8 s after this sample.
        deadline = time.perf_counter() + 0.15

        def read_mapping():
            if time.perf_counter() >= deadline:
                return None
            try:
                return self._scan_rtss(process_id, deadline)
            except TimeoutError:
                return None
            except OSError:
                return None, False

        read = self._rtss_pending = loop.run_in_executor(None, read_mapping)
        done, _ = await asyncio.wait((read,), timeout=max(0, deadline - time.perf_counter()))
        if not done or time.perf_counter() > deadline:
            return None
        self._rtss_pending = None
        return read.result()

    def _read_rtss_fps_snapshot(self, process_id):
        frame, self._rtss_mapping_available = self._scan_rtss(process_id)
        return frame

    def _scan_rtss(self, process_id, deadline=math.inf):
        """Return the frame and mapping status without changing collector state."""
        foreground_pid = self._parse_presentmon_process_id(process_id)
        prefix = ctypes.create_string_buffer(264)

        def copy(address, size):
            # A mapped page can fault for seconds under pressure. Unlike
            # string_at, memmove releases the GIL during that wait.
            if time.perf_counter() >= deadline:
                raise TimeoutError
            buf = prefix if size == 264 else ctypes.create_string_buffer(size)
            ctypes.memmove(buf, address, size)
            return buf.raw

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenFileMappingW.argtypes = [
            ctypes.c_uint32,
            ctypes.c_bool,
            ctypes.c_wchar_p,
        ]
        kernel32.OpenFileMappingW.restype = ctypes.c_void_p
        kernel32.MapViewOfFile.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_size_t,
        ]
        kernel32.MapViewOfFile.restype = ctypes.c_void_p
        kernel32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.GetTickCount.restype = ctypes.c_uint32

        file_map_read = 0x0004
        handle = kernel32.OpenFileMappingW(
            file_map_read,
            False,
            self.RTSS_SHARED_MEMORY_NAME,
        )
        if not handle:
            return None, False
        view = kernel32.MapViewOfFile(handle, file_map_read, 0, 0, 0)
        if not view:
            kernel32.CloseHandle(handle)
            return None, False
        try:
            for _ in range(3):
                header_before = copy(view, 96)
                signature, version, entry_size, array_offset, array_size = (
                    struct.unpack_from("<5I", header_before, 0)
                )
                if (
                    signature != self.RTSS_SHARED_MEMORY_SIGNATURE
                    or version < self.RTSS_SHARED_MEMORY_MIN_VERSION
                    or not 284 <= entry_size <= 65_536
                    or not 1 <= array_size <= 4096
                    or not 72 <= array_offset <= 64 * 1024 * 1024
                ):
                    return None, False
                candidate_pids = self._rtss_candidate_pids(
                    header_before,
                    process_id,
                )
                if not candidate_pids:
                    return None, True
                addresses = {}
                desktop_renderer_pids = []
                inconsistent = False

                def read_sample(candidate_pid):
                    entry_address = addresses.get(candidate_pid)
                    if entry_address is None:
                        return None, True
                    first = copy(entry_address, entry_size)
                    second = copy(entry_address, entry_size)
                    read_clock = datetime.datetime.now(datetime.timezone.utc), time.perf_counter()
                    header_after = copy(view, 96)
                    stable_offsets = (0, 272, 280, 920, 5020, 5024)
                    layout_stable = (
                        header_before[:32] == header_after[:32]
                        and header_before[72:80] == header_after[72:80]
                    )
                    if not layout_stable or any(
                        first[offset:offset + 4] != second[offset:offset + 4]
                        for offset in stable_offsets
                        if offset + 4 <= entry_size
                    ):
                        return None, False
                    if self._rtss_u32(second, 0) != candidate_pid:
                        return None, False
                    sample = self._parse_rtss_app_entry(second, kernel32.GetTickCount())
                    if sample:
                        sample["read_clock"] = read_clock
                        sample['frame_source'] = dict(pid=candidate_pid, exe=self._rtss_entry_executable(second) or None,
                            foreground_match=candidate_pid == foreground_pid if foreground_pid else None)
                        if first[920:5020] != second[920:5020]:
                            return None, False
                    return sample, True

                for index in range(array_size):
                    candidate = view + array_offset + index * entry_size
                    entry_prefix = copy(candidate, 264)
                    candidate_pid = struct.unpack_from("<I", entry_prefix, 0)[0]
                    if not candidate_pid:
                        continue
                    if self._rtss_entry_is_ignored_overlay(entry_prefix):
                        continue
                    addresses[candidate_pid] = candidate
                    # A verified foreground frame needs no unrelated (possibly paged-out) slots.
                    if candidate_pid == foreground_pid:
                        sample, consistent = read_sample(candidate_pid)
                        if not consistent:
                            inconsistent = True
                            break
                        if sample:
                            return sample, True
                    if self._rtss_entry_is_desktop_renderer(entry_prefix):
                        desktop_renderer_pids.append(candidate_pid)
                if inconsistent:
                    continue
                for candidate_pid in candidate_pids:
                    sample, consistent = read_sample(candidate_pid)
                    if not consistent:
                        inconsistent = True
                        break
                    if sample:
                        return sample, True
                if inconsistent:
                    continue
                for candidate_pid in desktop_renderer_pids:
                    if candidate_pid in candidate_pids:
                        continue
                    sample, consistent = read_sample(candidate_pid)
                    if not consistent:
                        inconsistent = True
                        break
                    if sample:
                        return sample, True
                if inconsistent:
                    continue
                fresh_fallbacks = []
                for candidate_pid in addresses:
                    if candidate_pid in candidate_pids:
                        continue
                    sample, consistent = read_sample(candidate_pid)
                    if not consistent:
                        inconsistent = True
                        break
                    if sample:
                        fresh_fallbacks.append(sample)
                        if len(fresh_fallbacks) > 1:
                            break
                if inconsistent:
                    continue
                if len(fresh_fallbacks) == 1:
                    return fresh_fallbacks[0], True
                return None, True
            return None, True
        finally:
            kernel32.UnmapViewOfFile(view)
            kernel32.CloseHandle(handle)

    @classmethod
    def _presentmon_command(cls, presentmon_path):
        return [
            presentmon_path,
            "--session_name",
            cls.PRESENTMON_SESSION_NAME,
            "--output_stdout",
            "--stop_existing_session",
            "--no_console_stats",
            "--qpc_time",
            # Counting display events can collapse paired frame-generation submissions.
            "--v1_metrics",
            "--no_track_gpu",
            "--no_track_input",
            "--no_track_display",
        ]

    @staticmethod
    def _normalize_presentmon_application(value):
        """Normalize PresentMon's application field to a basename without .exe."""
        text = str(value or "").strip().strip('"')
        if not text:
            return ""
        # PresentMon normally emits a basename, but accepting a path here keeps
        # the ownership key stable across versions that include the executable
        # path in the Application column.
        text = text.replace("\\", "/").rsplit("/", 1)[-1]
        if text.lower().endswith(".exe"):
            text = text[:-4]
        return text.casefold()

    @staticmethod
    def _parse_presentmon_process_id(value):
        try:
            numeric = float(str(value or "").strip())
        except (TypeError, ValueError):
            return None
        if not math.isfinite(numeric) or numeric <= 0 or not numeric.is_integer():
            return None
        return int(numeric)

    @classmethod
    def _valid_presentmon_frame_time(cls, value):
        try:
            frame_time = float(value)
        except (TypeError, ValueError):
            return False
        return math.isfinite(frame_time) and (
            cls.PRESENTMON_FRAME_TIME_MIN_MS
            <= frame_time
            <= cls.PRESENTMON_FRAME_TIME_MAX_MS
        )

    def _record_presentmon_sample(
        self,
        parts,
        header_map,
        app_col_name="application",
        ft_idx=None,
        observed_monotonic=None,
    ):
        """Record one PresentMon CSV row under its exact process/application key.

        Rows without a usable ProcessID or frame interval are discarded.  The
        parser intentionally does not keep an application-name-only bucket:
        selecting one would allow DWM/other applications (or a reused name) to
        masquerade as the current foreground process.  ``observed_monotonic``
        is a test injection in the same monotonic age domain used in production.
        """
        try:
            app_idx = header_map.get(app_col_name)
            pid_idx = header_map.get("processid")
            if (
                app_idx is None
                or pid_idx is None
                or ft_idx is None
                or app_idx >= len(parts)
                or pid_idx >= len(parts)
                or ft_idx >= len(parts)
            ):
                return False

            application = self._normalize_presentmon_application(parts[app_idx])
            process_id = self._parse_presentmon_process_id(parts[pid_idx])
            if not application or process_id is None:
                return False

            key = (process_id, application)

            raw_frame_time = str(parts[ft_idx]).strip()
            if raw_frame_time.upper() == "NA":
                return False
            frame_time = float(raw_frame_time)
            timestamp = (
                time.monotonic()
                if observed_monotonic is None
                else float(observed_monotonic)
            )
            with self.lock:
                frames = self._presentmon_frames
                if frames and frames.key == key and ft_idx == header_map.get("msbetweenpresents"):
                    qpc_idx = header_map.get("timeinqpc", header_map.get("qpctime", len(parts)))
                    chain_idx = header_map.get("swapchainaddress", len(parts))
                    if max(qpc_idx, chain_idx) < len(parts) and parts[qpc_idx].isdecimal():
                        at = int(parts[qpc_idx]) / self._presentmon_qpc_frequency
                        frames.add(parts[chain_idx], at, frame_time)
                if not self._valid_presentmon_frame_time(frame_time):
                    return False
                if timestamp >= self._next_window_cleanup:
                    self._next_window_cleanup = timestamp + self.PRESENTMON_FRAME_FRESH_SECONDS
                    cutoff = timestamp - self.PRESENTMON_FRAME_FRESH_SECONDS
                    for stale in [k for k, seen in self.app_last_update.items() if seen < cutoff]:
                        del self.app_last_update[stale]
                        self.app_windows.pop(stale, None)
                window = self.app_windows[key]
                previous = self.app_last_update.get(key)
                if (
                    previous is not None
                    and timestamp - previous > self.PRESENTMON_FRAME_FRESH_SECONDS
                ):
                    # A gap can be a PM restart or PID reuse.  Do not let the
                    # next process inherit the previous 200-frame average.
                    window.clear()
                window.append(frame_time)
                if len(window) > 200:
                    window.pop(0)
                self.app_last_update[key] = timestamp
            return True
        except (AttributeError, TypeError, ValueError, OverflowError):
            return False

    def _select_presentmon_window(
        self,
        foreground_app_name,
        foreground_pid,
        now_monotonic=None,
    ):
        """Return a copy of the fresh PresentMon window for the exact foreground PID.

        There is deliberately no newest-app fallback.  A missing PID match is
        represented by ``None`` and the caller reports an idle/unknown sample.
        ``now_monotonic`` is a test injection, never a wall-clock timestamp.
        """
        application = self._normalize_presentmon_application(foreground_app_name)
        process_id = self._parse_presentmon_process_id(foreground_pid)
        if not application or process_id is None:
            return None
        current_time = (
            time.monotonic() if now_monotonic is None else float(now_monotonic)
        )
        key = (process_id, application)
        with self.lock:
            last_update = self.app_last_update.get(key)
            window = self.app_windows.get(key)
            if (
                last_update is None
                or current_time - last_update > self.PRESENTMON_FRAME_FRESH_SECONDS
                or not window
            ):
                return None
            return list(window)

    @staticmethod
    def _read_foreground_pid():
        """Read the current Win32 foreground PID without changing focus/state."""
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return None
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            return int(pid.value) if pid.value else None
        except Exception:
            return None

    def _begin_presentmon_launch(self):
        """预约一次启动事务，使 terminate 能等待 Popen/claim/拒绝清理全部收束。"""
        with self._presentmon_process_condition:
            if (
                self.stop_event.is_set()
                or self.presentmon_process is not None
                or self._presentmon_claims_inflight
            ):
                return False
            self._presentmon_claims_inflight += 1
            return True

    def _finish_presentmon_claim(self):
        with self._presentmon_process_condition:
            self._presentmon_claims_inflight -= 1
            self._presentmon_process_condition.notify_all()

    def _claim_presentmon_process(self, process, launch_reserved=False):
        """原子接管新进程；停止已开始时拒绝，并在事务完成前回收或发布重试句柄。"""
        if not launch_reserved:
            with self._presentmon_process_condition:
                self._presentmon_claims_inflight += 1

        try:
            with self._presentmon_process_condition:
                if not self.stop_event.is_set() and self.presentmon_process is None:
                    self.presentmon_process = process
                    return True

            stopped = self._terminate_presentmon_process_tree(process, timeout=1.0)
            if not stopped:
                # 先发布失败句柄，再结束事务；terminate 因此不会错过最终重试。
                with self._presentmon_process_condition:
                    if self.presentmon_process is None:
                        self.presentmon_process = process
                logging.getLogger("PresentMon_Debugger").warning(
                    "拒绝接管的 PresentMon 未确认退出，已保留可重试句柄（pid=%s）",
                    getattr(process, "pid", "?"),
                )
            return False
        finally:
            self._finish_presentmon_claim()

    @staticmethod
    def _terminate_presentmon_process_tree(process, timeout=2.0):
        """停止给定 Popen 的进程树；只有根进程和子进程均确认退出才返回 True。"""
        pm_logger = logging.getLogger("PresentMon_Debugger")
        children = []
        tree_confirmed = True

        try:
            root_running = process.poll() is None
        except Exception as exc:
            root_running = True
            tree_confirmed = False
            pm_logger.warning("无法读取 PresentMon 状态（pid=%s）: %s", getattr(process, "pid", "?"), exc)

        if root_running:
            try:
                children = psutil.Process(process.pid).children(recursive=True)
            except Exception as exc:
                tree_confirmed = False
                pm_logger.warning(
                    "无法枚举 PresentMon 进程树（pid=%s）: %s",
                    getattr(process, "pid", "?"),
                    exc,
                )

        for child in children:
            try:
                child.terminate()
            except Exception as exc:
                pm_logger.warning("终止 PresentMon 子进程失败（pid=%s）: %s", getattr(child, "pid", "?"), exc)

        try:
            process.terminate()
        except Exception as exc:
            pm_logger.warning("终止 PresentMon 根进程失败（pid=%s）: %s", getattr(process, "pid", "?"), exc)

        alive_children = []
        if children:
            try:
                _, alive_children = psutil.wait_procs(children, timeout=timeout)
            except Exception as exc:
                alive_children = children
                pm_logger.warning("等待 PresentMon 子进程失败: %s", exc)

        for child in alive_children:
            try:
                child.kill()
            except Exception as exc:
                pm_logger.warning("强制结束 PresentMon 子进程失败（pid=%s）: %s", getattr(child, "pid", "?"), exc)

        if alive_children:
            try:
                _, alive_children = psutil.wait_procs(alive_children, timeout=timeout)
            except Exception as exc:
                tree_confirmed = False
                pm_logger.warning("确认 PresentMon 子进程退出失败: %s", exc)

        try:
            process.wait(timeout=timeout)
        except Exception as exc:
            pm_logger.warning("等待 PresentMon 根进程失败（pid=%s）: %s", getattr(process, "pid", "?"), exc)
            try:
                process.kill()
                process.wait(timeout=timeout)
            except Exception as kill_exc:
                pm_logger.warning(
                    "强制结束 PresentMon 根进程失败（pid=%s）: %s",
                    getattr(process, "pid", "?"),
                    kill_exc,
                )

        try:
            root_exited = process.poll() is not None
        except Exception as exc:
            root_exited = False
            pm_logger.warning("无法确认 PresentMon 根进程状态（pid=%s）: %s", getattr(process, "pid", "?"), exc)

        stopped = tree_confirmed and not alive_children and root_exited
        if not stopped:
            pm_logger.warning(
                "PresentMon 进程树未确认退出，保留句柄以便重试（pid=%s）",
                getattr(process, "pid", "?"),
            )
        return stopped

    def _stop_owned_presentmon_process(self, expected_process=None, timeout=2.0):
        """只停止本 worker 通过 Popen 持有的 PresentMon 进程树，绝不按进程名扫描全机。"""
        with self._presentmon_process_lock:
            process = self.presentmon_process
            if process is None or (
                expected_process is not None and process is not expected_process
            ):
                return False

        stopped = self._terminate_presentmon_process_tree(process, timeout=timeout)
        if not stopped:
            return False

        with self._presentmon_process_lock:
            if self.presentmon_process is process:
                self.presentmon_process = None
        return True

    def _start_presentmon_listener(self):
        import queue
        import logging
        from logging.handlers import RotatingFileHandler
        frequency = ctypes.c_longlong()
        ctypes.windll.kernel32.QueryPerformanceFrequency(ctypes.byref(frequency))
        self._presentmon_qpc_frequency = frequency.value
        pm_logger = logging.getLogger("PresentMon_Debugger")
        pm_logger.setLevel(logging.DEBUG)
        if not pm_logger.handlers:
            script_dir = os.path.dirname(os.path.abspath(__file__))
            log_path = os.path.join(script_dir, "presentmon_debug.log")
            # 【日志治理】用滚动文件处理器替代裸 FileHandler：单文件封顶 5MB、保留 2 个历史份，
            # 总占用 ≤ ~15MB。此前是无上限 FileHandler，7x24 常驻数月会无声膨胀到 GB 级。
            fh = RotatingFileHandler(log_path, maxBytes=5 * 1024 * 1024, backupCount=2, encoding='utf-8')
            fh.setFormatter(logging.Formatter('%(asctime)s - [%(levelname)s] - %(message)s'))
            pm_logger.addHandler(fh)

        def monitor_loop():
            pm_logger.info("=== PresentMon 守护线程已启动 ===")
            while not self.stop_event.is_set():
                # 【门控】非活跃渲染期(桌面/窗口化轻载)不运行 PresentMon：确保其已被杀掉后等待重判。
                if not self._presentmon_needed():
                    self._stop_owned_presentmon_process()
                    if self.presentmon_process is None:
                        self._cleanup_presentmon_session_once()
                    with self._presentmon_process_condition:
                        self._presentmon_process_condition.wait_for(
                            lambda: self.stop_event.is_set() or self._presentmon_needed(), timeout=3.0
                        )
                    continue
                self._begin_presentmon_active_boundary()
                script_dir = os.path.dirname(os.path.abspath(__file__))
                pm_path = getattr(
                    self,
                    "_presentmon_path",
                    os.path.join(script_dir, "PresentMonConsole.exe"),
                )
                if not os.path.exists(pm_path):
                    pm_logger.error("未找到 PresentMon 可执行文件")
                    pm_path = "PresentMonConsole.exe"
                    self._presentmon_path = pm_path

                if (
                    self.presentmon_process is not None
                    and not self._stop_owned_presentmon_process()
                ):
                    if self.stop_event.wait(3.0):
                        break
                    continue
                if self.stop_event.wait(0.5):
                    break

                cmd = self._presentmon_command(pm_path)
                if not self._begin_presentmon_launch():
                    if self.stop_event.wait(0.1):
                        break
                    continue

                launch_handed_off = False
                try:
                    # 🟢 核心修复：强行注入隐藏窗体配置，彻底切断 PresentMon 与 DWM 缓冲区的视口纠缠
                    startupinfo = subprocess.STARTUPINFO()
                    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    startupinfo.wShowWindow = 0  # SW_HIDE
                    
                    process = subprocess.Popen(
                        cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1,
                        startupinfo=startupinfo,            # 注入底层配置(SW_HIDE)
                        creationflags=subprocess.CREATE_NO_WINDOW,  # 彻底杜绝控制台窗体一闪而过抢焦点
                        cwd=script_dir
                    )
                    launch_handed_off = True
                    if not self._claim_presentmon_process(
                        process, launch_reserved=True
                    ):
                        break
                    self._mark_presentmon_started()
                    with self.lock:
                        self._presentmon_frames = None
                        self.app_windows.clear()
                        self.app_last_update.clear()
                except Exception as e:
                    if not launch_handed_off:
                        self._finish_presentmon_claim()
                    # 【健壮性修复】此前只接住 FileNotFoundError；但 PresentMon 启动还会抛其它 OSError——
                    # 如非提权环境下的 WinError 740(需要提升)、ETW 会话被占用等。这些异常会击穿 except、
                    # 让整个看门狗线程永久死亡，再不重启 PresentMon。改为兜底退避重试，绝不让守护线程崩溃。
                    pm_logger.error(f"启动 PresentMon 失败，5 秒后重试: {e}")
                    self._mark_presentmon_error("presentmon_start_failed")
                    time.sleep(5)
                    continue

                q = queue.Queue()
                
                def reader_thread():
                    try:
                        for line in iter(process.stdout.readline, ''):
                            q.put(line)
                    except Exception:
                        pass
                
                t_reader = threading.Thread(target=reader_thread, daemon=True)
                t_reader.start()

                ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
                header_map = {}
                ft_idx = None
                app_col_name = "application"
                gate_check = time.monotonic() + 1

                while not self.stop_event.is_set():
                    try:
                        # Continuous CSV output can otherwise prevent the idle check indefinitely.
                        if time.monotonic() >= gate_check:
                            if not self._presentmon_needed():
                                break
                            gate_check = time.monotonic() + 1
                        line = q.get(timeout=1.0)
                        raw_line = ansi_escape.sub('', line).replace('\ufeff', '').strip()
                        if not raw_line: 
                            continue
                            
                        raw_split = raw_line.split(',') if ',' in raw_line else raw_line.split()
                        parts = [p.strip() for p in raw_split]
                        if not parts or not parts[0]: 
                            continue
                        
                        lower_parts = [p.lower() for p in parts]
                        
                        if not header_map and any(kw in lower_parts for kw in ["application", "processname", "processid", "frametime"]):
                            header_map = {col: idx for idx, col in enumerate(lower_parts)}
                            for target in ["msbetweenpresents", "cpuframetime", "frametime", "msbetweendisplaychange"]:
                                if target in header_map:
                                    ft_idx = header_map[target]
                                    break
                            
                            if "application" in header_map:
                                app_col_name = "application"
                            elif "processname" in header_map:
                                app_col_name = "processname"
                            continue
                        
                        if not header_map or app_col_name not in header_map: 
                            continue
                            
                        self._record_presentmon_sample(
                            parts,
                            header_map,
                            app_col_name=app_col_name,
                            ft_idx=ft_idx,
                        )

                    except queue.Empty:
                        if process.poll() is not None:
                            # 🟢 核心修复：一旦 PresentMon 意外崩塌，强制冷冻 3 秒再重启，拒绝高频连击显卡驱动
                            self._mark_presentmon_error("presentmon_exited")
                            time.sleep(3.0)
                            break
                        if not self._presentmon_needed():
                            # 【门控】渲染已停止(退出游戏/回到桌面) → 杀掉 PresentMon，回到外层门控等待。
                            self._stop_owned_presentmon_process(process)
                            break
                        continue
                    except Exception:
                        self._mark_presentmon_error("presentmon_reader_failed")
                        break

                self._stop_owned_presentmon_process(process)

        t = threading.Thread(target=monitor_loop, daemon=True)
        self.presentmon_thread = t
        t.start()

    def _auto_prepare_lhm_async(self):
        """【自拉取模块】：异步解析 GitHub 发行版列表，拉取并解压 LibreHardwareMonitor 组件"""
        script_dir = os.path.dirname(os.path.abspath(__file__))
        lhm_path = os.path.join(script_dir, "LibreHardwareMonitor.exe")
        
        if os.path.exists(lhm_path):
            return

        import urllib.request
        import json
        import zipfile
        import io

        print("[🛸 硬件探针] 本地未找到 LibreHardwareMonitor，正在尝试从 GitHub 动态检索最新发行版...")
        api_url = "https://api.github.com/repos/LibreHardwareMonitor/LibreHardwareMonitor/releases/latest"
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
        
        try:
            req = urllib.request.Request(api_url, headers=headers)
            with urllib.request.urlopen(req, timeout=10) as response:
                data = json.loads(response.read().decode())
                
            download_url = None
            for asset in data.get("assets", []):
                # 筛选官方常规发布压缩包，过滤带有.NET等前缀的包
                if asset.get("name") == "LibreHardwareMonitor.zip":
                    download_url = asset.get("browser_download_url")
                    break
                    
            if not download_url:
                # API解析兜底
                download_url = "https://github.com/LibreHardwareMonitor/LibreHardwareMonitor/releases/latest/download/LibreHardwareMonitor.zip"
                
            print(f"[🛸 硬件探针] 找到发布包地址，启动多线程下载: {download_url}")
            
            req_dl = urllib.request.Request(download_url, headers=headers)
            with urllib.request.urlopen(req_dl, timeout=30) as dl_response:
                zip_data = dl_response.read()
                
            print("[🛸 硬件探针] 文件拉取完成，正在本地解压释放驱动...")
            with zipfile.ZipFile(io.BytesIO(zip_data)) as z:
                z.extractall(script_dir)
                
            print("[🛸 硬件探针] LibreHardwareMonitor 驱动包拉取解压成功，硬件温控并网准备就绪。")
        except Exception as e:
            print(f"[⚠️ 硬件探针] 动态拉取 LibreHardwareMonitor 异常 (可能遭遇脱机或网络抖动): {e}")

    def _read_lhm_port(self):
        # 从 LibreHardwareMonitor.config 读取 Web 服务端口(listenerPort)，缺省 18085。
        try:
            cfg = os.path.join(os.path.dirname(os.path.abspath(__file__)), "LibreHardwareMonitor.config")
            if os.path.exists(cfg):
                with open(cfg, "r", encoding="utf-8", errors="ignore") as f:
                    m = re.search(r'key="listenerPort"\s+value="(\d+)"', f.read())
                    if m:
                        return int(m.group(1))
        except Exception:
            pass
        return 18085

    @staticmethod
    def _lhm_num(s):
        # 解析 LHM 值串(如 "0.965 V" / "56.0 °C" / "100.5 W")的前导数值，兼容逗号小数。
        try:
            return float(str(s).strip().split(" ")[0].replace(",", "."))
        except Exception:
            return None

    @staticmethod
    def _valid_gpu_metric(value, minimum, maximum):
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(numeric) or numeric < minimum or numeric > maximum:
            return None
        return numeric

    @classmethod
    def _extract_lhm_gpu_metrics(cls, flat):
        result = {
            "gpu_usage": None,
            "gpu_core_temp": None,
            "gpu_board_power": None,
        }
        for raw_key, raw_value in (flat or {}).items():
            key = str(raw_key or "").lower()
            if "nvidia" not in key:
                continue
            value = cls._lhm_num(raw_value)
            if key.endswith(("/clocks/gpu core", "/clocks/gpu memory")) and str(raw_value).endswith(" MHz"):
                clock = cls._valid_gpu_metric(value, 0.0, 100_000.0)
                if clock is not None:
                    result["gpu_core_clock" if key.endswith("core") else "gpu_mem_clock"] = int(clock)
            elif key.endswith("/load/gpu core"):
                result["gpu_usage"] = cls._valid_gpu_metric(value, 0.0, 100.0)
            elif key.endswith("/temperatures/gpu core"):
                result["gpu_core_temp"] = cls._valid_gpu_metric(value, 0.0, 120.0)
            elif key.endswith("/powers/gpu power"):
                result["gpu_board_power"] = cls._valid_gpu_metric(value, 0.0, 2000.0)
            elif key.endswith("/gpu memory used") and str(raw_value).endswith(" MB"):
                result["gpu_vram_mb"] = cls._valid_gpu_metric(value, 0.0, 1_000_000.0)
        return result

    @classmethod
    def _extract_lhm_hotspot_metrics(cls, flat):
        temperatures = {
            key: raw for key, raw in (flat or {}).items()
            if "nvidia" in key and "/temperatures/" in key
        }
        if not temperatures:
            return None, None
        readings = [cls._lhm_num(raw) for key, raw in temperatures.items() if "hot spot" in key]
        return next((value for value in readings if value is not None), None), bool(readings)

    @classmethod
    def disk_temperature(cls, sensors):
        """Use each observed disk's main temperature, not warning thresholds."""
        primary = {"composite": 0, "composite temperature": 0, "temperature": 1, "temperature #1": 2}
        disks = {}
        for sensor_id, (label, raw) in sensors.items():
            disk = re.match(r"^/(?:nvme|ssd|hdd)/\d+(?=/temperature/)", sensor_id)
            rank, value = primary.get(label.casefold()), cls._lhm_num(raw)
            if disk and rank is not None and value is not None and -20 <= value <= 150:
                key = disk[0]
                if key not in disks or rank < disks[key][0]:
                    disks[key] = rank, value
        return max((value for _, value in disks.values()), default=None)

    @classmethod
    def _merge_gpu_metrics(cls, nvml_metrics, lhm_metrics):
        nvml_metrics = nvml_metrics or {}
        lhm_metrics = lhm_metrics or {}
        unavailable = dict.fromkeys((
            "gpu_usage", "gpu_core_voltage", "gpu_core_clock", "gpu_mem_clock",
            "gpu_core_temp", "gpu_hotspot_temp", "gpu_board_power",
            "gpu_throttling_reasons", "pcie_bus_utilization",
        ))
        result = {
            key: value if (value := nvml_metrics.get(key)) is not None else lhm_metrics.get(key)
            for key in unavailable
        }
        # The render gate's source describes utilisation, even if other readings came from LHM.
        source = None
        if nvml_metrics.get("source_available"):
            source = "nvml"
        elif lhm_metrics.get("gpu_usage") is not None:
            source = "lhm"
        return source, result

    @realtime_thread_priority()
    def _background_lhm_loop(self):
        """通过 LibreHardwareMonitor 内置 Web 服务(/data.json)采集 NVML/PDH 无法可靠提供的真实硬件量：
        CPU Vcore、CPU 封装温度(Tctl/Tdie)与功率，以及 NVIDIA GPU Core Load、温度、功耗、电压与热点。
        相比旧的 WMI(root\\LibreHardwareMonitor) 通道：该命名空间在本机并未发布、旧通道长期失败并退化到
        伪造/静态值；HTTP JSON 通道无需 WMI 注册，稳定且为 LHM 官方推荐。

        LHM 是本项目之外的单一运行时 owner（计划任务 ``LibreHardwareMonitor``，
        由 ``telemetry_watchdog.ps1`` 负责恢复）。本 worker 只能读取端点，绝不
        启动、结束或替换 LHM 进程；否则会与计划任务形成双 owner，在显示/HDR
        拓扑变化时同时触发多个 NVML 初始化和驱动重置。"""
        import urllib.request
        import json as _json

        url = "http://127.0.0.1:%d/data.json" % self._read_lhm_port()
        endpoint_down = False

        def flatten(node, path, out, sensors):
            text = node.get("Text", "")
            cur = (path + "/" + text) if text else path
            val = node.get("Value", "")
            children = node.get("Children", [])
            if val and not children:
                out[cur.lower()] = val
                if sensor_id := node.get("SensorId"):
                    sensors[sensor_id] = text, val
            for c in children:
                flatten(c, cur, out, sensors)

        try:
            while not self.stop_event.is_set():
                cpu_temp = cpu_power = cpu_vcore = gpu_voltage = None
                try:
                    with urllib.request.urlopen(url, timeout=1.5) as resp:
                        flat, sensors = {}, {}
                        flatten(_json.loads(resp.read().decode("utf-8", "ignore")), "", flat, sensors)
                    disk_temperature = self.disk_temperature(sensors)

                    # Memory Junction is a different sensor and cannot be
                    # substituted for a core hot-spot reading.
                    gpu_hotspot, gpu_hotspot_supported = self._extract_lhm_hotspot_metrics(flat)
                    for key, raw in flat.items():
                        if key.endswith("/voltages/vcore"):
                            cpu_vcore = self._lhm_num(raw)
                        elif key.endswith("/powers/package") and "gpu" not in key:
                            cpu_power = self._lhm_num(raw)
                        elif "/temperatures/" in key and "core (tctl/tdie)" in key:
                            cpu_temp = self._lhm_num(raw)
                        elif "nvidia" in key and key.endswith("gpu core voltage"):
                            gpu_voltage = self._lhm_num(raw)
                    lhm_gpu_metrics = self._extract_lhm_gpu_metrics(flat)
                except Exception:
                    if not endpoint_down:
                        print("[⚠️ 硬件探针] LHM Web 端点不可用；由 telemetry watchdog 负责恢复，上一次实际读数到期后留空。")
                        endpoint_down = True
                else:
                    endpoint_down = False
                    # A failed poll must not erase or renew a still-fresh reading.
                    with self.wmi_lock:
                        self._lhm_sample_monotonic = time.monotonic()
                        self.cached_wmi_temp = cpu_temp
                        self.cached_wmi_power = cpu_power
                        self.cached_cpu_vcore = cpu_vcore
                        self.cached_gpu_voltage = gpu_voltage
                        self.cached_gpu_hotspot = gpu_hotspot
                        self.cached_gpu_hotspot_supported = gpu_hotspot_supported
                        self.cached_disk_temperature = disk_temperature
                        self.cached_lhm_gpu_usage = lhm_gpu_metrics["gpu_usage"]
                        self.cached_lhm_vram_mb = lhm_gpu_metrics.get("gpu_vram_mb")
                        self.cached_lhm_gpu_core_temp = lhm_gpu_metrics["gpu_core_temp"]
                        self.cached_lhm_gpu_board_power = lhm_gpu_metrics["gpu_board_power"]
                        self.cached_lhm_clocks = {k: v for k, v in lhm_gpu_metrics.items() if k.endswith("_clock")}

                for _ in range(10):
                    if self.stop_event.is_set():
                        break
                    time.sleep(0.1)
        finally:
            # LHM 由外部 owner 管理；此处只结束本 worker 的读取线程。
            pass

    def _read_gpu_throttle_reasons(self):
        """读取驱动原因位；两种 NVML 接口均不可用时留空，保留同轮其他 GPU 读数。"""
        for fn_name in ("nvmlDeviceGetCurrentClocksEventReasons", "nvmlDeviceGetCurrentClocksThrottleReasons"):
            fn = getattr(pynvml, fn_name, None)
            if fn is None:
                continue
            try:
                return int(fn(self.gpu_handle)) & 0x7FFF
            except Exception:
                continue
        return None

    def _read_gpu_pcie_util(self):
        """收发两项都测到才计算，实测零吞吐保留为零。"""
        try:
            tx_bytes = pynvml.nvmlDeviceGetPcieThroughput(self.gpu_handle, NVML_PCIE_UTIL_TX_BYTES)
            rx_bytes = pynvml.nvmlDeviceGetPcieThroughput(self.gpu_handle, NVML_PCIE_UTIL_RX_BYTES)
            return ((tx_bytes + rx_bytes) / 64000000.0) * 100.0
        except Exception:
            return None

    def _sample_nvml_gpu_metrics(self):
        """Read actual NVML metrics. Core hotspot requires a real LHM sensor."""
        res = {
            "source_available": False,
            "gpu_usage": None, "gpu_core_voltage": None, "gpu_core_clock": None, "gpu_mem_clock": None,
            "gpu_core_temp": None, "gpu_hotspot_temp": None, "gpu_board_power": None,
            "gpu_throttling_reasons": None, "pcie_bus_utilization": None,
        }
        if not self.nvml_initialized:
            return res
        with NVML_LOCK:
            handle = self.gpu_handle

            def read(get_value, maximum):
                try:
                    return self._valid_gpu_metric(get_value(), 0.0, maximum)
                except Exception:
                    return None

            usage = read(lambda: pynvml.nvmlDeviceGetUtilizationRates(handle).gpu, 100.0)
            temperature = read(lambda: pynvml.nvmlDeviceGetTemperature(handle, 0), 120.0)
            if usage is not None or temperature is not None:
                res["gpu_usage"] = usage
                res["gpu_core_temp"] = temperature
                res["gpu_board_power"] = read(lambda: pynvml.nvmlDeviceGetPowerUsage(handle) / 1000.0, 2000.0)
                for key, clock in (("gpu_core_clock", NVML_CLOCK_GRAPHICS), ("gpu_mem_clock", NVML_CLOCK_MEM)):
                    value = read(lambda: pynvml.nvmlDeviceGetClockInfo(handle, clock), 100_000.0)
                    res[key] = int(value) if value is not None else None
                res["gpu_throttling_reasons"] = self._read_gpu_throttle_reasons()
                res["pcie_bus_utilization"] = self._read_gpu_pcie_util()
                if res["pcie_bus_utilization"] is None:
                    res["pcie_reason"] = "nvml_throughput_failed"
                res["source_available"] = usage is not None
            if usage is None or temperature is None:
                try:
                    pynvml.nvmlShutdown()
                except Exception:
                    pass
                self.nvml_initialized = False
                self.gpu_handle = None
        return res

    @realtime_thread_priority()
    def _background_pdh_loop(self):
        pdh_fail_count = 0
        last_pdh_sample_at = None
        
        while not self.stop_event.is_set():
            cpu_percents = []
            cpu_total = None
            try:
                cpu_percents = psutil.cpu_percent(interval=None, percpu=True) or []
            except Exception:
                pass

            cpu_mhz = None
            cpu_package_temp = None
            cpu_package_power = None
            system_hard_page_faults = None
            system_context_switches_rate = None
            disk_max_latency_ms = disk_busy_pct = pagefile_usage_pct = None

            if self.pdh_query:
                try:
                    if ctypes.windll.pdh.PdhCollectQueryData(self.pdh_query) == 0:
                        pdh_fail_count = 0
                        type_val = ctypes.c_ulong()
                        def get_val(h):
                            if not h: return None
                            v = PdhValue()
                            res = ctypes.windll.pdh.PdhGetFormattedCounterValue(h, 0x00000200, ctypes.byref(type_val), ctypes.byref(v))
                            return v.value if res == 0 and v.status in (0, 1) and math.isfinite(v.value) else None

                        # Processor Utility already weights busy time by processor performance.
                        # Skip the short query warm-up and any discontinuous interval.
                        collected_at = time.monotonic()
                        if last_pdh_sample_at is not None and collected_at - last_pdh_sample_at <= 5.0:
                            usage = get_val(self.h_cpu_usage)
                            if usage is not None and usage >= 0.0:
                                cpu_total = min(100.0, usage)
                        last_pdh_sample_at = collected_at

                        base_freq = get_val(self.h_base_freq)
                        perf_ratio = get_val(self.h_perf_pct)
                        if base_freq is not None and perf_ratio is not None:
                            cpu_mhz = int(base_freq * (perf_ratio / 100.0))

                        t_val = get_val(self.h_temp)
                        if t_val:
                            cpu_package_temp = (t_val / 10.0) - 273.15 if t_val > 1000 else t_val
                        
                        p_val = get_val(self.h_power)
                        if p_val:
                            cpu_package_power = p_val / 1000.0 if p_val > 1000 else p_val

                        faults = get_val(self.h_hard_faults)
                        switches = get_val(self.h_context_switches)
                        system_hard_page_faults = int(max(0, faults)) if faults is not None else None
                        system_context_switches_rate = int(max(0, switches)) if switches is not None else None

                        d_val = get_val(self.h_disk_latency)
                        if d_val is not None and d_val >= 0:
                            disk_max_latency_ms = d_val * 1000.0
                        disk_busy_pct = physical_disk_busy(ctypes.windll.pdh, self.h_disk_idle)
                        paging = get_val(self.h_pagefile)
                        pagefile_usage_pct = paging if paging is not None and 0 <= paging <= 100 else None
                    else:
                        pdh_fail_count += 1
                except Exception:
                    pdh_fail_count += 1

                if pdh_fail_count:
                    last_pdh_sample_at = None
                if pdh_fail_count >= 3:
                    print("[⚠️ 硬件探针] PDH 查询句柄连续失效，可能遭遇系统睡眠唤醒，正在尝试重建 PDH 观测引擎...")
                    try:
                        ctypes.windll.pdh.PdhCloseQuery(self.pdh_query)
                    except Exception:
                        pass
                    self.pdh_query = None
                    self._init_pdh_cppc_engine()
                    pdh_fail_count = 0
            else:
                self._init_pdh_cppc_engine()

            nvml_metrics = (
                self._sample_nvml_gpu_metrics()
                if self.nvml_initialized
                else {"source_available": False}
            )
            if not self.nvml_initialized:
                # A failed handle is retried in-process, but its unavailable
                # reading never becomes a synthetic zero sample.
                self._init_nvml()

            with self.wmi_lock:
                lhm_metrics = {
                    "gpu_usage": self.cached_lhm_gpu_usage,
                    "gpu_core_temp": self.cached_lhm_gpu_core_temp,
                    "gpu_board_power": self.cached_lhm_gpu_board_power,
                    **self.cached_lhm_clocks,
                }

            lhm_at = getattr(self, "_lhm_sample_monotonic", None)
            if lhm_at is None or time.monotonic() - lhm_at > 5.0:
                lhm_metrics = {}
            gpu_metrics_source, gpu_metrics = self._merge_gpu_metrics(
                nvml_metrics,
                lhm_metrics,
            )
            gpu_usage = gpu_metrics["gpu_usage"]
            gpu_voltage_est = gpu_metrics["gpu_core_voltage"]
            gpu_core_clock = gpu_metrics["gpu_core_clock"]
            gpu_mem_clock = gpu_metrics["gpu_mem_clock"]
            gpu_core_temp = gpu_metrics["gpu_core_temp"]
            gpu_hotspot_temp = gpu_metrics["gpu_hotspot_temp"]
            gpu_board_power = gpu_metrics["gpu_board_power"]
            gpu_throttling_reasons = gpu_metrics["gpu_throttling_reasons"]
            pcie_bus_utilization = gpu_metrics["pcie_bus_utilization"]
            self._update_gpu_render_gate(gpu_metrics_source, gpu_usage)

            with self.pdh_lock:
                self._pdh_sample_monotonic = time.monotonic()
                self.cached_pdh_data["cpu_mhz"] = cpu_mhz
                self.cached_pdh_data["cpu_package_temp"] = cpu_package_temp
                self.cached_pdh_data["cpu_package_power"] = cpu_package_power
                self.cached_pdh_data["system_hard_page_faults"] = system_hard_page_faults
                self.cached_pdh_data["system_context_switches_rate"] = system_context_switches_rate
                self.cached_pdh_data["disk_max_latency_ms"] = disk_max_latency_ms
                self.cached_pdh_data["disk_busy_pct"] = disk_busy_pct
                self.cached_pdh_data["pagefile_usage_pct"] = pagefile_usage_pct
                
                self.cached_pdh_data["cpu_percents"] = cpu_percents
                self.cached_pdh_data["cpu_total_usage"] = cpu_total
                
                self.cached_pdh_data["gpu_usage"] = gpu_usage
                self.cached_pdh_data["gpu_metrics_source"] = gpu_metrics_source
                self.cached_pdh_data["gpu_core_voltage"] = gpu_voltage_est
                self.cached_pdh_data["gpu_core_clock"] = gpu_core_clock
                self.cached_pdh_data["gpu_mem_clock"] = gpu_mem_clock
                self.cached_pdh_data["gpu_core_temp"] = gpu_core_temp
                self.cached_pdh_data["gpu_hotspot_temp"] = gpu_hotspot_temp
                self.cached_pdh_data["gpu_board_power"] = gpu_board_power
                self.cached_pdh_data["gpu_throttling_reasons"] = gpu_throttling_reasons
                self.cached_pdh_data["pcie_bus_utilization"] = pcie_bus_utilization
                self.cached_pdh_data["pcie_reason"] = nvml_metrics.get("pcie_reason")
            
            for _ in range(10):
                if self.stop_event.is_set():
                    break
                time.sleep(0.1)

    @staticmethod
    def _get_commit_charge_gb():
        # 真实"提交内存"(Committed Bytes，与任务管理器"已提交"一致) = 提交上限 - 可提交余量。
        # 旧实现误用 swap_memory().used(仅页面文件占用)，严重偏小且语义错误。
        try:
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]
            m = MEMORYSTATUSEX()
            m.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                return max(0.0, (m.ullTotalPageFile - m.ullAvailPageFile) / (1024 ** 3))
        except Exception:
            pass
        return 0.0

    def reset_disk_io_baseline(self):
        """Clear previous physical disk counter state (e.g., on sleep/resume)."""
        self._disk_io_prev = None

    def _sample_physical_disk_io(self, now_monotonic=None):
        """Sample host-wide physical disk read/write rates in MiB/s.

        Uses Windows IOCTL_DISK_PERFORMANCE counters via psutil across all
        physical disks (excludes file-system page-cache hits and pipe IPC).
        Returns (None, None) on the first sample, counter wrap/drop, invalid
        dt (<= 0 or > 30s), or any read failure; never emits negatives/spikes.
        """
        try:
            counters = psutil.disk_io_counters(perdisk=False, nowrap=False)
            now = time.perf_counter() if now_monotonic is None else float(now_monotonic)
        except Exception:
            self._disk_io_prev = None
            return None, None

        if counters is None or not math.isfinite(now):
            self._disk_io_prev = None
            return None, None

        try:
            read_bytes = int(counters.read_bytes)
            write_bytes = int(counters.write_bytes)
        except (AttributeError, TypeError, ValueError, OverflowError):
            self._disk_io_prev = None
            return None, None

        if read_bytes < 0 or write_bytes < 0:
            self._disk_io_prev = None
            return None, None

        prev = getattr(self, "_disk_io_prev", None)
        self._disk_io_prev = (now, read_bytes, write_bytes)
        if prev is None:
            return None, None

        prev_ts, prev_read, prev_write = prev
        dt = now - prev_ts
        if not math.isfinite(dt) or dt <= 0.0 or dt > self.DISK_IO_MAX_DT_SECONDS:
            return None, None

        delta_read = read_bytes - prev_read
        delta_write = write_bytes - prev_write
        if delta_read < 0 or delta_write < 0:
            return None, None

        read_mb_s = delta_read / dt / 1048576.0
        write_mb_s = delta_write / dt / 1048576.0
        if not (math.isfinite(read_mb_s) and math.isfinite(write_mb_s)):
            return None, None
        return read_mb_s, write_mb_s

    def _game_frame_histogram(self, source, rtss_fps, is_presentmon, quality=None, game=False):
        def reject(reason):
            if quality is not None:
                quality["game_frame_reject_reason"] = reason

        wall, qpc = datetime.datetime.now(datetime.timezone.utc), time.perf_counter()
        app = self._normalize_presentmon_application(self.active_foreground_app)
        source_app = self._normalize_presentmon_application(source['exe']) if source else ""
        foreground_match = source and source['foreground_match'] and app and app == source_app
        desktop_renderer = source and (source['exe'] or '').casefold() in self.RTSS_DESKTOP_RENDERERS
        # Wallpaper pauses across switches. Preserve FPS evidence, but neither
        # the ring nor the last-frame reciprocal can supply a reliable peak.
        if desktop_renderer and not game and quality is not None:
            quality["frame_peak_excluded"] = "desktop_renderer"
        key = (source['pid'], source_app) if foreground_match or (desktop_renderer and not is_presentmon) else None
        ring = rtss_fps.get('frame_ring') if key and rtss_fps and not is_presentmon else None
        if ring and "read_clock" in rtss_fps:
            wall, qpc = rtss_fps["read_clock"]
        previous = self._rtss_frame_boundary
        self._rtss_frame_boundary = (key, wall, qpc, ring[:2]) if ring else None

        with self.lock:
            frames = self._presentmon_frames
            if not key or not is_presentmon or not self._presentmon_qpc_frequency:
                self._presentmon_frames = None
            elif (not frames or frames.key != key or frames.reject_reason
                  or abs((wall - frames.wall).total_seconds() - (qpc - frames.qpc)) > 0.25):
                self._presentmon_frames = PresentMonFrames(key, wall, qpc)
                if not frames or frames.key != key:
                    return reject("presentmon_baseline")
                return reject(frames.reject_reason or "presentmon_clock_skew")
            elif frames.last is not None and 0 <= qpc - frames.last <= 2:
                return frames.drain()
            elif frames.count:
                self._presentmon_frames = PresentMonFrames(key, wall, qpc)
                return reject("presentmon_time_out_of_range")
            else:
                return None

        if not key:
            if source and source["foreground_match"]:
                return reject("foreground_name_mismatch" if app and source_app else "foreground_name_missing")
            return None
        if is_presentmon:
            return reject("presentmon_clock_unavailable")
        if not ring:
            return reject("rtss_ring_missing")
        if not previous:
            return reject("rtss_baseline")
        if previous[0] != key:
            return reject("rtss_source_changed")
        _, start, previous_qpc, cursor = previous
        elapsed = qpc - previous_qpc
        if not 0 < elapsed <= 2 or wall <= start:
            return reject("rtss_interval_out_of_range")
        if abs(elapsed - (wall - start).total_seconds()) > 0.25:
            return reject("rtss_clock_skew")
        bins, reason = rtss_delta(cursor, ring)
        if reason in ("rtss_counter_reset", "rtss_cursor_mismatch"):
            return reject(reason)
        return histogram(start, wall, "rtss", elapsed, (ring[0] - cursor[0]) & 0xffffffff, bins, reason)

    def _foreground_game(self, quality, now):
        """Identify the foreground run without catalog I/O on the hardware thread."""
        pid, app = self.active_foreground_pid, self.active_foreground_app
        self._overlay_probe = (now, pid, app)
        if not pid or not app:
            self._game_segment = None
            return False
        key = pid, self._normalize_presentmon_application(app)
        observation = self._overlay_observation
        if not observation or observation[0] != key:
            self._game_segment = None
            quality["fps_identity_pending"] = True
            return False
        if not observation[1]:
            self._game_segment = None
            return False
        # A brief switch away and back can leave the same PID at consecutive hardware ticks.
        if self._game_segment is not observation:
            self._game_segment = observation
            self._rtss_frame_boundary = None
            self._game_rates.samples.clear()
            with self.lock:
                self._presentmon_frames = None
                self.app_windows.pop(key, None)
                self.app_last_update.pop(key, None)
        return True

    def collect_hardware_snapshot(self, foreground_app_name, foreground_pid=None, *, rtss=...):
        self.active_foreground_app = foreground_app_name if foreground_app_name else ""
        self.active_foreground_pid = (
            self._parse_presentmon_process_id(foreground_pid)
            if foreground_pid is not None
            else self._read_foreground_pid()
        )
        now_ts = time.monotonic()
        dt = max(0.001, now_ts - self.last_ts)
        self.last_ts = now_ts
        
        with self.pdh_lock:
            pdh_at = getattr(self, "_pdh_sample_monotonic", None)
            cpu_mhz = self.cached_pdh_data["cpu_mhz"]
            cpu_package_temp = self.cached_pdh_data["cpu_package_temp"]
            cpu_package_power = self.cached_pdh_data["cpu_package_power"]
            system_hard_page_faults = self.cached_pdh_data["system_hard_page_faults"]
            system_context_switches_rate = self.cached_pdh_data["system_context_switches_rate"]
            disk_max_latency_ms = self.cached_pdh_data["disk_max_latency_ms"]
            disk_busy_pct = self.cached_pdh_data.get("disk_busy_pct")
            pagefile_usage_pct = self.cached_pdh_data.get("pagefile_usage_pct")
            
            cpu_percents = self.cached_pdh_data["cpu_percents"]
            cpu_total = self.cached_pdh_data["cpu_total_usage"]
            
            gpu_usage = self.cached_pdh_data["gpu_usage"]
            gpu_metrics_source = self.cached_pdh_data.get("gpu_metrics_source")
            gpu_core_voltage = self.cached_pdh_data["gpu_core_voltage"]
            gpu_core_clock = self.cached_pdh_data["gpu_core_clock"]
            gpu_mem_clock = self.cached_pdh_data["gpu_mem_clock"]
            gpu_core_temp = self.cached_pdh_data["gpu_core_temp"]
            gpu_hotspot_temp = self.cached_pdh_data["gpu_hotspot_temp"]
            gpu_board_power = self.cached_pdh_data["gpu_board_power"]
            gpu_throttling_reasons = self.cached_pdh_data["gpu_throttling_reasons"]
            pcie_bus_utilization = self.cached_pdh_data["pcie_bus_utilization"]
            pcie_reason = self.cached_pdh_data.get("pcie_reason")

        with self.wmi_lock:
            lhm_at = getattr(self, "_lhm_sample_monotonic", None)
            lhm_temp = self.cached_wmi_temp
            lhm_power = self.cached_wmi_power
            cpu_vcore = self.cached_cpu_vcore
            lhm_gpu_voltage = self.cached_gpu_voltage
            lhm_vram = getattr(self, "cached_lhm_vram_mb", None)
            lhm_gpu_hotspot = self.cached_gpu_hotspot
            lhm_hotspot_supported = getattr(self, "cached_gpu_hotspot_supported", None)
            disk_temperature = getattr(self, "cached_disk_temperature", None)

        # Only real package / hotspot sensors can populate these fields.
        # ACPI thermal zones and whole-machine power are not CPU package data.
        lhm_age = None if lhm_at is None else max(0.0, now_ts - lhm_at)
        pdh_age = None if pdh_at is None else max(0.0, now_ts - pdh_at)
        lhm_fresh = lhm_age is not None and lhm_age <= 5.0
        cpu_package_temp = lhm_temp if lhm_fresh else None
        cpu_package_power = lhm_power if lhm_fresh else None
        gpu_core_voltage = lhm_gpu_voltage if lhm_fresh else None
        gpu_hotspot_temp = lhm_gpu_hotspot if lhm_fresh else None
        if not lhm_fresh:
            cpu_vcore = None
        if pdh_age is None or pdh_age > 5.0:
            disk_max_latency_ms = None
            disk_busy_pct = pagefile_usage_pct = None
            cpu_mhz = cpu_total = None
            cpu_percents = []
            system_hard_page_faults = system_context_switches_rate = None
            gpu_usage = gpu_core_clock = gpu_mem_clock = gpu_core_temp = gpu_board_power = None
            pcie_bus_utilization, pcie_reason = None, "gpu_sample_stale"
        # Bounded self-only cost measurement, not another monitoring process.
        observer = getattr(self, "_observer_metrics", {})
        if now_ts - getattr(self, "_observer_at", 0.0) >= 5.0:
            try:
                process = psutil.Process()
                times = process.cpu_times()
                cpu_seconds = times.user + times.system
                previous = getattr(self, "_observer_cpu", None)
                elapsed = now_ts - getattr(self, "_observer_at", now_ts)
                observer = {
                    "main_cpu_core_pct": None if previous is None or elapsed <= 0 else max(0.0, 100.0 * (cpu_seconds-previous) / elapsed),
                    "main_working_set_mib": process.memory_info().rss / 1048576.0,
                }
                self._observer_cpu = cpu_seconds
                self._observer_at = now_ts
                self._observer_metrics = observer
            except Exception:
                observer = {}
        measurement_quality = {
            "contract": 2,
            "cpu_package_source": "lhm" if lhm_fresh else "unavailable",
            "gpu_hotspot_source": (
                "lhm" if gpu_hotspot_temp is not None else
                "unsupported" if lhm_fresh and lhm_hotspot_supported is False else
                "unavailable"
            ),
            "lhm_age_seconds": None if lhm_age is None else round(lhm_age, 3),
            "gpu_vram_mb": lhm_vram if lhm_fresh else None,
            "pdh_age_seconds": None if pdh_age is None else round(pdh_age, 3),
            "disk_source": "pdh" if disk_max_latency_ms is not None else "unavailable",
            "fps_current_semantics": "latest_frame_reciprocal",
            "observer_scope": "main_process_only",
            "main_cpu_core_pct": observer.get("main_cpu_core_pct"),
            "main_working_set_mib": observer.get("main_working_set_mib"),
        }
        if pcie_bus_utilization is None:
            measurement_quality["pcie_reason"] = pcie_reason or "nvml_unavailable"

        ccd0_load = None
        ccd1_load = None
        try:
            if len(cpu_percents) >= 32:
                ccd0_load = sum(cpu_percents[0:16]) / 16.0
                ccd1_load = sum(cpu_percents[16:32]) / 16.0
                is_rendering = any(x in self.active_foreground_app.lower() for x in ["game", "steam", "dx11", "dx12", "vk"])
                if is_rendering and ccd1_load > 40.0 and ccd0_load < 5.0:
                    print(f"[{datetime.datetime.now().strftime('%X')} ⚠️ 调度警报] 9950X3D 调度失重！")
        except Exception: 
            pass

        # psutil 7.2.2 frees its Windows CPU-statistics buffer before reading
        # ContextSwitches/SystemCalls.  Use the localized-safe PDH rate instead.
        ctx_rate = int(max(0, system_context_switches_rate)) if system_context_switches_rate is not None else None
        
        ram_pct = psutil.virtual_memory().percent
        commit_gb = self._get_commit_charge_gb()
        disk_read_mb_s = disk_write_mb_s = None
        try:
            disk_read_mb_s, disk_write_mb_s = self._sample_physical_disk_io()
        except Exception:
            disk_read_mb_s = disk_write_mb_s = None

        system_dpc_latency = self.dpc_checker.get_latency_us()

        current_fps = average_fps = one_percent_low_fps = frametime_ms = frametime_jitter = None
        game = self._foreground_game(measurement_quality, now_ts)
        if rtss is ...:
            rtss_fps = self._read_rtss_fps_snapshot(self.active_foreground_pid)
            rtss_mapping_available = self._rtss_mapping_available
        else:
            rtss_fps, rtss_mapping_available = rtss or (None, False)
        frame_source = rtss_fps['frame_source'] if rtss_fps else None
        if game and frame_source and (not rtss_fps.get('frame_ring') or not frame_source['foreground_match']
                or self._normalize_presentmon_application(frame_source['exe'])
                != self._normalize_presentmon_application(self.active_foreground_app)):
            rtss_fps = frame_source = None
        frametimes = []
        native = bool(frame_source and frame_source['foreground_match'])
        if native:
            with self._fps_state_lock:
                self._rtss_frame_seen_monotonic = now_ts
                self._rtss_frame_seen_pid = frame_source['pid']
                self._presentmon_error = None
        else:
            frametimes = self._select_presentmon_window(
                self.active_foreground_app,
                self.active_foreground_pid,
            )
        if frametimes:
            sorted_ft = sorted(frametimes)
            low_99_idx = min(len(sorted_ft) - 1, int(len(sorted_ft) * 0.99))
            ft = frametimes[-1]

            current_fps = 1000.0 / ft
            one_percent_low_fps = 1000.0 / sorted_ft[low_99_idx]
            if len(frametimes) >= 2:
                average_fps = 1000.0 / (sum(frametimes) / len(frametimes))
            frametime_ms = ft
            frametime_jitter = abs(frametimes[-1] - frametimes[-2]) if len(frametimes) > 1 else 0.0
        elif rtss_fps:
            current_fps = rtss_fps["current_fps"]
            average_fps = rtss_fps["average_fps"]
            one_percent_low_fps = rtss_fps["one_percent_low_fps"]
            frametime_ms = rtss_fps["frametime_ms"]
            frametime_jitter = rtss_fps["frametime_jitter"]
        if frametimes or (game and not frame_source):
            frame_source = dict(pid=self.active_foreground_pid,
                exe=self.active_foreground_app.replace('\\', '/').rsplit('/', 1)[-1], foreground_match=True)
        measurement_quality['fps_average_frames'] = (
            len(frametimes) if frametimes else (rtss_fps or {}).get("fps_average_frames", 0))
        measurement_quality['frame_source'] = frame_source
        use_presentmon = bool(frametimes) or (game and not rtss_fps)
        game_histogram = self._game_frame_histogram(frame_source, rtss_fps, use_presentmon, measurement_quality, game)
        if game:
            if self._game_segment is not self._overlay_observation:
                game_histogram = None
                measurement_quality["game_frame_reject_reason"] = "foreground_changed"
            self._game_rates.update(measurement_quality, game_histogram)
            if game_histogram and (not game_histogram["frame_count"] or game_histogram.get("timing_reject_reason")):
                one_percent_low_fps = frametime_jitter = None
            sampled = (datetime.datetime.fromisoformat(game_histogram["end"]).timestamp()
                       if game_histogram else time.time())
            self._overlay_sample = (self._game_segment, sampled, measurement_quality["game_displayed_fps"],
                                    measurement_quality.get("game_fps_10s"), one_percent_low_fps)
            self._overlay_ready.set()
        if game_histogram is not None:
            measurement_quality['game_frame_histogram'] = game_histogram

        with self._fps_state_lock:
            gate_started = self._render_gate_started_monotonic
            presentmon_started = self._presentmon_started_monotonic
            presentmon_error = self._presentmon_error
        presentmon_frame = bool(frametimes) or (not rtss_fps and measurement_quality.get("game_displayed_fps") is not None)
        fps_capture_status, fps_capture_detail = self._resolve_fps_capture_state(
            rtss_mapping_available=rtss_mapping_available,
            rtss_has_frame=bool(rtss_fps and not frametimes),
            source_available=(
                gpu_metrics_source in {"nvml", "lhm"} and gpu_usage is not None
            ),
            render_active=self._render_active() or game,
            presentmon_has_frame=presentmon_frame,
            started_monotonic=(
                presentmon_started
                if presentmon_started is not None
                else gate_started
            ),
            now_monotonic=now_ts,
            error_detail=presentmon_error,
        )
        if fps_capture_status == "active" and presentmon_frame:
            fps_capture_detail = (
                "presentmon_foreground_frame"
            )
        elif rtss is None and not presentmon_frame:
            fps_capture_status, fps_capture_detail = "source_unavailable", "rtss_read_timeout"

        empty_frame = None if rtss is None else 0.0
        net_metrics = self.network_metrics
        return {
            "current_fps": current_fps if current_fps is not None else empty_frame,
            "average_fps": average_fps if average_fps is not None else empty_frame,
            "one_percent_low_fps": one_percent_low_fps if game or one_percent_low_fps is not None else empty_frame,
            "frametime_ms": frametime_ms if frametime_ms is not None else empty_frame,
            "frametime_jitter": frametime_jitter if game or frametime_jitter is not None else empty_frame,
            
            "cpu_total_usage": cpu_total,
            "cpu_vcore_voltage": cpu_vcore,   # LHM 主板真实 Vcore；不可用时写 NULL，绝不伪造
            "cpu_clock_mhz": cpu_mhz,
            "cpu_package_temp": cpu_package_temp,
            "cpu_package_power": cpu_package_power, 
            "system_dpc_latency": system_dpc_latency,
            "system_context_switches": ctx_rate, 
            "system_ram_usage_pct": ram_pct,
            "system_commit_size_gb": commit_gb, 
            "system_hard_page_faults": system_hard_page_faults,
            "gpu_usage": gpu_usage,
            "gpu_core_voltage": gpu_core_voltage,   # LHM(NVAPI) NVIDIA GPU 真实核心电压；不可用时写 NULL
            "gpu_core_clock": gpu_core_clock,
            "gpu_mem_clock": gpu_mem_clock,
            "gpu_core_temp": gpu_core_temp,
            "gpu_hotspot_temp": gpu_hotspot_temp,
            "gpu_board_power": gpu_board_power,
            "gpu_throttling_reasons": gpu_throttling_reasons,
            "pcie_bus_utilization": pcie_bus_utilization,
            "fps_capture_status": fps_capture_status,
            "fps_capture_detail": fps_capture_detail,
            "disk_max_latency_ms": disk_max_latency_ms,
            "disk_busy_pct": disk_busy_pct,
            "disk_temperature_c": disk_temperature if lhm_fresh else None,
            "disk_read_mb_s": disk_read_mb_s,
            "disk_write_mb_s": disk_write_mb_s,
            "pagefile_usage_pct": pagefile_usage_pct,
            "measurement_quality": measurement_quality,
            "network_ping_ms": net_metrics["ping_ms"],
            "is_packet_loss": net_metrics["packet_loss"],
            "network_jitter": net_metrics["jitter"],
            "cpu_ccd0_usage": ccd0_load,
            "cpu_ccd1_usage": ccd1_load
        }

    def stamp_sample(self, data):
        self._collector_sample_seq = getattr(self, "_collector_sample_seq", 0) + 1
        data["collector_instance_id"] = getattr(self, "_collector_instance_id", None)
        data["collector_sample_seq"] = self._collector_sample_seq

    async def write_to_db(self, pool, data, timestamp=None, *, following=()):
        if timestamp is None:
            timestamp = datetime.datetime.now(datetime.timezone.utc)
            
        if (data.get("measurement_quality") or {}).get("source") == "windows_startup_counters":
            async with pool.acquire() as conn:
                await conn.execute("""INSERT INTO public.fact_system_hardware
                    ("timestamp",cpu_total_usage,system_ram_usage_pct,measurement_quality,
                     collector_instance_id,collector_sample_seq,fps_capture_status,fps_capture_detail)
                    VALUES ($1,$2,$3,$4,$5,$6,'source_unavailable','startup_counters')
                    ON CONFLICT ("timestamp") DO NOTHING""",
                    timestamp, data["cpu_total_usage"], data["system_ram_usage_pct"],
                    json.dumps(data["measurement_quality"]), data["collector_instance_id"], data["collector_sample_seq"])
            return
        query = """
            INSERT INTO public.fact_system_hardware 
            ("timestamp", current_fps, average_fps, one_percent_low_fps, frametime_ms, frametime_jitter,
             fps_capture_status, fps_capture_detail,
             cpu_total_usage, cpu_vcore_voltage, cpu_clock_mhz, cpu_package_temp, cpu_package_power, 
             system_dpc_latency, system_context_switches, gpu_usage, gpu_core_voltage, gpu_core_clock, gpu_mem_clock, 
             gpu_core_temp, gpu_hotspot_temp, gpu_board_power, gpu_throttling_reasons, pcie_bus_utilization,
             system_ram_usage_pct, system_commit_size_gb, system_hard_page_faults, disk_max_latency_ms,
             network_ping_ms, is_packet_loss, network_jitter, cpu_ccd0_usage, cpu_ccd1_usage,
             measurement_quality, collector_instance_id, collector_sample_seq,
             disk_busy_pct, disk_temperature_c, pagefile_usage_pct,
             disk_read_mb_s, disk_write_mb_s)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20, $21, $22, $23, $24, $25, $26, $27, $28, $29, $30, $31, $32, $33, $34, $35, $36, $37, $38, $39, $40, $41)
            ON CONFLICT ("timestamp") DO NOTHING;
        """
        head = self._hardware_args(timestamp, data)
        batch = None
        if following:
            try:
                batch = [head] + [self._hardware_args(at, row) for at, row in following]
            except (KeyError, TypeError, ValueError, OverflowError):
                # A malformed later sample must not block the valid head.
                pass
        async with pool.acquire() as conn:
            if batch:
                await conn.executemany(query, batch)
                return len(batch)
            await conn.execute(query, *head)
            return 1

    def _hardware_args(self, timestamp, data):
        if "collector_sample_seq" not in data:
            self.stamp_sample(data)
        ccd0_load = data.get("cpu_ccd0_usage", 0.0)
        ccd1_load = data.get("cpu_ccd1_usage", 0.0)
        fps_capture_status = data.get("fps_capture_status", "source_unavailable")
        fps_capture_detail = data.get("fps_capture_detail", "gpu_source_unavailable")
        return (
            timestamp, data["current_fps"], data["average_fps"], data["one_percent_low_fps"],
            data["frametime_ms"], data["frametime_jitter"], fps_capture_status, fps_capture_detail,
            data["cpu_total_usage"], data["cpu_vcore_voltage"], data["cpu_clock_mhz"],
            data["cpu_package_temp"], data["cpu_package_power"], data["system_dpc_latency"],
            data["system_context_switches"], data["gpu_usage"], data["gpu_core_voltage"],
            data["gpu_core_clock"], data["gpu_mem_clock"], data["gpu_core_temp"],
            data["gpu_hotspot_temp"], data["gpu_board_power"], data["gpu_throttling_reasons"],
            data["pcie_bus_utilization"], data["system_ram_usage_pct"], data["system_commit_size_gb"],
            data["system_hard_page_faults"], data["disk_max_latency_ms"], data["network_ping_ms"],
            1 if data["is_packet_loss"] else 0, data["network_jitter"], ccd0_load, ccd1_load,
            json.dumps(data.get("measurement_quality", {}), allow_nan=False),
            data["collector_instance_id"], data["collector_sample_seq"],
            data.get("disk_busy_pct"), data.get("disk_temperature_c"), data.get("pagefile_usage_pct"),
            data.get("disk_read_mb_s"), data.get("disk_write_mb_s")
        )

    def terminate(self):
        with self._presentmon_process_condition:
            self.stop_event.set()
            self._presentmon_process_condition.notify_all()
        self.dpc_checker.stop()
        if getattr(self, "overlay_thread", None):
            self.overlay_thread.join(timeout=1.0)
        if hasattr(self, 'presentmon_thread') and self.presentmon_thread:
            try:
                self.presentmon_thread.join(timeout=2.0)
            except Exception:
                pass
        # join 只用于尽快回收线程，不作为安全门。真正的门是启动/claim 事务归零：
        # stop 已在同一 Condition 下发布，因此不会再产生新的合法启动预约。
        with self._presentmon_process_condition:
            while self._presentmon_claims_inflight:
                self._presentmon_process_condition.wait()
        if hasattr(self, 'presentmon_process'):
            self._stop_owned_presentmon_process(timeout=1.0)
        # A force-killed owner process can leave the named ETW session behind.
        # This helper targets only our session and is idempotent per boundary.
        if self.presentmon_process is None:
            self._cleanup_presentmon_session_once()
        
        if hasattr(self, 'pdh_thread') and self.pdh_thread:
            try:
                self.pdh_thread.join(timeout=1.0)
            except Exception:
                pass
            self.pdh_thread = None

        if self.nvml_initialized:
            with NVML_LOCK:
                try:
                    pynvml.nvmlShutdown()
                except Exception:
                    pass
                self.nvml_initialized = False
                self.gpu_handle = None
