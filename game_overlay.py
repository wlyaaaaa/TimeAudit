"""Consume the collector's foreground frames without waiting on its sampling thread."""
from collections import defaultdict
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
    if app in {"explorer", "dwm", "applicationframehost", "shellexperiencehost",
               "chrome", "msedge", "firefox", "brave", "opera", "vivaldi", "msedgewebview2",
               "steam", "steamwebhelper", "wallpaper32", "wallpaper64", "discord", "codex"}:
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
    """Count distinct display times on the busiest chain in the last measured second."""
    now = time.perf_counter()
    latest = max((at for at, _ in samples if since <= at <= now), default=None)
    if latest is None or now - latest > DISPLAY_FRESH_SECONDS:
        return None
    start = latest - 1
    by_chain = defaultdict(set)
    ready = set()
    for at, chain in samples:
        if since <= at <= start:
            ready.add(chain)
        elif start < at <= latest:
            by_chain[chain].add(at)
    active = max(by_chain, key=lambda chain: len(by_chain[chain]))
    return len(by_chain[active]) if active in ready else None


def publish(shared, pid, fps):
    """The native RTSS clock plugin checks both foreground PID and tick age."""
    tick = ctypes.windll.kernel32.GetTickCount() & 0xffffffff
    shared[:] = struct.pack("<IId", pid, tick, fps if fps is not None else -1)


def run(worker):
    window = target = None
    native_seen = {}
    shared = mmap.mmap(-1, 16, tagname="TimeAuditGameDisplayedFPS")
    try:
        while not worker.stop_event.wait(0.1 if worker._overlay_key else 0.5):
            try:
                probe = worker._overlay_probe
                key = None
                if probe and time.monotonic() - probe[0] < 2 and probe[1] and probe[2]:
                    if probe[1] == worker._read_foreground_pid():
                        key = probe[1], worker._normalize_presentmon_application(probe[2])
                if key != target:
                    if worker._overlay_key:
                        publish(shared, 0, None)
                    worker._overlay_key = target = None
                    if window:
                        window.close()
                        window = None
                    if key and is_game(*key):
                        game = psutil.Process(key[0])
                        native_seen = {p: at for p, at in native_seen.items() if p.is_running()}
                        since = time.perf_counter()
                        with worker.lock:
                            worker._overlay_frames.clear()
                            worker._overlay_key = key
                    target = key
                if not worker._overlay_key:
                    continue
                with worker.lock:
                    samples = list(worker._overlay_frames)
                fps = recent_fps(samples, since)
                publish(shared, key[0], fps)
                # A frozen game still contains the last native overlay. Only a later
                # display can replace it. Keep this evidence across focus changes.
                now = time.perf_counter()
                if probe[3]:
                    native_seen[game] = now
                after = max(since, native_seen.get(game, 0), now - DISPLAY_FRESH_SECONDS)
                cover = game not in native_seen or (not probe[3] and any(after < at <= now for at, _ in samples))
                if cover and worker._read_foreground_pid() == key[0]:
                    if window is None:
                        window = GameOverlayWindow()
                    window.update(key[0], fps)
                elif window:
                    window.hide()
            except Exception:
                logging.exception("游戏备用浮窗更新失败")
                worker._overlay_key = target = None
                if window:
                    window.close()
                    window = None
                worker.stop_event.wait(5)
    finally:
        worker._overlay_key = None
        publish(shared, 0, None)
        shared.close()
        if window:
            window.close()
