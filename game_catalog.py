"""Match Windows executable identities against the locally installed game catalogs."""
from collections import defaultdict
from functools import lru_cache
import json
import os
from pathlib import Path, PureWindowsPath
import re
import struct
import time
from xml.etree import ElementTree
if os.name == "nt":
    import winreg

UNKNOWN = "unknown", None
NON_GAME = "non_game", None
SIDE_ROLE = re.compile(r"launcher|battleye|anti.?cheat|start_protected_game|"
                       r"crash(?:report|handler)|uninstall|updater")
EMULATORS = {"dolphin.exe", "retroarch.exe"}
NON_GAME_STEMS = {"explorer", "dwm", "applicationframehost", "shellexperiencehost",
                  "chrome", "msedge", "firefox", "brave", "opera", "vivaldi", "msedgewebview2",
                  "steam", "steamwebhelper", "wallpaper32", "wallpaper64", "wallpaperui",
                  "wallpaperservice32", "wallpaperservice64", "webwallpaper64", "edgewallpaper64",
                  "discord", "codex"}
# These exact installation identities have a known front-end role.
APP_PATHS = (
    "Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe",
    "Tencent/Weixin/Weixin.exe", "Tencent/WeChat/WeChat.exe", "DAUM/PotPlayer/PotPlayerMini64.exe",
    "Epic Games/Launcher/Portal/Binaries/Win64/EpicGamesLauncher.exe",
    "Battle.net/Battle.net.exe", "Ubisoft/Ubisoft Game Launcher/UbisoftConnect.exe", "wegame.exe",
)


def normalized(value):
    return "".join(ch for ch in value.casefold() if ch.isalnum())


def registry_value(hive, key, name):
    try:
        with winreg.OpenKey(hive, key) as item:
            return winreg.QueryValueEx(item, name)[0]
    except OSError:
        return ""


def fields(path, keys):
    return dict(re.findall(r'(?m)^\s*"(' + keys + r')"\s+"([^"]*)"', path.read_text(encoding="utf-8-sig")))


def steam_tree(data, keys, pos=0):
    values = {}
    while data[pos] != 8:
        kind, index = struct.unpack_from("<BI", data, pos)
        key, pos = keys[index], pos + 5
        if kind == 0:
            value, pos = steam_tree(data, keys, pos)
        elif kind == 1:
            end = data.index(0, pos)
            value, pos = data[pos:end].decode("utf-8", errors="replace"), end + 1
        elif kind in (2, 3, 4, 6, 7, 10):
            size = 8 if kind in (7, 10) else 4
            value, pos = None, pos + size
        else:
            raise ValueError("unknown Steam field type")
        values[key] = value
    return values, pos + 1


def has_steam_appinfo(steam_root):
    steam_root = Path(steam_root)
    shard_dir = steam_root / "appcache/appinfo"
    return ((shard_dir.is_dir() and next(shard_dir.glob("appinfo_*.vdf"), None) is not None)
            or (steam_root / "appcache/appinfo.vdf").is_file())


def find_steam_root(hive, prefix):
    candidates = []
    steam_path = registry_value(hive, prefix + r"Software\Valve\Steam", "SteamPath")
    if steam_path:
        candidates.append(Path(steam_path))
    steam_exe = registry_value(hive, prefix + r"Software\Valve\Steam", "SteamExe")
    if steam_exe:
        candidates.append(Path(steam_exe).parent)
    if os.name == "nt":
        for key in (r"SOFTWARE\WOW6432Node\Valve\Steam", r"SOFTWARE\Valve\Steam"):
            install_path = registry_value(winreg.HKEY_LOCAL_MACHINE, key, "InstallPath")
            if install_path:
                candidates.append(Path(install_path))
    for var, default in (("ProgramFiles(x86)", r"C:\Program Files (x86)"), ("ProgramFiles", "")):
        base = os.environ.get(var, default)
        if base:
            candidates.append(Path(base) / "Steam")
    unique, seen = [], set()
    for candidate in candidates:
        key = PureWindowsPath(candidate)
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    for candidate in unique:
        if has_steam_appinfo(candidate):
            return candidate
    return unique[0] if unique else Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Steam"


