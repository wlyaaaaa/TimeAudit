# -*- coding: utf-8 -*-
import warnings
warnings.filterwarnings("ignore", category=FutureWarning)

import subprocess
import threading
import datetime
import asyncio
import time
import psutil
import re
import os
import stat
import ctypes
from collections import deque
from itertools import islice
from ctypes import wintypes

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
advapi32 = ctypes.windll.advapi32
wintrust_dll = ctypes.windll.wintrust

kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, 
    ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE
]
kernel32.CreateFileW.restype = wintypes.HANDLE

kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE

kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.GetExitCodeProcess.restype = wintypes.BOOL
kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
kernel32.GetProcessTimes.restype = wintypes.BOOL
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                              ctypes.POINTER(wintypes.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

TOKEN_QUERY = 0x0008
TokenElevation = 20
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

class TOKEN_ELEVATION(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wintypes.DWORD)]

class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

WINTRUST_ACTION_GENERIC_VERIFY_V2 = GUID(
    0x00AAC56B, 0xCD44, 0x11D0, (ctypes.c_ubyte * 8)(0x8C, 0xC2, 0x00, 0xC0, 0x4F, 0xC2, 0x95, 0xEE)
)

class WINTRUST_FILE_INFO(ctypes.Structure):
    _fields_ = [
        ("cbStruct", wintypes.DWORD), ("pcwszFilePath", wintypes.LPCWSTR),
        ("hFile", wintypes.HANDLE), ("pgKnownSubject", ctypes.c_void_p),
    ]

class WINTRUST_DATA(ctypes.Structure):
    _fields_ = [
        ("cbStruct", wintypes.DWORD), ("pPolicyCallbackData", ctypes.c_void_p), ("pSIPClientData", ctypes.c_void_p),
        ("dwUIChoice", wintypes.DWORD), ("fdwRevocationChecks", wintypes.DWORD), ("dwUnionChoice", wintypes.DWORD),
        ("pFile", ctypes.POINTER(WINTRUST_FILE_INFO)), ("dwStateAction", wintypes.DWORD), ("hWVTStateData", wintypes.HANDLE),
        ("pwszURLReference", wintypes.LPCWSTR), ("dwProvFlags", wintypes.DWORD), ("dwUIContext", wintypes.DWORD),
        ("pSignatureSettings", ctypes.c_void_p),
    ]

WTD_UI_NONE = 2
WTD_REVOKE_NONE = 0
WTD_CHOICE_FILE = 1
WTD_STATEACTION_VERIFY = 1
WTD_STATEACTION_CLOSE = 2

wintrust_dll.WinVerifyTrust.argtypes = [wintypes.HWND, ctypes.c_void_p, ctypes.c_void_p]
wintrust_dll.WinVerifyTrust.restype = wintypes.LONG

wintrust_dll.CryptCATAdminAcquireContext.argtypes = [ctypes.POINTER(wintypes.HANDLE), ctypes.c_void_p, wintypes.DWORD]
wintrust_dll.CryptCATAdminAcquireContext.restype = wintypes.BOOL

wintrust_dll.CryptCATAdminCalcHashFromFileHandle.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p, wintypes.DWORD]
wintrust_dll.CryptCATAdminCalcHashFromFileHandle.restype = wintypes.BOOL

wintrust_dll.CryptCATAdminEnumCatalogFromHash.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
wintrust_dll.CryptCATAdminEnumCatalogFromHash.restype = wintypes.HANDLE

wintrust_dll.CryptCATAdminReleaseCatalogContext.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.DWORD]
wintrust_dll.CryptCATAdminReleaseCatalogContext.restype = wintypes.BOOL

wintrust_dll.CryptCATAdminReleaseContext.argtypes = [wintypes.HANDLE, wintypes.DWORD]
wintrust_dll.CryptCATAdminReleaseContext.restype = wintypes.BOOL

SIGNATURE_LOCK = threading.Lock()
SIGNATURE_CACHE = {}
MAX_SIGNATURE_CACHE_SIZE = 5000
LIFECYCLE_PROGRESS_TIMEOUT_SEC = 60.0
EVENT_WRITE_TIMEOUT_SEC = 15.0
EVENT_BATCH_SIZE = 128
CONNECTION_TIMEOUT_SEC = 5.0
INSERT_LIFECYCLE_EVENT = """
    INSERT INTO public.fact_process_lifecycle_events
    (event_timestamp, process_key, os_pid, event_type, process_lifetime, exit_code)
    VALUES ($1, $2, $3, $4, $5, $6)
    ON CONFLICT (event_timestamp, process_key, event_type, os_pid) DO NOTHING;
"""

