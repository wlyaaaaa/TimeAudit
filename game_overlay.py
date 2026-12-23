"""Consume the collector's foreground frames without waiting on its sampling thread."""
import ctypes
import logging
import mmap
from pathlib import Path
import struct
import time

import psutil

import game_catalog
from frame_histogram import FRAME_GAP_SECONDS
from game_overlay_window import GameOverlayWindow

SAMPLE = struct.Struct("<IIdddd")  # existing PID, tick, FPS prefix + UTC endpoint, ten-second rate, low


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


def publish(shared, pid, fps=None, sampled=None, average=None, low=None):
    """Keep the acquisition tick for old readers, even if PresentMon arrived late."""
    tick = ctypes.windll.kernel32.GetTickCount()
    if sampled is not None:
        tick -= max(0, round((time.time() - sampled) * 1000))
    payload = SAMPLE.pack(pid, tick & 0xffffffff, fps if fps is not None else -1,
                          sampled or 0, average if average is not None else -1, low or -1)
    sequence = ctypes.c_uint32.from_buffer(shared, SAMPLE.size)
    sequence.value |= 1
    shared[:SAMPLE.size] = payload
    sequence.value += 1


def run(worker):
    window = target = None
    published = None
    shared = mmap.mmap(-1, SAMPLE.size + 4, tagname="TimeAuditGameDisplayedFPS")
    try:
        while not worker.stop_event.is_set():
            worker._overlay_ready.wait(0.1 if worker._overlay_key else 0.5)
            worker._overlay_ready.clear()
            try:
                probe = worker._overlay_probe
                key = None
                if probe and time.monotonic() - probe[0] <= FRAME_GAP_SECONDS and probe[1] and probe[2]:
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
                    worker._overlay_observation = worker._overlay_key = published = None
                    publish(shared, 0)
                    if window:
                        window.close()
                        window = None
                    if key and is_game(*key):
                        worker._overlay_key = key
                        window = GameOverlayWindow()
                        publish(shared, key[0])
                    worker._overlay_observation = (key, bool(worker._overlay_key))
                    target = key
                if not worker._overlay_key:
                    continue
                sample = worker._overlay_sample
                fps = None
                if sample and sample[0] is worker._overlay_observation:
                    _, sampled, value, average, low = sample
                    if sample is not published:
                        publish(shared, key[0], value, sampled, average, low)
                        published = sample
                    if 0 <= time.time() - sampled <= 1:
                        fps = value
                window.update(key[0], fps)
            except Exception:
                logging.exception("游戏浮窗更新失败")
                publish(shared, 0)
                worker._overlay_observation = worker._overlay_key = target = None
                if window:
                    window.close()
                    window = None
                worker.stop_event.wait(5)
    finally:
        worker._overlay_observation = worker._overlay_key = None
        publish(shared, 0)
        shared.close()
        if window:
            window.close()