def _read_steam_appinfo_v29(data, needed):
    magic, _, offset = struct.unpack_from("<IIQ", data)
    if magic != 0x07564429 or not 16 < offset < len(data):
        raise ValueError("unknown Steam appinfo format")
    keys = data[offset + 4:].decode("utf-8", errors="replace").split("\0")
    products, pos = {}, 16
    while pos + 8 < offset:
        app, size = struct.unpack_from("<II", data, pos)
        if not app:
            break
        end = pos + 8 + size
        if not pos + 68 < end <= offset:
            raise ValueError("invalid Steam entry size")
        if app in needed:
            try:
                products[app] = steam_tree(data[pos + 68:end], keys)[0]["appinfo"]
            except (ValueError, KeyError, IndexError, struct.error):
                pass
        pos = end
    return products


def _read_steam_appinfo_v2a(data, needed):
    if len(data) < 44:
        raise ValueError("truncated Steam sharded appinfo header")
    magic, _, _, _, entry_count, index_size, _, string_size, data_size = struct.unpack_from("<9I", data)
    if magic != 0x0756442a:
        raise ValueError("unknown Steam appinfo format")
    index_start = 44
    string_start = index_start + index_size
    data_start = string_start + string_size
    if data_start + data_size > len(data):
        raise ValueError("invalid Steam sharded appinfo bounds")
    if not entry_count:
        return {}
    if index_size < entry_count * 12 or index_size % entry_count:
        raise ValueError("invalid Steam sharded appinfo index")
    record_size = index_size // entry_count
    keys, products = None, {}
    for index in range(entry_count):
        app, offset, size = struct.unpack_from("<III", data, index_start + index * record_size)
        if app not in needed or size <= 20 or offset + size > data_size:
            continue
        if keys is None:
            keys = data[string_start:data_start].decode("utf-8", errors="replace").split("\0")
        try:
            payload = data[data_start + offset + 20:data_start + offset + size]
            products[app] = steam_tree(payload, keys)[0]["appinfo"]
        except (ValueError, KeyError, IndexError, struct.error):
            continue
    return products


def _steam_appinfo_products(steam_root, needed):
    shard_dir = steam_root / "appcache/appinfo"
    shards = sorted(shard_dir.glob("appinfo_*.vdf")) if shard_dir.is_dir() else []
    if shards:
        products, valid_shards = {}, 0
        for shard in shards:
            try:
                shard_products = _read_steam_appinfo_v2a(shard.read_bytes(), needed)
            except (OSError, ValueError, struct.error):
                continue
            valid_shards += 1
            products.update(shard_products)
        if valid_shards:
            return products
    data = (steam_root / "appcache/appinfo.vdf").read_bytes()
    if len(data) < 4:
        raise ValueError("truncated Steam appinfo file")
    magic, = struct.unpack_from("<I", data)
    if magic == 0x07564429:
        return _read_steam_appinfo_v29(data, needed)
    if magic == 0x0756442a:
        return _read_steam_appinfo_v2a(data, needed)
    raise ValueError("unknown Steam appinfo format")


def steam_catalog(steam_root):
    steam_root = Path(steam_root)
    libraries = [steam_root]
    for relative in ("steamapps/libraryfolders.vdf", "config/libraryfolders.vdf"):
        library_file = steam_root / relative
        if library_file.is_file():
            libraries.extend(Path(path.replace("\\\\", "\\")) for path in
                             re.findall(r'(?m)^\s*"path"\s+"([^"]+)"', library_file.read_text(encoding="utf-8-sig")))
            break
    installed = []
    for library in dict.fromkeys(libraries):
        for manifest in (library / "steamapps").glob("appmanifest_*.acf"):
            try:
                info = fields(manifest, "appid|name|installdir")
                directory = PureWindowsPath(library / "steamapps/common" / info["installdir"])
                installed.append((directory, int(info["appid"]), info["name"]))
            except (OSError, ValueError, KeyError):
                continue
    if not installed:
        return {}
    products = _steam_appinfo_products(steam_root, {app for _, app, _ in installed})
    result = {}
    for directory, app, name in installed:
        try:
            product = products[app]
            launches = product.get("config", {}).get("launch", {})
            direct = {}
            for launch in launches.values():
                if not isinstance(launch, dict):
                    continue
                exe = launch.get("executable", "")
                oslist = launch.get("config", {}).get("oslist", "")
                if exe.lower().endswith(".exe") and (not oslist or "windows" in oslist):
                    direct[directory / exe] = bool(SIDE_ROLE.search(exe.lower()) or
                        launch.get("type") in {"config", "editor"} or launch.get("config", {}).get("ownsdlc"))
            common = product["common"]
            title = common.get("name_localized", {}).get("schinese") or name
            kind = "application" if re.search(r"desktop pet|desktop buddy|桌宠", title.casefold()) else common["type"].lower()
            result[directory] = (app, kind, name, direct)
        except (ValueError, KeyError, TypeError):
            continue
    return result