def check_process_elevation(pid):
    h_process, h_token = None, None
    try:
        h_process = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h_process:
            h_process = kernel32.OpenProcess(0x0400, False, pid)
            if not h_process:
                return -1
        
        h_token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(h_process, TOKEN_QUERY, ctypes.byref(h_token)):
            return -1
        
        elevation = TOKEN_ELEVATION()
        needed = wintypes.DWORD()
        if advapi32.GetTokenInformation(h_token, TokenElevation, ctypes.byref(elevation), ctypes.sizeof(elevation), ctypes.byref(needed)):
            return 1 if elevation.TokenIsElevated else 0
        return -2
    except Exception:
        return -2
    finally:
        if h_token: kernel32.CloseHandle(h_token)
        if h_process: kernel32.CloseHandle(h_process)

def check_embedded_signature(filepath):
    try:
        file_info = WINTRUST_FILE_INFO(cbStruct=ctypes.sizeof(WINTRUST_FILE_INFO), pcwszFilePath=filepath, hFile=None, pgKnownSubject=None)
        win_trust_data = WINTRUST_DATA(
            cbStruct=ctypes.sizeof(WINTRUST_DATA), pPolicyCallbackData=None, pSIPClientData=None,
            dwUIChoice=WTD_UI_NONE, fdwRevocationChecks=WTD_REVOKE_NONE, dwUnionChoice=WTD_CHOICE_FILE,
            pFile=ctypes.pointer(file_info), dwStateAction=WTD_STATEACTION_VERIFY, hWVTStateData=None,
            pwszURLReference=None, dwProvFlags=0x00000010 | 0x00000004, dwUIContext=0, pSignatureSettings=None
        )
        res = wintrust_dll.WinVerifyTrust(None, ctypes.byref(WINTRUST_ACTION_GENERIC_VERIFY_V2), ctypes.byref(win_trust_data))
        win_trust_data.dwStateAction = WTD_STATEACTION_CLOSE
        wintrust_dll.WinVerifyTrust(None, ctypes.byref(WINTRUST_ACTION_GENERIC_VERIFY_V2), ctypes.byref(win_trust_data))
        return 1 if res == 0 else (0 if res in (-2146762496, 0x800B0100) else -1)
    except Exception:
        return -2

