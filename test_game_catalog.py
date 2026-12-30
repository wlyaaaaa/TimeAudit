import hashlib
import os
from pathlib import Path, PureWindowsPath
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import game_catalog
import game_overlay


def _encode_vdf_tree(tree, string_pool):
    out = bytearray()
    for key, value in tree.items():
        if key not in string_pool:
            string_pool[key] = len(string_pool)
        key_index = string_pool[key]
        if isinstance(value, dict):
            out.extend(struct.pack("<BI", 0, key_index))
            out.extend(_encode_vdf_tree(value, string_pool))
        elif isinstance(value, str):
            out.extend(struct.pack("<BI", 1, key_index))
            out.extend(value.encode("utf-8") + b"\x00")
        elif isinstance(value, int):
            out.extend(struct.pack("<BIi", 2, key_index, value))
        else:
            raise TypeError(type(value))
    out.append(8)
    return bytes(out)


def _build_v2a_shard(entries, *, shard_index=0, shard_count=256):
    string_pool = {}
    payloads = []
    for appid, tree in entries:
        vdf = _encode_vdf_tree({"appinfo": tree}, string_pool)
        payload = hashlib.sha1(vdf).digest() + vdf
        payloads.append((appid, payload))
    string_table = (
        "\0".join(string_pool.keys()).encode("utf-8") + b"\x00"
        if string_pool
        else b""
    )
    index_buf = bytearray()
    data_buf = bytearray()
    for appid, payload in payloads:
        offset = len(data_buf)
        data_buf.extend(payload)
        index_buf.extend(struct.pack("<IIII", appid, offset, len(payload), 64))
        index_buf.extend(b"\x00" * (80 - 16))
    header = struct.pack(
        "<11I",
        0x0756442A,
        1,
        shard_index,
        shard_count,
        len(payloads),
        len(index_buf),
        len(string_pool),
        len(string_table),
        len(data_buf),
        0,
        0,
    )
    return header + bytes(index_buf) + string_table + bytes(data_buf)


def _build_v29_file(entries):
    string_pool = {}
    body = bytearray()
    for appid, tree in entries:
        vdf = _encode_vdf_tree({"appinfo": tree}, string_pool)
        body.extend(struct.pack("<II", appid, 60 + len(vdf)))
        body.extend(b"\x00" * 60)
        body.extend(vdf)
    body.extend(struct.pack("<I", 0))
    offset = 16 + len(body)
    header = struct.pack("<IIQ", 0x07564429, 1, offset)
    string_table = (
        struct.pack("<I", len(string_pool))
        + "\0".join(string_pool.keys()).encode("utf-8")
        + b"\x00"
    )
    return header + bytes(body) + string_table


def _write_manifest(library_root, appid, name, installdir):
    steamapps = library_root / "steamapps"
    steamapps.mkdir(parents=True, exist_ok=True)
    (steamapps / f"appmanifest_{appid}.acf").write_text(
        f'"AppState"\n{{\n\t"appid"\t\t"{appid}"\n\t"name"\t\t"{name}"\n\t"installdir"\t\t"{installdir}"\n}}\n',
        encoding="utf-8",
    )


def _write_libraryfolders(path, libraries):
    path.parent.mkdir(parents=True, exist_ok=True)
    blocks = []
    for idx, lib in enumerate(libraries):
        escaped = str(lib).replace("\\", "\\\\")
        blocks.append(f'\t"{idx}"\n\t{{\n\t\t"path"\t\t"{escaped}"\n\t}}')
    path.write_text('"libraryfolders"\n{\n' + "\n".join(blocks) + "\n}\n", encoding="utf-8")