def windows_catalog(path):
    data = path.read_bytes()
    offset = sum(struct.unpack_from("<II", data, 12))
    if not 20 <= offset < len(data):
        raise ValueError("invalid Windows catalog offset")
    result = defaultdict(list)
    while offset < len(data):
        size, width = struct.unpack_from("<IH", data, offset)
        end = offset + size
        p = offset + 6 + width
        if width % 2 or not offset + 6 < p <= end <= len(data):
            raise ValueError("invalid Windows catalog entry")
        key = data[offset + 6:p].decode("utf-16le").casefold()
        flags, count = struct.unpack_from("<HH", data, p)
        # The compact record stores the count in its first word.
        count, p = (flags, p + 4) if flags < 4 else (count, p + 6)
        restrictions = []
        for _ in range(count):
            field, length = struct.unpack_from("<II", data, p)
            p += 8
            if field not in (1, 2) or length % 2 or p + length > end:
                break
            restrictions.append(data[p:p + length].decode("utf-16le").casefold())
            p += length
            if length > 2 and p + 2 <= end and struct.unpack_from("<H", data, p)[0] == length:
                p += 2
        else:
            result[key].append(tuple(restrictions))
        offset = end
    return result


def nvidia_catalog(path):
    result = defaultdict(list)
    for product in ElementTree.parse(path).getroot():
        name = product.findtext("DisplayName")
        creative = product.findtext("IsCreativeApplication") == "true"
        for version in product.iter("Version"):
            apps = {entry.text for entry in version.findall("SteamAppIds/id")}
            for profile in version.findall("DriverProfile"):
                if name and profile.text:
                    exe = PureWindowsPath(profile.text)
                    if exe.suffix.casefold() == ".exe":
                        result[exe.name.casefold()].append((exe, name, product.get("name", ""), apps, creative))
    return result


def load_catalog(read, path):
    try:
        return read(path)
    except (OSError, ValueError, IndexError, struct.error, ElementTree.ParseError, RecursionError):
        return {}


def catalog_user():
    root = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
    if root.parent.parent.name.casefold() == "systemprofile":
        # The live service runs as LocalSystem. Read the same installed game
        # identities as its registered interactive user, without changing HKCU.
        try:
            config = Path(r"E:\PCConfig\registries\remote_computer_mcp.json")
            sid = json.loads(config.read_text(encoding="utf-8-sig"))["boot_service"]["interactive_user_sid"]
            if sid:
                local = registry_value(winreg.HKEY_USERS,
                    sid + r"\Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders", "Local AppData")
                if not local:
                    profile = registry_value(winreg.HKEY_LOCAL_MACHINE,
                        rf"Software\Microsoft\Windows NT\CurrentVersion\ProfileList\{sid}", "ProfileImagePath")
                    if profile:
                        local = Path(os.path.expandvars(profile)) / "AppData/Local"
                return Path(local or root), winreg.HKEY_USERS, sid + "\\"
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return root, winreg.HKEY_CURRENT_USER, ""


def registered_packages(hive, prefix):
    base = prefix + r"System\GameConfigStore\Children"
    with winreg.OpenKey(hive, base) as key:
        for index in range(winreg.QueryInfoKey(key)[0]):
            item = str(registry_value(hive, base + "\\" + winreg.EnumKey(key, index), "UtmItemId"))
            if item.startswith("P~"):
                yield item[2:].casefold()