def check_catalog_signature(filepath):
    GENERIC_READ = 0x80000000
    FILE_SHARE_READ = 0x00000001
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x80
    
    hFile = kernel32.CreateFileW(filepath, GENERIC_READ, FILE_SHARE_READ, None, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)
    # 【修复】64 位 Python 下 CreateFileW 失败返回 INVALID_HANDLE_VALUE(-1)，经 c_void_p 还原为无符号
    # 0xFFFFFFFFFFFFFFFF；它既不等于 -1 也不等于 32 位的 0xFFFFFFFF。漏判会拿无效句柄继续调用并泄露。
    if not hFile or hFile in (-1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
        return -1
    
    ctx = wintypes.HANDLE()
    if not wintrust_dll.CryptCATAdminAcquireContext(ctypes.byref(ctx), None, 0):
        kernel32.CloseHandle(hFile)
        return -1
    
    try:
        hash_size = wintypes.DWORD(0)
        wintrust_dll.CryptCATAdminCalcHashFromFileHandle(hFile, ctypes.byref(hash_size), None, 0)
        if hash_size.value == 0:
            return -1
        
        hash_buf = (ctypes.c_byte * hash_size.value)()
        if not wintrust_dll.CryptCATAdminCalcHashFromFileHandle(hFile, ctypes.byref(hash_size), hash_buf, 0):
            return -1
        
        hCatInfo = wintrust_dll.CryptCATAdminEnumCatalogFromHash(ctx, hash_buf, hash_size.value, 0, None)
        if hCatInfo:
            wintrust_dll.CryptCATAdminReleaseCatalogContext(ctx, hCatInfo, 0)
            return 1
        return 0
    except Exception:
        return -2
    finally:
        wintrust_dll.CryptCATAdminReleaseContext(ctx, 0)
        kernel32.CloseHandle(hFile)

def check_file_signature(filepath):
    try:
        info = os.stat(filepath) if filepath else None
    except OSError:
        return -1
    if info is None or not stat.S_ISREG(info.st_mode):
        return -1

    identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    with SIGNATURE_LOCK:
        cached = SIGNATURE_CACHE.get(filepath)
        if cached and cached[0] == identity:
            return cached[1]
    
    status = check_embedded_signature(filepath)
    if status == 0:
        status = check_catalog_signature(filepath)
            
    with SIGNATURE_LOCK:
        if len(SIGNATURE_CACHE) >= MAX_SIGNATURE_CACHE_SIZE:
            SIGNATURE_CACHE.clear()
        SIGNATURE_CACHE[filepath] = (identity, status)
    return status

def unknown_executable_path(process_name):
    raw_name = str(process_name or "").strip().replace("/", "\\")
    base_name = os.path.basename(raw_name) or "Unknown.exe"
    if base_name in (".", ".."):
        base_name = "Unknown.exe"
    return f"<unknown>\\{base_name}"

def sanitize_command_line(process_name, cmdline):
    if not cmdline: return ""
    proc_lower = process_name.lower()
    if any(x in proc_lower for x in ["chrome", "msedge", "browser"]):
        cmdline = re.sub(r'--mojo-platform-channel-handle=\d+', '--mojo-platform-channel-handle=<handle>', cmdline)
        cmdline = re.sub(r'--renderer-client-id=\d+', '--renderer-client-id=<client-id>', cmdline)
        cmdline = re.sub(r'--field-trial-handle=[\d,a-zA-Z]+', '--field-trial-handle=<handle>', cmdline)
        cmdline = re.sub(r'--metrics-shmem-handle=[\d,a-zA-Z]+', '--metrics-shmem-handle=<handle>', cmdline)
        cmdline = re.sub(r'--pseudonymization-salt-handle=[\d,a-zA-Z]+', '--pseudonymization-salt-handle=<handle>', cmdline)
        cmdline = re.sub(r'--trace-process-track-uuid=\d+', '--trace-process-track-uuid=<uuid>', cmdline)
        cmdline = re.sub(r'--launch-time-ticks=\d+', '--launch-time-ticks=<ticks>', cmdline)
        cmdline = re.sub(r'--time-ticks-at-unix-epoch=-\d+', '--time-ticks-at-unix-epoch=<ticks>', cmdline)
    elif "multitip" in proc_lower or "360" in proc_lower:
        cmdline = re.sub(r'/package=[a-f0-9]{32}', '/package=<md5-package>', cmdline)
        cmdline = re.sub(r'/Message=[a-zA-Z0-9+/=]+', '/Message=<base64-message>', cmdline)
        cmdline = re.sub(r'/adpopid=[a-f0-9]{32}', '/adpopid=<md5-adpopid>', cmdline)
    return cmdline

class DummyProcess:
    def __init__(self):
        self.pid = 999999
        self.stdout = None
        self.stderr = None

    def poll(self):
        return None

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0

class ProcessLifecycleWorker:
    def __init__(self, shared_pid_key_map, pending=None):
        self.shared_pid_key_map = shared_pid_key_map
        self.ps_process = None
        self.thread = None
        self.pid_start_time = {}
        self.harvest_cache = {}
        self.event_queue = asyncio.Queue()
        self.pending = pending
        self._restored_batches = len(pending.pending) if pending is not None else 0
        self._live = deque()
        self._replay = deque()
        self._backlog_lock = asyncio.Lock()
        self._queued_starts = {}
        self.writer_task = None
        self.is_running = False
        self.pool = None  
        self.pid_handles = {}
        self.last_scan_at = None
        self._logged_at = 0.0
        self._committed_since_log = 0
        self.scan_started_at = 0.0
        self.write_started_at = None

    def health_issue(self, now):
        if not self.thread or not self.thread.is_alive():
            return "scanner_not_running"
        if not self.writer_task or self.writer_task.done():
            return "writer_not_running"
        scan_at = self.scan_started_at if self.last_scan_at is None else self.last_scan_at
        if now - scan_at > LIFECYCLE_PROGRESS_TIMEOUT_SEC:
            return "scan_not_progressing"
        # An idle writer has no event to commit. Each pending event must make
        # actual database progress even when hardware writes are still healthy.
        if self.write_started_at is not None and now - self.write_started_at > LIFECYCLE_PROGRESS_TIMEOUT_SEC:
            return "write_not_progressing"
        return None

    @staticmethod
    def _instance_key(os_pid, create_time):
        """Identify one process instance, not merely a reusable OS PID."""
        return (int(os_pid), create_time)

    def _event_instance_key(self, event):
        key = event.get("instance_key")
        if isinstance(key, (tuple, list)) and len(key) == 2:
            return self._instance_key(key[0], key[1])
        return self._instance_key(event["os_pid"], event.get("create_time"))

    def _resolve_event_instance_key(self, event):
        """Resolve an event key while accepting legacy PID-only test events."""
        candidate = self._event_instance_key(event)
        if (
            candidate in self.shared_pid_key_map
            or candidate in self.harvest_cache
            or candidate in self.pid_start_time
        ):
            return candidate

        # Older queued events and callers used a bare PID. Keep that format
        # readable, but only fall back when the PID maps to one unambiguous
        # instance. Explicit create_time/instance_key events never take this
        # path, which is the protection against PID reuse.
        pid = candidate[0]
        if candidate[1] is None:
            if pid in self.shared_pid_key_map or pid in self.harvest_cache:
                return pid
            candidates = {
                key
                for mapping in (
                    self.shared_pid_key_map,
                    self.harvest_cache,
                    self.pid_start_time,
                )
                for key in mapping
                if isinstance(key, tuple) and len(key) == 2 and key[0] == pid
            }
            if len(candidates) == 1:
                return next(iter(candidates))
        return candidate

    def update_pool(self, new_pool):
        self.pool = new_pool

    def _track_pid_handle(self, instance_key):
        # Bootstrap and scanner can discover the same instance concurrently.
        expected = instance_key[1]
        if not expected:
            return
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, instance_key[0])
        if handle:
            times = (wintypes.FILETIME * 4)()
            if not kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                kernel32.CloseHandle(handle)
                return
            created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            if abs((created - 116444736000000000) / 10_000_000 - expected) > 1e-6:
                kernel32.CloseHandle(handle)
                return
            retained = self.pid_handles.setdefault(instance_key, handle)
            if retained != handle:
                kernel32.CloseHandle(handle)

    def _tracked_executable(self, instance_key):
        handle = self.pid_handles.get(instance_key)
        if handle:
            path = ctypes.create_unicode_buffer(32768)
            length = wintypes.DWORD(len(path))
            if kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(length)):
                return path.value
        return None

    def harvest_live_pid_metadata_sync(self, os_pid, name, exe, *, create_time=None,
                                       parent_name=None, from_snapshot=False):
        is_elevated = -1
        try:
            cmdline = ""
            service_name = None
            try:
                proc = psutil.Process(os_pid)
                if create_time is not None and abs(proc.create_time() - create_time) > 1e-6:
                    raise psutil.NoSuchProcess(os_pid)
                if not exe:
                    try:
                        exe = proc.exe()
                    except (psutil.Error, OSError):
                        pass
                is_elevated = check_process_elevation(os_pid)
                cmd_parts = proc.cmdline()
                cmdline = sanitize_command_line(name, " ".join(cmd_parts))
                if not from_snapshot:
                    parent_proc = proc.parent()
                    if parent_proc:
                        parent_name = parent_proc.name()

                if name.lower() == 'svchost.exe':
                    try:
                        services = proc.services()
                        if services: 
                            service_name = ",".join([s.name for s in services])[:100]
                    except Exception:
                        if "-k" in cmd_parts:
                            idx = cmd_parts.index("-k")
                            if idx + 1 < len(cmd_parts): 
                                service_name = f"Group:{cmd_parts[idx+1]}"[:100]
            except Exception:
                pass
            
            exe = exe or unknown_executable_path(name)
            signature_status = check_file_signature(exe)
            
            return {
                "name": name, "exe": exe, "parent_name": parent_name, "cmdline": cmdline,
                "service_name": service_name, "is_elevated": is_elevated, "signature_status": signature_status
            }
        except Exception: 
            return {
                "name": name, "exe": exe, "parent_name": parent_name, "cmdline": "",
                "service_name": None, "is_elevated": -1, "signature_status": -1
            }

    def _read_live_pid_identity_sync(self, os_pid):
        try:
            proc = psutil.Process(os_pid)
            name = proc.name()
            try: exe = proc.exe()
            except Exception: exe = unknown_executable_path(name)
        except Exception:
            return None

        try:
            create_time = proc.create_time()
        except Exception:
            create_time = None
        return name, exe, create_time

    async def register_live_pid(self, conn, os_pid):
        identity = await asyncio.to_thread(self._read_live_pid_identity_sync, os_pid)
        if identity is None:
            return None
        name, exe, create_time = identity
        instance_key = self._instance_key(os_pid, create_time)
        if instance_key in self.shared_pid_key_map:
            return self.shared_pid_key_map[instance_key]
        # Keep compatibility with a caller that supplied the old PID-only map.
        if create_time is None and os_pid in self.shared_pid_key_map:
            return self.shared_pid_key_map[os_pid]

        metadata = await asyncio.to_thread(self.harvest_live_pid_metadata_sync, os_pid, name, exe,
                                           create_time=create_time)
        if not metadata: return None
        
        self.pid_start_time[instance_key] = (
            create_time if create_time is not None else time.time()
        )
            
        self._track_pid_handle(instance_key)
            
        p_key = await self._resolve_metadata_to_db(conn, os_pid, metadata)
        if p_key:
            # A queued START can have committed while registration awaited SQL.
            p_key = self.shared_pid_key_map.setdefault(instance_key, p_key)
            self.harvest_cache.setdefault(instance_key, metadata)
        return p_key

    _REGISTER_PROCESS = """
        INSERT INTO public.dim_process_registry
        (process_name, executable_path, parent_process, command_line, service_name, is_elevated, signature_status)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        ON CONFLICT (
            process_name, md5(executable_path), COALESCE(parent_process, ''::character varying),
            md5(COALESCE(command_line, ''::text)), COALESCE(service_name, ''::character varying),
            is_elevated, signature_status
        )
        DO UPDATE SET process_name = EXCLUDED.process_name
        RETURNING process_key;
    """

    @staticmethod
    def _identity_args(metadata):
        return (metadata["name"], metadata["exe"], metadata["parent_name"], metadata["cmdline"],
                metadata["service_name"], metadata["is_elevated"], metadata["signature_status"])

    async def _resolve_metadata_to_db(self, conn, os_pid, metadata):
        return await conn.fetchval(self._REGISTER_PROCESS, *self._identity_args(metadata))

    def start_kernel_listener(self, pool):
        self.pool = pool  
        self.ps_process = DummyProcess()
        self.is_running = True
        
        loop = asyncio.get_running_loop()
        
        if not self.writer_task or self.writer_task.done():
            self.writer_task = loop.create_task(self._database_writer_loop())
            
        self.scan_started_at = time.monotonic()
        self.thread = threading.Thread(target=self._differential_scanner_loop, args=(loop,), daemon=True)
        self.thread.start()
        print("[🛸 离散事件舱] 内存级时空指纹扫描与句柄生命监视就绪。")

    def _differential_scanner_loop(self, loop):
        def get_process_snapshot():
            from activity_worker import fetch_system_processes
            native = fetch_system_processes()
            if native is not None:
                return {
                    # psutil reports Idle/System creation times as zero.
                    (p['pid'], 0.0 if p['pid'] in (0, 4) else p['create_time']): p for p in native
                    if p['threads'] > 0 and p['create_time'] > 0
                }
            snapshot = {}
            for proc in psutil.process_iter(['pid', 'ppid', 'name', 'create_time', 'num_threads']):
                try:
                    pinfo = proc.info
                    if pinfo.get('num_threads') == 0:
                        continue  # Retained crash objects are not live processes.
                    pid = pinfo['pid']
                    c_time = pinfo['create_time']
                    if pid is not None and c_time is not None:
                        snapshot[(pid, c_time)] = pinfo
                except Exception:
                    continue
            return snapshot

        last_snapshot = None
        scan_failed = False
        while self.is_running:
            try:
                current_snapshot = get_process_snapshot()
                if not current_snapshot:
                    raise RuntimeError("empty_process_snapshot")
                if last_snapshot is None:
                    last_snapshot = current_snapshot

                started_keys = set(current_snapshot.keys()) - set(last_snapshot.keys())
                # Also reap handles registered after the previous EXIT diff.
                exited_keys = (set(last_snapshot) | set(self.pid_handles) | set(self.pid_start_time)) - set(current_snapshot)

                # 【修复】把基线快照推进放进 finally：即便下面任一 START/EXIT 处理(权限/极短命进程
                # 的 Win32 查询)抛异常，也保证 last_snapshot 前进，避免下一拍基于旧快照重复差分、把
                # 已投递过的 START/EXIT 二次投递(每次 now() 不同 → 主键不同 → 产生重复生命周期行)。
                events = []
                try:
                    by_pid = {pid: (born, info) for (pid, born), info in current_snapshot.items()}
                    for instance_key in started_keys:
                        self._track_pid_handle(instance_key)
                    for pid, create_time in started_keys:
                        pinfo = current_snapshot[(pid, create_time)]
                        name = pinfo['name'] or "Unknown"
                        instance_key = self._instance_key(pid, create_time)
                        parent = by_pid.get(pinfo.get('ppid'))
                        parent_name = parent[1].get('name') if parent and parent[0] <= create_time else None

                        self.pid_start_time[instance_key] = create_time

                        metadata = self.harvest_live_pid_metadata_sync(
                            pid, name, self._tracked_executable(instance_key), create_time=create_time,
                            parent_name=parent_name, from_snapshot=True,
                        )

                        events.append(
                            {
                                "type": "START",
                                "os_pid": pid,
                                "create_time": create_time,
                                "instance_key": instance_key,
                                "name": name,
                                "exe": metadata["exe"],
                                "metadata": metadata,
                                "timestamp": datetime.datetime.fromtimestamp(create_time, datetime.timezone.utc)
                            }
                        )

                    for pid, create_time in exited_keys:
                        instance_key = self._instance_key(pid, create_time)
                        start_ts = self.pid_start_time.pop(instance_key, None)
                        if start_ts is None:
                            start_ts = create_time
                        lifetime_sec = int(time.time() - start_ts) if start_ts else None

                        exit_code_str = None
                        h_proc = self.pid_handles.pop(instance_key, None)
                        if h_proc:
                            try:
                                exit_code = wintypes.DWORD()
                                if kernel32.GetExitCodeProcess(h_proc, ctypes.byref(exit_code)):
                                    if exit_code.value != 259:
                                        exit_code_str = f"0x{exit_code.value:08X}"
                            finally:
                                kernel32.CloseHandle(h_proc)

                        events.append(
                            {
                                "type": "EXIT",
                                "os_pid": pid,
                                "create_time": create_time,
                                "instance_key": instance_key,
                                "lifetime_sec": lifetime_sec,
                                "exit_code": exit_code_str,
                                "timestamp": datetime.datetime.now(datetime.timezone.utc)
                            }
                        )
                finally:
                    last_snapshot = current_snapshot
                    if events:
                        # One wake-up per scan, including facts completed before a failed lookup.
                        loop.call_soon_threadsafe(self._enqueue_scan, events)
                self.last_scan_at = time.monotonic()
                scan_failed = False
            except Exception as err:
                if not scan_failed:
                    print(f"⚠️ [离散事件舱] 进程快照扫描失败: {type(err).__name__}")
                scan_failed = True
            if self.is_running:
                time.sleep(1.0)

    def _enqueue_scan(self, events):
        for event in events:
            self._enqueue(event)

    def _enqueue(self, event):
        event["_queued_at"] = time.monotonic()
        key = event["instance_key"]
        if event["type"] == "START":
            self._queued_starts[key] = event["metadata"]
        else:
            # EXIT may survive a restart after its START batch was removed.
            event["metadata"] = self._queued_starts.pop(key, None) or self.harvest_cache.get(key)
        self.event_queue.put_nowait(event)

    async def protect_backlog(self, now):
        async with self._backlog_lock:
            await self._save_backlog(now)

    async def _save_backlog(self, now):
        # Called from the existing one-second collector tick, even while the
        # writer is awaiting a database reply. The head stays live until ack.
        if self.pending is None or not (self._live or self.pending.pending):
            return
        if not self.pending.pending and self.pool is not None:
            if now - self._live[0]["_queued_at"] < CONNECTION_TIMEOUT_SEC:
                return
        while not self.event_queue.empty():
            self._live.append(self.event_queue.get_nowait())
        if not self._live:
            return
        rows = []
        for event in self._live:
            if event["type"] == "EXIT":
                event["_registered_key"] = self.shared_pid_key_map.get(event["instance_key"])
            row = dict(event, timestamp=event["timestamp"].isoformat())
            row.pop("_queued_at")
            rows.append(row)
        first_batch = not self.pending.pending
        try:
            await self.pending.record("lifecycle", datetime.datetime.now(datetime.timezone.utc), rows, durable=True)
        except OSError as exc:
            print(f"[进程起止] 暂存失败，事件仍在内存 ({type(exc).__name__})")
            return
        if first_batch:
            # Keep the exact object already being written, including any key
            # resolved while that operation finishes. Later batches stay on disk.
            self._replay.extend(self._live)
        self._live.clear()

    async def _next_batch(self):
        # Never hold the lock while idle. The scanner queues events on this
        # loop, and a fresh event cannot be saved until it has joined _live.
        if not self._live and not (self.pending is not None and self.pending.pending):
            self._live.append(await self.event_queue.get())
        async with self._backlog_lock:
            return await self._take_batch()

    async def _take_batch(self):
        while self.pending is not None and self.pending.pending:
            if not self._replay:
                sample = await self.pending.first(lifecycle=True)
                if sample is None:  # A quarantined file cannot be acknowledged later.
                    self._restored_batches = max(0, self._restored_batches - 1)
                    continue
                _, _, rows = sample
                for row in rows:
                    row["timestamp"] = datetime.datetime.fromisoformat(row["timestamp"])
                    row["instance_key"] = tuple(row["instance_key"])
                self._replay.extend(rows)
            return list(islice(self._replay, EVENT_BATCH_SIZE))

        # Drain only what is ready. A single event never waits for a batch.
        while len(self._live) < EVENT_BATCH_SIZE and not self.event_queue.empty():
            self._live.append(self.event_queue.get_nowait())
        return list(islice(self._live, EVENT_BATCH_SIZE))

    async def _acknowledge_batch(self, count):
        # The one-second tick may have moved an in-flight batch onto disk.
        queue = self._replay or self._live
        restored = self._restored_batches > 0
        if self._replay and len(queue) == count:
            await self.pending.acknowledge()
            if restored:
                self._restored_batches -= 1
        for _ in range(count):
            queue.popleft()
            if not restored:
                self.event_queue.task_done()

    async def _database_writer_loop(self):
        while True:
            batch = None
            write_failed = False
            committed = False
            while True:
                try:
                    if batch is None:
                        batch = await self._next_batch()
                        if not batch:
                            break
                        self.write_started_at = time.monotonic()
                    if not committed:
                        while self.pool is None:
                            await asyncio.sleep(1.0)
                        async with asyncio.timeout(EVENT_WRITE_TIMEOUT_SEC):
                            await self._process_batch(self.pool, batch)
                        committed = True
                    async with self._backlog_lock:
                        await self._acknowledge_batch(len(batch))
                    break
                except Exception as err:
                    if self.write_started_at is None:
                        self.write_started_at = time.monotonic()
                    if not write_failed:
                        print(f"⚠️ [离散事件舱] 写入数据库暂时阻断: {type(err).__name__}，2 秒后重试...")
                    write_failed = True
                    await asyncio.sleep(2.0)
            self.write_started_at = None

    async def _process_queued_event(self, pool, event):
        await self._process_batch(pool, [event])

    # A saved EXIT can outlive its START file or a bootstrap registration.
    # One scalar result per input preserves the position of misses in fetchmany.
    _LOOKUP_SAVED_EXIT = """
        SELECT COALESCE(
            (SELECT process_key FROM public.fact_process_lifecycle_events
             WHERE event_timestamp=$1 AND os_pid=$2 AND event_type='START' LIMIT 1),
            (SELECT process_key FROM public.fact_process_lifecycle_events
             WHERE event_timestamp=$3 AND os_pid=$2 AND event_type='EXIT' LIMIT 1))
    """

    @staticmethod
    async def _fetch_keys(conn, query, args):
        if len(args) == 1:
            return [await conn.fetchval(query, *args[0])]
        if not args:
            return []
        return [row[0] for row in await conn.fetchmany(query, args)]

    @classmethod
    async def register_identities(cls, conn, identities):
        # Both writers can discover the same processes at startup. Take
        # conflicting registry rows in the same order within each batch.
        ordered = sorted(identities, key=lambda row: tuple(v or "" for v in row[:5]) + row[5:])
        ids = await cls._fetch_keys(conn, cls._REGISTER_PROCESS, ordered)
        return dict(zip(ordered, ids, strict=True))

    async def _process_batch(self, pool, batch):
        # asyncpg also uses the acquire timeout for the shielded connection release.
        async with pool.acquire(timeout=CONNECTION_TIMEOUT_SEC) as conn:
            lookups = {
                i: (datetime.datetime.fromtimestamp(e["create_time"], datetime.timezone.utc),
                    e["os_pid"], e["timestamp"])
                for i, e in enumerate(batch) if "_registered_key" in e and e.get("create_time")
                and not e.get("_resolved_process_key")
            }
            saved = await self._fetch_keys(conn, self._LOOKUP_SAVED_EXIT, list(lookups.values()))
            saved_keys = dict(zip(lookups, saved, strict=True))
            starts, registrations, identities = {}, {}, []
            for i, event in enumerate(batch):
                key = self._resolve_event_instance_key(event)
                p_key = event.get("_resolved_process_key")
                if event["type"] == "START":
                    metadata = event.get("metadata")
                    if not metadata:
                        name = event.get("name", "Unknown")
                        metadata = await asyncio.to_thread(
                            self.harvest_live_pid_metadata_sync, event["os_pid"], name,
                            event.get("exe") or unknown_executable_path(name),
                            create_time=event.get("create_time"),
                        )
                        event["metadata"] = metadata
                    if not metadata:
                        raise RuntimeError("lifecycle_metadata_unavailable")
                    identity = p_key or self._identity_args(metadata)
                    starts[key] = identity
                else:
                    identity = (starts.get(key) or p_key or saved_keys.get(i) or event.get("_registered_key")
                                or self.shared_pid_key_map.get(key))
                    if not identity:
                        meta = event.get("metadata") or self.harvest_cache.get(key)
                        identity = self._identity_args(meta) if meta else (
                            "Unknown_Exited_Process", unknown_executable_path("Unknown.exe"),
                            None, "", None, -1, -1,
                        )
                # Unregistered identities use their immutable registry arguments
                # until PostgreSQL returns the key. A matching EXIT uses it too.
                if isinstance(identity, tuple):
                    registrations[identity] = None
                identities.append((key, identity))

            registered = await self.register_identities(conn, registrations)
            rows = []
            for event, (_, identity) in zip(batch, identities):
                p_key = registered.get(identity, identity)
                if not p_key:
                    raise RuntimeError("lifecycle_process_key_unavailable")
                event["_resolved_process_key"] = p_key
                rows.append((event["timestamp"], p_key, event["os_pid"], event["type"],
                             event.get("lifetime_sec") if event["type"] == "EXIT" else None,
                             event.get("exit_code") if event["type"] == "EXIT" else None))

            # The registry operation has already committed. executemany commits the
            # ordered facts atomically; retries retain their exact original keys.
            if len(rows) == 1:
                await conn.execute(INSERT_LIFECYCLE_EVENT, *rows[0])
            else:
                await conn.executemany(INSERT_LIFECYCLE_EVENT, rows)

        for event, (key, _) in zip(batch, identities):
            if event["type"] == "START":
                self.shared_pid_key_map[key] = event["_resolved_process_key"]
                self.harvest_cache[key] = event["metadata"]
            else:
                self.harvest_cache.pop(key, None)
                self.shared_pid_key_map.pop(key, None)
        self._committed_since_log += len(rows)
        now = time.monotonic()
        if now - self._logged_at >= 60:
            print(f"[{datetime.datetime.now():%X} 进程起止] 写入 {self._committed_since_log} 条，末条采样时间 {rows[-1][0].isoformat()}")
            self._logged_at = now
            self._committed_since_log = 0

    def terminate(self):
        self.is_running = False
        if self.writer_task: 
            self.writer_task.cancel()
            self.writer_task = None
        self.ps_process = None
        
        for pid, h_proc in list(self.pid_handles.items()):
            try:
                kernel32.CloseHandle(h_proc)
            except Exception:
                pass
        self.pid_handles.clear()
        
        print("[🛸 离散事件舱] 句柄生命监视与时空写入队列释放完毕。")
