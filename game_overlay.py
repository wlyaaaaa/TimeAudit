"""Consume the collector's foreground frames without waiting on its sampling thread."""
from collections import defaultdict, deque
import ctypes
import logging
import mmap
from pathlib import Path
import struct
import time

import psutil

import game_catalog
from game_overlay_window import GameOverlayWindow

DISPLAY_FRESH_SECONDS = 2.5


def is_game(pid, app):
    if app in game_catalog.NON_GAME_STEMS:
        return False
    try:
        path = Path(psutil.Process(pid).exe())
    except psutil.Error:
        return False
    if path.stem.casefold() != app or game_catalog.SIDE_ROLE.search(path.name.casefold()):
        return False
    identity, _ = game_catalog.classify(str(path))
    if identity == "game" or path.name.casefold() in game_catalog.EMULATORS:
        return True
    # Steam also installs non-game software. Respect its explicit product type.
    apps, steam, windows, profiles = game_catalog.catalogs(time.monotonic() // 60)
    if path in apps:
        return False
    for parent in path.parents:
        if parent in steam:
            return steam[parent][1] == "game" and identity != "non_game"
    if any(creative for *_, creative in profiles.get(path.name.casefold(), ())):
        return False
    if identity == "unknown" and path.name.casefold() in windows:
        return True
    # Unlisted standalone titles, including windowed and low-GPU games.
    root = path.parent
    return (any(part.casefold() in {"games", "xboxgames", "gog games", "游戏"} for part in root.parts)
            or (root / "UnityPlayer.dll").is_file() and (root / (path.stem + "_Data")).is_dir()
            or path.with_suffix(".pck").is_file()
            or app.endswith(("-win64-shipping", "-win32-shipping"))
            or (root / "steam_api64.dll").is_file() or (root / "steam_api.dll").is_file())


def recent_fps(samples, since):
    """Count distinct display times on the busiest chain and return the reading's expiry."""
    now = time.perf_counter()
    latest = max((at for at, _ in samples if since <= at <= now), default=None)
    if latest is None or now - latest > DISPLAY_FRESH_SECONDS:
        return None, now
    start = latest - 1
    by_chain = defaultdict(set)
    ready = set()
    for at, chain in samples:
        if since <= at <= start:
            ready.add(chain)
        elif start < at <= latest:
            by_chain[chain].add(at)
    active = max(by_chain, key=lambda chain: len(by_chain[chain]))
    fps = len(by_chain[active]) if active in ready else None
    return fps, min(latest + DISPLAY_FRESH_SECONDS, now + 0.5)


def submission_fps(history, now, count):
    """Rate between two RTSS counter reads about one second apart."""
    if history and (now - history[-1][0] > 1.5 or (count - history[-1][1]) & 0xffffffff > 10000):
        history.clear()
    history.append((now, count))
    while len(history) > 1 and history[1][0] <= now - 1:
        history.popleft()
    if now - history[0][0] < 0.95:
        return None
    start, previous = min(history, key=lambda sample: abs(now - sample[0] - 1))
    if not 0.5 <= now - start <= 1.5:
        return None
    return round(((count - previous) & 0xffffffff) / (now - start))


def publish(shared, pid, fps):
    """The native RTSS clock plugin checks both foreground PID and tick age."""
    tick = ctypes.windll.kernel32.GetTickCount() & 0xffffffff
    shared[:] = struct.pack("<IId", pid, tick, fps if fps is not None else -1)


def run(worker):
    window = target = None
    counters = deque()
    shared = mmap.mmap(-1, 16, tagname="TimeAuditGameDisplayedFPS")
    try:
        while not worker.stop_event.wait(0.1 if worker._overlay_key else 0.5):
            try:
                probe = worker._overlay_probe
                key = None
                if probe and time.monotonic() - probe[0] < 2 and probe[1] and probe[2]:
                    pid = worker._read_foreground_pid()
                    if pid == probe[1]:
                        key = pid, worker._normalize_presentmon_application(probe[2])
                    elif pid:
                        # Start classifying on a switch, without waiting for the next 1 Hz sample.
                        try:
                            key = target if target and pid == target[0] else (
                                pid, worker._normalize_presentmon_application(psutil.Process(pid).name()))
                        except psutil.Error:
                            pass
                if key != target:
                    counters.clear()
                    worker._overlay_observation = None
                    if worker._overlay_key:
                        publish(shared, 0, None)
                    worker._overlay_key = target = None
                    if window:
                        window.close()
                        window = None
                    if key and is_game(*key):
                        since = time.perf_counter()
                        with worker.lock:
                            worker._overlay_frames.clear()
                            worker._overlay_key = key
                        window = GameOverlayWindow()
                    target = key
                if not worker._overlay_key:
                    worker._overlay_observation = (key, False, None, None)
                    continue
                count = worker._read_rtss_fps_snapshot(key[0], counter_app=key[1])
                if count is not None:
                    now = time.perf_counter()
                    fps, expiry = submission_fps(counters, now, count), now + 0.5
                else:
                    counters.clear()
                    with worker.lock:
                        samples = list(worker._overlay_frames)
                    fps, expiry = recent_fps(samples, since)
                publish(shared, key[0], fps)
                worker._overlay_observation = (key, True, fps, expiry)
                window.update(key[0], fps)
            except Exception:
                logging.exception("游戏浮窗更新失败")
                publish(shared, 0, None)
                worker._overlay_observation = worker._overlay_key = target = None
                if window:
                    window.close()
                    window = None
                worker.stop_event.wait(5)
    finally:
        worker._overlay_observation = worker._overlay_key = None
        publish(shared, 0, None)
        shared.close()
        if window:
            window.close()