class GameCatalogTest(unittest.TestCase):
    def setUp(self):
        game_catalog.catalogs.cache_clear()
        self.addCleanup(game_catalog.catalogs.cache_clear)

    def test_wallpaper_engine_stems_classify_as_non_game(self):
        stems = (
            r"E:\SteamLibrary\steamapps\common\wallpaper_engine\bin\wallpaperui.exe",
            r"E:\SteamLibrary\steamapps\common\wallpaper_engine\wallpaper32.exe",
            r"E:\SteamLibrary\steamapps\common\wallpaper_engine\wallpaper64.exe",
            r"E:\SteamLibrary\steamapps\common\wallpaper_engine\bin\wallpaperservice32.exe",
            r"E:\SteamLibrary\steamapps\common\wallpaper_engine\bin\wallpaperservice64.exe",
            r"E:\SteamLibrary\steamapps\common\wallpaper_engine\bin\webwallpaper64.exe",
            r"E:\SteamLibrary\steamapps\common\wallpaper_engine\bin\edgewallpaper64.exe",
        )
        with patch.object(game_catalog, "catalogs", return_value=(set(), {}, {}, {})):
            for exe in stems:
                self.assertEqual(game_catalog.classify(exe, displayed=False), game_catalog.NON_GAME, exe)
                self.assertEqual(game_catalog.classify(exe, displayed=True), game_catalog.NON_GAME, exe)
        # Even with steam_api64.dll next to wallpaperui.exe, overlay must reject it.
        with TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            exe = bin_dir / "wallpaperui.exe"
            exe.write_bytes(b"")
            (bin_dir / "steam_api64.dll").write_bytes(b"")
            fake_proc = type("Proc", (), {"exe": lambda self: str(exe)})()
            with (
                patch.object(game_catalog, "catalogs", return_value=(set(), {}, {}, {})),
                patch.object(game_overlay.psutil, "Process", return_value=fake_proc),
            ):
                self.assertFalse(game_overlay.is_game(1234, "wallpaperui"))

    def test_steam_catalog_parses_sharded_v2a_appinfo(self):
        with TemporaryDirectory() as tmp:
            steam_root = Path(tmp) / "Steam"
            lib2 = Path(tmp) / "SteamLibrary"
            _write_libraryfolders(steam_root / "steamapps/libraryfolders.vdf", [steam_root, lib2])
            _write_manifest(lib2, 431960, "Wallpaper Engine", "wallpaper_engine")
            _write_manifest(lib2, 1091500, "Cyberpunk 2077", "Cyberpunk 2077")

            shard_dir = steam_root / "appcache/appinfo"
            shard_dir.mkdir(parents=True)
            (shard_dir / "appinfo_00.vdf").write_bytes(_build_v2a_shard([], shard_index=0))
            (shard_dir / "appinfo_72.vdf").write_bytes(
                _build_v2a_shard(
                    [
                        (
                            431960,
                            {
                                "common": {"name": "Wallpaper Engine", "type": "Application"},
                                "config": {"launch": {"0": {"executable": "launcher.exe"}}},
                            },
                        ),
                        (
                            1091500,
                            {
                                "common": {"name": "Cyberpunk 2077", "type": "Game"},
                                "config": {
                                    "launch": {
                                        "0": {
                                            "executable": r"bin\x64\Cyberpunk2077.exe",
                                            "config": {"oslist": "windows"},
                                        }
                                    }
                                },
                            },
                        ),
                    ],
                    shard_index=0x72,
                )
            )
            # A truncated/corrupt shard must not break the other valid shards.
            (shard_dir / "appinfo_ff.vdf").write_bytes(b"corrupt")

            catalog = game_catalog.steam_catalog(steam_root)
            we_dir = PureWindowsPath(lib2 / "steamapps/common/wallpaper_engine")
            cp_dir = PureWindowsPath(lib2 / "steamapps/common/Cyberpunk 2077")
            self.assertIn(we_dir, catalog)
            self.assertIn(cp_dir, catalog)
            self.assertEqual(catalog[we_dir][:3], (431960, "application", "Wallpaper Engine"))
            self.assertEqual(catalog[cp_dir][:3], (1091500, "game", "Cyberpunk 2077"))

            with patch.object(game_catalog, "catalogs", return_value=(set(), catalog, {}, {})):
                # Unlisted companion binary inside Wallpaper Engine is still NON_GAME via Steam application type.
                self.assertEqual(
                    game_catalog.classify(str(we_dir / "bin/apputil64.exe"), displayed=True),
                    game_catalog.NON_GAME,
                )
                self.assertEqual(
                    game_catalog.classify(str(cp_dir / "bin/x64/Cyberpunk2077.exe"), displayed=False),
                    ("game", "Cyberpunk 2077"),
                )

    def test_steam_catalog_parses_legacy_v29_appinfo_and_config_libraryfolders(self):
        with TemporaryDirectory() as tmp:
            steam_root = Path(tmp) / "Steam"
            _write_libraryfolders(steam_root / "config/libraryfolders.vdf", [steam_root])
            _write_manifest(steam_root, 431960, "Wallpaper Engine", "wallpaper_engine")
            vdf_path = steam_root / "appcache/appinfo.vdf"
            vdf_path.parent.mkdir(parents=True, exist_ok=True)
            vdf_path.write_bytes(
                _build_v29_file(
                    [
                        (
                            431960,
                            {
                                "common": {"name": "Wallpaper Engine", "type": "Application"},
                                "config": {},
                            },
                        )
                    ]
                )
            )

            catalog = game_catalog.steam_catalog(steam_root)
            we_dir = PureWindowsPath(steam_root / "steamapps/common/wallpaper_engine")
            self.assertEqual(catalog[we_dir][:3], (431960, "application", "Wallpaper Engine"))

    def test_find_steam_root_falls_back_when_registry_steampath_lacks_appinfo(self):
        with TemporaryDirectory() as tmp:
            stale_root = Path(tmp) / "StaleSteam"
            stale_root.mkdir()
            real_root = Path(tmp) / "RealSteam"
            _write_libraryfolders(real_root / "steamapps/libraryfolders.vdf", [real_root])
            _write_manifest(real_root, 431960, "Wallpaper Engine", "wallpaper_engine")
            vdf_path = real_root / "appcache/appinfo.vdf"
            vdf_path.parent.mkdir(parents=True, exist_ok=True)
            vdf_path.write_bytes(
                _build_v29_file(
                    [(431960, {"common": {"name": "Wallpaper Engine", "type": "Application"}, "config": {}})]
                )
            )

            # 1) Stale SteamPath falls back to SteamExe parent
            def reg_via_exe(hive, key, name):
                if name == "SteamPath":
                    return str(stale_root)
                if name == "SteamExe":
                    return str(real_root / "steam.exe")
                return ""

            with patch.object(game_catalog, "registry_value", side_effect=reg_via_exe):
                self.assertEqual(game_catalog.find_steam_root(0, ""), real_root)

            # 2) Stale SteamPath + missing SteamExe falls back to HKLM InstallPath
            def reg_via_hklm(hive, key, name):
                if name == "SteamPath":
                    return str(stale_root)
                if name == "InstallPath" and "WOW6432Node" in key:
                    return str(real_root)
                return ""

            with (
                patch.object(game_catalog, "registry_value", side_effect=reg_via_hklm),
                patch.object(game_catalog, "catalog_user", return_value=(Path(tmp) / "local", 0, "")),
            ):
                self.assertEqual(game_catalog.find_steam_root(0, ""), real_root)
                game_catalog.catalogs.cache_clear()
                apps, steam, _, _ = game_catalog.catalogs(0)
                self.assertIn(PureWindowsPath(real_root / "steam.exe"), apps)
                we_dir = PureWindowsPath(real_root / "steamapps/common/wallpaper_engine")
                self.assertEqual(steam[we_dir][:3], (431960, "application", "Wallpaper Engine"))

            # 3) Stale registry values fall back to ProgramFiles(x86)/Steam
            pf86 = Path(tmp) / "PF86"
            pf_steam = pf86 / "Steam"
            (pf_steam / "appcache/appinfo").mkdir(parents=True)
            (pf_steam / "appcache/appinfo/appinfo_00.vdf").write_bytes(_build_v2a_shard([]))

            def reg_stale_only(hive, key, name):
                return str(stale_root) if name == "SteamPath" else ""

            with (
                patch.object(game_catalog, "registry_value", side_effect=reg_stale_only),
                patch.dict(os.environ, {"ProgramFiles(x86)": str(pf86), "ProgramFiles": str(Path(tmp) / "PF")}),
            ):
                self.assertEqual(game_catalog.find_steam_root(0, ""), pf_steam)


if __name__ == "__main__":
    unittest.main()