@lru_cache(maxsize=128)
def package_identity(path, _minute):
    windows = catalogs(_minute)[2]
    for parent in path.parents:
        if parent.parent.name.casefold() != "windowsapps":
            continue
        name, *details = parent.name.split("_")
        family = f"{name}_{details[-1]}".casefold() if details else ""
        if family == "microsoft.gamingapp_8wekyb3d8bbwe":
            return NON_GAME
        if not any(aumid.startswith(family + "!") for aumid in windows):
            return NON_GAME
        manifest = load_catalog(ElementTree.parse, Path(parent) / "AppxManifest.xml")
        if manifest:
            for app in manifest.findall(".//{*}Application"):
                aumid = family + "!" + app.get("Id", "").casefold()
                if parent / app.get("Executable", "") == path and aumid in windows:
                    return "game", manifest.findtext("./{*}Properties/{*}DisplayName") or name
        return UNKNOWN
    return NON_GAME


@lru_cache(maxsize=2)
def catalogs(_minute):
    root, hive, prefix = catalog_user()
    steam_root = find_steam_root(hive, prefix)
    known_apps = {PureWindowsPath(steam_root / "steam.exe")}
    for var in ("ProgramFiles", "ProgramFiles(x86)"):
        if os.environ.get(var):
            known_apps.update(PureWindowsPath(os.environ[var], app) for app in APP_PATHS)
    known_apps.add(PureWindowsPath(os.environ.get("WINDIR", r"C:\Windows"), "explorer.exe"))
    windows = load_catalog(windows_catalog, root / "Microsoft/GameDVR/KnownGameList.bin")
    try:
        windows.update({app: [()] for app in registered_packages(hive, prefix)})
    except OSError:
        pass
    return (known_apps, load_catalog(steam_catalog, steam_root), windows,
            load_catalog(nvidia_catalog, root / "NVIDIA Corporation/NVIDIA App/NvBackend/ApplicationOntology/data/fingerprint.db"))


def classify(executable, parent_process=None, *, displayed=False):
    path = PureWindowsPath(executable or "")
    if os.name != "nt" or not path.is_absolute() or path.suffix.casefold() != ".exe":
        return UNKNOWN
    minute = time.monotonic() // 60
    apps, steam, windows, nvidia = catalogs(minute)
    if path in apps or path.stem.casefold() in NON_GAME_STEMS or (displayed and SIDE_ROLE.search(path.name.casefold())):
        return NON_GAME
    if "windowsapps" in (part.casefold() for part in path.parts):
        return package_identity(path, minute)
    observed = ("game", None) if displayed else UNKNOWN
    if path.name.casefold() in EMULATORS:
        return observed
    directory = "\\" + str(path.parent).casefold() + "\\"
    windows_match = any(all(f"\\{part}\\" in directory for part in required)
                        for required in windows.get(path.name.casefold(), ()))
    profiles = nvidia.get(path.name.casefold(), ())
    for parent in path.parents:
        if parent not in steam:
            continue
        app, kind, title, direct = steam[parent]
        if kind in {"application", "tool", "config", "dlc"}:
            return NON_GAME
        if kind != "game":
            return UNKNOWN
        if direct.get(path) or SIDE_ROLE.search(str(path.relative_to(parent)).casefold()):
            return NON_GAME
        render = any(str(app) in ids and not creative and path.relative_to(parent) == exe
                     for exe, _, _, ids, creative in profiles)
        launcher = PureWindowsPath(parent_process or "").name.casefold()
        launched_by_game = bool(launcher and any(not side and entry.name.casefold() == launcher
                                                 for entry, side in direct.items()))
        if render or path in direct or launched_by_game or (windows_match and normalized(title) == normalized(path.stem)):
            return "game", title
        return ("game", title) if displayed else UNKNOWN
    if windows_match and not SIDE_ROLE.search(path.name.casefold()):
        parts = {normalized(part) for part in path.parent.parts}
        matched = {(name, creative) for exe, name, identity, _, creative in profiles
                   if PureWindowsPath(*path.parts[-len(exe.parts):]) == exe
                   and (normalized(name) in parts or normalized(identity) in parts)}
        if len(matched) == 1:
            name, creative = next(iter(matched))
            return NON_GAME if creative else ("game", name)
        return observed
    return observed if displayed and not any(row[-1] for row in profiles) else NON_GAME
