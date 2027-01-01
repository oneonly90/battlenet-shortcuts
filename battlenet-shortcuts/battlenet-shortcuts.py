#!/usr/bin/env python3
"""Battle.net Shortcuts

Finds the games installed in Battle.net (run through Lutris) and creates a
shortcut for each one that opens Battle.net right on that game's page.
Games and names come from Battle.net's own files, there is no hard-coded list.

With a window:           python3 battlenet-shortcuts.py
List only:               python3 battlenet-shortcuts.py --list
Everything, no window:   python3 battlenet-shortcuts.py --all
Automatic mode on/off:   python3 battlenet-shortcuts.py --auto-on
                         python3 battlenet-shortcuts.py --auto-off

The program never changes Battle.net or the games. In Lutris it only adds its
own entries and only removes those (recognised by the launch_uid command).
The Lutris database is backed up before entries are added or removed.

The launch_uid command and the layout of the Battle.net catalog were learned
from the battlenet-linux project: https://github.com/FerMPY/battlenet-linux
"""

import argparse
import contextlib
import fcntl
import json
import mmap
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("PyYAML is missing. Please install it: sudo dnf install python3-pyyaml")

HOME = Path.home()
DATA_HOME = Path(os.environ.get("XDG_DATA_HOME") or HOME / ".local/share")
CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config")
LUTRIS_DATA = DATA_HOME / "lutris"
APP_DATA = DATA_HOME / "battlenet-shortcuts"
MENU_DIR = DATA_HOME / "applications"
PRODUCT_DB = "drive_c/ProgramData/Battle.net/Agent/product.db"
AGGREGATE = "drive_c/ProgramData/Battle.net/Agent/aggregate.json"

CACHE_FILES = "drive_c/users/*/AppData/Local/Battle.net/Cache/*/*/*"
SYSTEMD_DIR = CONFIG_HOME / "systemd/user"
UNIT = "battlenet-shortcuts"
SETTINGS = APP_DATA / "settings.json"
INSTALLED_COPY = APP_DATA / "battlenet-shortcuts.py"
SETTLE_SECONDS = 20  # Battle.net often writes its list several times in a row
NOT_GAMES = {"agent", "bna", "battle.net", "bdko", "bts"}


class AppError(Exception):
    """Error whose message can be shown to the user as is."""


@dataclass
class Client:
    """A Battle.net entry in Lutris."""

    prefix: Path
    exe: Path
    config: dict


@dataclass
class Game:
    uid: str
    name: str
    folder: Path
    flavor: str
    client: Client
    lutris_id: int | None = None
    slug: str = ""

    @property
    def args(self):
        # "launch_uid" only selects the game in Battle.net, it does not start it.
        return f'--exec="launch_uid {self.uid}"'


@dataclass
class Orphan:
    """An entry made by this program for a game that is no longer installed."""

    name: str
    uid: str
    lutris_id: int
    slug: str
    file: Path


@contextlib.contextmanager
def lock():
    """Keeps the window and the automatic mode from changing things at the same time."""
    APP_DATA.mkdir(parents=True, exist_ok=True)
    with open(APP_DATA / "lock", "w", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def load_settings():
    settings = {"desktop": True, "menu": True, "known": []}
    try:
        settings.update(json.loads(SETTINGS.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        pass
    return settings


def save_settings(**changes):
    settings = load_settings() | changes
    APP_DATA.mkdir(parents=True, exist_ok=True)
    temporary = SETTINGS.with_suffix(".new")
    temporary.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    temporary.replace(SETTINGS)


# ---------------------------------------------------------------- product.db


def read_varint(data, pos):
    result = shift = 0
    while True:
        byte = data[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7


def fields(data):
    """Split a protobuf message into {field number: [values]}."""
    out, pos = {}, 0
    while pos < len(data):
        key, pos = read_varint(data, pos)
        number, kind = key >> 3, key & 7
        if kind == 0:
            value, pos = read_varint(data, pos)
        elif kind == 2:
            size, pos = read_varint(data, pos)
            if pos + size > len(data):
                raise ValueError("truncated data")
            value, pos = data[pos : pos + size], pos + size
        elif kind in (1, 5):
            size = 8 if kind == 1 else 4
            value, pos = data[pos : pos + size], pos + size
        else:
            raise ValueError("unknown field type")
        out.setdefault(number, []).append(value)
    return out


def text(message, number):
    value = message.get(number, [b""])[0]
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else ""


def read_products(path):
    """Return (uid, product, Windows path, subfolder, installed)."""
    try:
        products = []
        for raw in fields(path.read_bytes()).get(1, []):
            install = fields(raw)
            settings = fields(install.get(3, [b""])[0])
            state = fields(install.get(4, [b""])[0])
            base = fields(state.get(1, [b""])[0])
            flavor = ""
            for values in settings.values():
                for value in values:
                    if isinstance(value, bytes) and re.fullmatch(rb"_[a-z0-9_]+_", value):
                        flavor = value.decode()
            installed = bool(base.get(1, [0])[0])
            products.append((text(install, 1), text(install, 2), text(settings, 1), flavor, installed))
        if not {product[0] for product in products} & {"agent", "battle.net"}:
            # Battle.net always lists itself. If it is missing, the file is being written or
            # damaged, and nothing may be treated as uninstalled.
            raise ValueError("incomplete list")
        return products
    except (OSError, ValueError, IndexError, TypeError) as error:
        raise AppError(f"Cannot read the Battle.net game list:\n{path}\n({error})") from error


def to_linux_path(windows_path, prefix):
    match = re.match(r"([A-Za-z]):[/\\]*(.*)", windows_path)
    if not match:
        return None
    drive, rest = match[1].lower(), match[2].replace("\\", "/")
    root = prefix / "drive_c" if drive == "c" else prefix / "dosdevices" / f"{drive}:"
    return root / rest


def read_catalog(prefix):
    """Return {uid: name} from the Battle.net cache."""
    catalogs = []
    for path in prefix.glob(CACHE_FILES):
        try:
            with open(path, "rb") as handle:
                if handle.read(1) != b"{":
                    continue  # images and other files
                content = json.loads(b"{" + handle.read())
            changed = path.stat().st_mtime
        except (OSError, ValueError):
            continue
        key = content.get("fragment_id")
        if isinstance(key, str) and isinstance(content.get("products"), list):
            catalogs.append((len(key), -changed, content))

    names = {}
    # The first match wins: short catalog names before long ones ("world_of_warcraft"
    # before "world_of_warcraft_cn") and new copies before old ones.
    for _length, _age, content in sorted(catalogs, key=lambda entry: entry[:2]):
        try:
            texts = content.get("strings", {}).get("default", {})
            for product in content["products"]:
                base = product.get("base", {})
                main_kind = base.get("default_product_type")
                title = texts.get(base.get("name"))
                for kind, own in base.get("types", {}).items():
                    uid = own.get("uid") or (str(product.get("id")).lower() if kind == main_kind else None)
                    name = texts.get(own.get("selector_display_name")) or texts.get(own.get("name")) or title
                    if not uid or not name or uid in names:
                        continue
                    if re.fullmatch(r"PTR|Public Test Realm", name) and title:
                        name = f"{title} {name}"
                    names[uid] = name
        except (AttributeError, KeyError, TypeError):
            continue  # layout has changed, the folder name is used instead
    return names


# -------------------------------------------------------------------- Lutris


def find_database():
    path = LUTRIS_DATA / "pga.db"
    if not path.is_file():
        raise AppError(f"Lutris was not found ({path} is missing).")
    return path


def config_dir(configpath=None):
    """Folder of the Lutris game configs (differs between versions)."""
    places = [LUTRIS_DATA / "games", CONFIG_HOME / "lutris/games"]
    if configpath:
        for place in places:
            if (place / f"{configpath}.yml").is_file():
                return place
        return None
    return next((place for place in places if place.is_dir()), places[0])


def lutris_entries():
    database = sqlite3.connect(f"{find_database().as_uri()}?mode=ro", uri=True)
    try:
        rows = database.execute(
            "SELECT id, slug, configpath, directory, name FROM games WHERE runner = 'wine' AND installed = 1"
        ).fetchall()
    except sqlite3.Error as error:
        raise AppError(f"Cannot read the Lutris database: {error}") from error
    finally:
        database.close()
    for game_id, slug, configpath, directory, name in rows:
        place = config_dir(configpath) if configpath else None
        if not place:
            continue
        file = place / f"{configpath}.yml"
        try:
            config = yaml.safe_load(file.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            continue
        game = config.get("game") or {}
        exe = str(game.get("exe") or "")
        if not re.search(r"battle\.net( launcher)?\.exe$", exe, re.IGNORECASE):
            continue
        prefix = Path(game.get("prefix") or directory or "/").expanduser()
        exe_path = Path(exe).expanduser()
        if not exe_path.is_absolute():
            exe_path = prefix / exe_path
        yield game_id, slug, prefix, exe_path, str(game.get("args") or "").strip(), config, file, name


def scan():
    """Return (installed games, entries for games that are no longer installed)."""
    entries = list(lutris_entries())
    clients = {}
    # Entries without arguments first: that is the actual Battle.net entry.
    for _id, _slug, prefix, exe, _args, config, _file, _name in sorted(entries, key=lambda entry: bool(entry[4])):
        if prefix not in clients and (prefix / PRODUCT_DB).is_file():
            direct = exe.with_name("Battle.net.exe")
            clients[prefix] = Client(prefix, direct if direct.is_file() else exe, config)
    if not clients:
        raise AppError(
            "No configured Battle.net was found in Lutris.\n"
            "Start Battle.net through Lutris once, then try again."
        )

    games, orphans = [], []
    for client in clients.values():
        catalog = read_catalog(client.prefix)
        present = set()
        for uid, product, windows_path, flavor, installed in read_products(client.prefix / PRODUCT_DB):
            if not re.fullmatch(r"[A-Za-z0-9_-]+", uid):
                continue
            if installed:
                # Even without its folder: that may be on a drive that is not mounted right now.
                present.add(uid)
            if not installed or {uid.lower(), product.lower()} & NOT_GAMES:
                continue
            folder = to_linux_path(windows_path, client.prefix)
            if not folder or not folder.is_dir():
                continue
            name = catalog.get(uid) or catalog.get(product) or folder.name
            game = Game(uid, name, folder, flavor, client)
            game.slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
            for game_id, slug, prefix, _exe, args, _config, _file, _name in entries:
                if prefix == client.prefix and args == game.args:
                    game.lutris_id, game.slug = game_id, slug
                    break
            games.append(game)
        for game_id, slug, prefix, _exe, args, _config, file, name in entries:
            own = re.fullmatch(r'--exec="launch_uid ([A-Za-z0-9_-]+)"', args)
            if prefix == client.prefix and own and own[1] not in present:
                orphans.append(Orphan(name, own[1], game_id, slug, file))
    return sorted(games, key=lambda game: game.name), orphans


def backup_database(database):
    APP_DATA.mkdir(parents=True, exist_ok=True)
    backup = APP_DATA / f"lutris-backup-{time.strftime('%Y%m%d-%H%M%S')}.db"
    if not backup.exists():
        copy = sqlite3.connect(backup)
        try:
            database.backup(copy)
        finally:
            copy.close()
    for old in sorted(APP_DATA.glob("lutris-backup-*.db"))[:-5]:
        old.unlink(missing_ok=True)


def add_to_lutris(game):
    """Create the Lutris entry (with its own copy of the Battle.net settings)."""
    database_path = find_database()
    source = game.client.config
    config = {
        "game": {
            "arch": (source.get("game") or {}).get("arch", "win64"),
            "exe": str(game.client.exe),
            "prefix": str(game.client.prefix),
        },
        "system": source.get("system") or {},
        "wine": source.get("wine") or {},
    }
    config["game"]["args"] = game.args

    now = int(time.time())
    folder = config_dir()
    folder.mkdir(parents=True, exist_ok=True)
    stamp = now
    while (folder / f"{game.slug}-{stamp}.yml").exists():
        stamp += 1
    config_file = folder / f"{game.slug}-{stamp}.yml"

    database = sqlite3.connect(database_path, timeout=10)
    try:
        backup_database(database)
        config_file.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
        values = {
            "name": game.name,
            "sortname": "",
            "slug": game.slug,
            "platform": "Windows",
            "runner": "wine",
            # Empty on purpose: otherwise Lutris might offer to delete the
            # whole Battle.net folder when this entry is removed.
            "directory": "",
            "installed": 1,
            "installed_at": now,
            "configpath": config_file.stem,
            "playtime": 0,
        }
        existing = {row[1] for row in database.execute("PRAGMA table_info(games)")}
        values = {key: value for key, value in values.items() if key in existing}
        with database:
            cursor = database.execute(
                f"INSERT INTO games ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                list(values.values()),
            )
        game.lutris_id = cursor.lastrowid
    except (sqlite3.Error, OSError) as error:
        config_file.unlink(missing_ok=True)
        raise AppError(f"{game.name}: Could not create the Lutris entry ({error}).") from error
    finally:
        database.close()


def remove_orphan(orphan):
    """Remove the shortcuts, icon and Lutris entry of an uninstalled game."""
    database = sqlite3.connect(find_database(), timeout=10)
    try:
        backup_database(database)
        shutil.copy2(orphan.file, APP_DATA / f"{orphan.file.name}.backup")
        with database:
            database.execute("DELETE FROM games WHERE id = ?", (orphan.lutris_id,))
    except (sqlite3.Error, OSError) as error:
        raise AppError(f"{orphan.name}: Could not remove the Lutris entry ({error}).") from error
    finally:
        database.close()
    leftovers = [folder / shortcut_name(orphan) for folder in (desktop_dir(), MENU_DIR)]
    leftovers += [orphan.file, *(APP_DATA / "icons" / (orphan.slug + end) for end in (".png", ".ico"))]
    for path in leftovers:
        path.unlink(missing_ok=True)
    return f"{orphan.name}: removed, the game is no longer installed"


# ------------------------------------------------------------------- Icons


def extract_icon(exe):
    """Extract the icon from a Windows EXE and return it as ICO data."""
    with open(exe, "rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:

        def unpack(form, offset):
            return struct.unpack_from(form, data, offset)

        pe = unpack("<I", 0x3C)[0]
        if data[:2] != b"MZ" or data[pe : pe + 4] != b"PE\0\0":
            return None
        section_count = unpack("<H", pe + 6)[0]
        optional_size = unpack("<H", pe + 20)[0]
        optional = pe + 24
        directories = optional + (112 if unpack("<H", optional)[0] == 0x20B else 96)
        resource_rva = unpack("<I", directories + 16)[0]
        sections = [unpack("<IIII", optional + optional_size + 40 * i + 8) for i in range(section_count)]

        def offset_of(rva):
            for virtual_size, address, raw_size, raw in sections:
                if address <= rva < address + max(virtual_size, raw_size):
                    return rva - address + raw
            raise ValueError("address not found")

        if not resource_rva:
            return None
        root = offset_of(resource_rva)

        def children(offset):
            named, numbered = unpack("<HH", offset + 12)
            return [unpack("<II", offset + 16 + 8 * i) for i in range(named + numbered)]

        def first_leaf(target):
            for _level in range(4):
                if not target & 0x80000000:
                    rva, size = unpack("<II", root + target)
                    start = offset_of(rva)
                    return data[start : start + size]
                target = children(root + (target & 0x7FFFFFFF))[0][1]
            raise ValueError("icon directory nested too deeply")

        types = dict(children(root))
        if 3 not in types or 14 not in types:
            return None
        images = dict(children(root + (types[3] & 0x7FFFFFFF)))
        group = first_leaf(children(root + (types[14] & 0x7FFFFFFF))[0][1])

        best = None
        for index in range(struct.unpack_from("<H", group, 4)[0]):
            entry = group[6 + 14 * index : 20 + 14 * index]
            width, bits, image_id = entry[0] or 256, *struct.unpack_from("<HxxxxH", entry, 6)
            if image_id in images and (best is None or (width, bits) > best[0]):
                best = ((width, bits), entry, image_id)
        if not best:
            return None
        image = first_leaf(images[best[2]])
        return struct.pack("<HHH", 0, 1, 1) + best[1][:8] + struct.pack("<II", len(image), 22) + image


def icon_sources(game):
    """Candidate EXE files for the icon, best match first."""
    sources = []
    try:
        listed = json.loads((game.client.prefix / AGGREGATE).read_text(encoding="utf-8"))["installed"]
        for item in listed:
            path = to_linux_path(item.get("icon_path", ""), game.client.prefix)
            if path and path.is_relative_to(game.folder / game.flavor):
                sources.append(path)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    for folder in (game.folder / game.flavor, game.folder):
        found = [
            path
            for path in folder.glob("*.exe")
            if not re.search(r"error|crash|unins|repair|setup|browser", path.name, re.IGNORECASE)
        ]
        sources += sorted(found, key=lambda path: path.stat().st_size, reverse=True)
    return [path for path in sources if path.is_file()]


def make_icon(game):
    for exe in icon_sources(game):
        try:
            icon = extract_icon(exe)
            if not icon:
                continue
            folder = APP_DATA / "icons"
            folder.mkdir(parents=True, exist_ok=True)
            if icon[22:30] == b"\x89PNG\r\n\x1a\n":
                target = folder / f"{game.slug}.png"
                target.write_bytes(icon[22:])
            else:
                target = folder / f"{game.slug}.ico"
                target.write_bytes(icon)
            return str(target)
        except (OSError, ValueError, IndexError, struct.error):
            continue
    return "lutris"


# ------------------------------------------------------------- Shortcuts


def desktop_dir():
    try:
        content = (CONFIG_HOME / "user-dirs.dirs").read_text(encoding="utf-8")
        match = re.search(r'^XDG_DESKTOP_DIR="(.+)"', content, re.MULTILINE)
        if match:
            return Path(match[1].replace("$HOME", str(HOME)))
    except OSError:
        pass
    return HOME / "Desktop"


def shortcut_name(game):
    # Same file name that Lutris itself uses, so there are no duplicates.
    return f"net.lutris.{game.slug}-{game.lutris_id}.desktop"


def has_shortcut(game, folder):
    return game.lutris_id is not None and (folder / shortcut_name(game)).exists()


def create_shortcuts(game, desktop=True, menu=True):
    """Create missing shortcuts and return a message."""
    lutris = shutil.which("lutris")
    if not lutris:
        raise AppError("The program 'lutris' was not found.")
    if game.lutris_id is None:
        add_to_lutris(game)
    content = "\n".join(
        [
            "[Desktop Entry]",
            "Type=Application",
            f"Name={game.name}",
            f"Comment={game.name}: open its page in Battle.net",
            f"Icon={make_icon(game)}",
            f"Exec=env LUTRIS_SKIP_INIT=1 {lutris} lutris:rungameid/{game.lutris_id}",
            "Categories=Game;",
            "",
        ]
    )
    created = []
    for wanted, folder, label in ((desktop, desktop_dir(), "Desktop"), (menu, MENU_DIR, "Menu")):
        if not wanted or has_shortcut(game, folder):
            continue
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / shortcut_name(game)
        target.write_text(content, encoding="utf-8")
        target.chmod(0o755)
        if label == "Desktop" and shutil.which("gio"):  # only needed on GNOME
            subprocess.run(
                ["gio", "set", str(target), "metadata::trusted", "true"], capture_output=True, check=False
            )
        created.append(label)
    return f"{game.name}: " + (f"created ({', '.join(created)})" if created else "already there")


def status(game):
    places = [
        label
        for folder, label in ((desktop_dir(), "Desktop"), (MENU_DIR, "Menu"))
        if has_shortcut(game, folder)
    ]
    return "Shortcut exists: " + ", ".join(places) if places else "No shortcut yet"


# ----------------------------------------------------------------- Automatic mode


def run_automatic():
    """Started by systemd whenever Battle.net changes its game list."""
    time.sleep(SETTLE_SECONDS)
    with lock():
        games, orphans = scan()
        settings = load_settings()
        known = set(settings["known"])
        results = []
        for game in games:
            # New games only: a shortcut the user deleted is not created again.
            if game.uid not in known and game.lutris_id is None:
                results.append(create_shortcuts(game, settings["desktop"], settings["menu"]))
        for orphan in orphans:
            results.append(remove_orphan(orphan))
        gone = {orphan.uid for orphan in orphans}
        save_settings(known=sorted((known | {game.uid for game in games}) - gone))
    for result in results:
        print(result)
    if results and shutil.which("notify-send"):
        subprocess.run(
            ["notify-send", "-a", "Battle.net Shortcuts", "Battle.net Shortcuts", "\n".join(results)],
            capture_output=True,
            check=False,
        )


def systemctl(*arguments):
    try:
        result = subprocess.run(
            ["systemctl", "--user", *arguments], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise AppError(f"Cannot reach systemd ({error}).") from error
    return result


def automatic_enabled():
    return (SYSTEMD_DIR / f"{UNIT}.path").is_file()


def install_copy():
    """Keep a copy so the automatic mode works even if the original file is deleted."""
    source = Path(__file__).resolve()
    APP_DATA.mkdir(parents=True, exist_ok=True)
    if source != INSTALLED_COPY.resolve():
        shutil.copyfile(source, INSTALLED_COPY)


def enable_automatic():
    prefixes = {entry[2] for entry in lutris_entries() if (entry[2] / PRODUCT_DB).is_file()}
    if not prefixes:
        raise AppError("No configured Battle.net was found in Lutris.")
    install_copy()
    python = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else sys.executable

    def escape(value):
        return str(value).replace("%", "%%")

    watched = "\n".join(f"PathChanged={escape(prefix / PRODUCT_DB)}" for prefix in sorted(prefixes))
    SYSTEMD_DIR.mkdir(parents=True, exist_ok=True)
    (SYSTEMD_DIR / f"{UNIT}.path").write_text(
        f"""[Unit]
Description=Watch for installed or removed Battle.net games

[Path]
{watched}

[Install]
WantedBy=default.target
""",
        encoding="utf-8",
    )
    (SYSTEMD_DIR / f"{UNIT}.service").write_text(
        f"""[Unit]
Description=Update the Battle.net game shortcuts
StartLimitIntervalSec=0

[Service]
Type=oneshot
ExecStart="{python}" "{escape(INSTALLED_COPY)}" --auto

[Install]
WantedBy=default.target
""",
        encoding="utf-8",
    )
    # The service also runs once at every login to catch up on missed changes.
    for arguments in (
        ("daemon-reload",),
        ("enable", f"{UNIT}.service"),
        ("enable", "--now", f"{UNIT}.path"),
        ("start", "--no-block", f"{UNIT}.service"),
    ):
        result = systemctl(*arguments)
        if result.returncode:
            detail = result.stderr.strip()
            with contextlib.suppress(AppError):
                disable_automatic()
            raise AppError(f"Could not turn on the automatic mode:\n{detail}")
    return "Automatic mode is on"


def disable_automatic():
    units = [f"{UNIT}.path", f"{UNIT}.service"]
    try:
        systemctl("disable", "--now", *units)
    finally:
        for unit in units:
            (SYSTEMD_DIR / unit).unlink(missing_ok=True)
        INSTALLED_COPY.unlink(missing_ok=True)
    systemctl("daemon-reload")
    return "Automatic mode is off, your shortcuts stay"


def apply(selected, desktop, menu):
    """Apply the selected changes (selected=None: all of them)."""
    results = []
    with lock():
        games, orphans = scan()  # read again, the automatic mode may have been faster
        for item in [*games, *orphans]:
            if selected is not None and key_of(item) not in selected:
                continue
            try:
                if isinstance(item, Orphan):
                    results.append(remove_orphan(item))
                else:
                    results.append(create_shortcuts(item, desktop, menu))
            except (AppError, OSError) as error:
                results.append(str(error))
        gone = {orphan.uid for orphan in orphans}
        known = set(load_settings()["known"]) | {game.uid for game in games if game.lutris_id is not None}
        save_settings(desktop=desktop, menu=menu, known=sorted(known - gone))
    return results


def key_of(item):
    if isinstance(item, Orphan):
        return ("gone", item.lutris_id)
    return (str(item.client.prefix), item.uid)


# ------------------------------------------------------------------- Window


def run_window():
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk
    except (ImportError, ValueError):
        sys.exit("GTK 3 is missing. To run without a window: python3 battlenet-shortcuts.py --all")

    window = Gtk.Window(title="Battle.net Shortcuts")
    window.set_default_size(540, 420)
    window.connect("destroy", Gtk.main_quit)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin=18)
    window.add(box)

    headline = Gtk.Label(xalign=0, wrap=True)
    box.pack_start(headline, False, False, 0)
    listing = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
    scroller = Gtk.ScrolledWindow(shadow_type=Gtk.ShadowType.IN)
    scroller.add(listing)
    box.pack_start(scroller, True, True, 0)

    options = Gtk.Box(spacing=18)
    saved = load_settings()
    on_desktop = Gtk.CheckButton(label="On the desktop", active=saved["desktop"])
    in_menu = Gtk.CheckButton(label="In the application menu", active=saved["menu"])
    options.pack_start(on_desktop, False, False, 0)
    options.pack_start(in_menu, False, False, 0)
    box.pack_start(options, False, False, 0)
    automatic = Gtk.CheckButton(label="Keep up to date automatically", active=automatic_enabled())
    automatic.set_tooltip_text(
        "Creates shortcuts for newly installed games and removes those of uninstalled games."
    )
    box.pack_start(automatic, False, False, 0)

    buttons = Gtk.Box(spacing=12)
    refresh_button = Gtk.Button(label="Search again")
    create_button = Gtk.Button(label="Apply")
    create_button.get_style_context().add_class("suggested-action")
    buttons.pack_start(refresh_button, False, False, 0)
    buttons.pack_end(create_button, False, False, 0)
    box.pack_start(buttons, False, False, 0)
    message = Gtk.Label(xalign=0, wrap=True, selectable=True)
    box.pack_start(message, False, False, 0)

    rows = []

    def update_button(*_args):
        create_button.set_sensitive(
            any(check.get_active() for _item, check in rows) and (on_desktop.get_active() or in_menu.get_active())
        )

    def refresh(*_args, keep_message=False):
        rows.clear()
        for child in listing.get_children():
            listing.remove(child)
        if not keep_message:
            message.set_text("")
        try:
            games, orphans = scan()
            headline.set_text(
                "Found 1 installed game:" if len(games) == 1 else f"Found {len(games)} installed games:"
            )
        except AppError as error:
            games, orphans = [], []
            headline.set_text(str(error))
        for item in [*games, *orphans]:
            gone = isinstance(item, Orphan)
            check = Gtk.CheckButton(margin=8)
            detail = "No longer installed, its shortcut will be removed" if gone else status(item)
            check.add(Gtk.Label(label=f"{item.name}\n{detail}", xalign=0, margin_start=6))
            check.set_active(gone or not has_shortcut(item, desktop_dir()))
            check.connect("toggled", update_button)
            listing.add(check)
            rows.append((item, check))
        listing.show_all()
        update_button()

    def create(*_args):
        selected = {key_of(item) for item, check in rows if check.get_active()}
        try:
            results = apply(selected, on_desktop.get_active(), in_menu.get_active())
        except (AppError, OSError) as error:
            results = [str(error)]
        message.set_text("\n".join(results))
        refresh(keep_message=True)

    def toggle_automatic(*_args):
        if automatic.get_active() == automatic_enabled():
            return
        try:
            if automatic.get_active():
                save_settings(desktop=on_desktop.get_active(), menu=in_menu.get_active())
                message.set_text(enable_automatic())
            else:
                message.set_text(disable_automatic())
        except (AppError, OSError) as error:
            message.set_text(str(error))
            automatic.set_active(automatic_enabled())

    refresh_button.connect("clicked", refresh)
    create_button.connect("clicked", create)
    on_desktop.connect("toggled", update_button)
    in_menu.connect("toggled", update_button)
    automatic.connect("toggled", toggle_automatic)
    refresh()
    window.show_all()
    Gtk.main()


def main():
    parser = argparse.ArgumentParser(description="Create shortcuts for installed Battle.net games")
    parser.add_argument("--list", action="store_true", help="only list the games found, change nothing")
    parser.add_argument("--all", action="store_true", help="create and clean up everything without a window")
    parser.add_argument("--auto-on", action="store_true", help="keep the shortcuts up to date automatically")
    parser.add_argument("--auto-off", action="store_true", help="turn the automatic mode off again")
    parser.add_argument("--auto", action="store_true", help=argparse.SUPPRESS)  # called by systemd
    options = parser.parse_args()
    try:
        if options.auto:
            run_automatic()
        elif options.auto_on:
            print(enable_automatic())
        elif options.auto_off:
            print(disable_automatic())
        elif options.list:
            games, orphans = scan()
            for game in games:
                print(f"{game.name}: {status(game)}")
            for orphan in orphans:
                print(f"{orphan.name}: no longer installed")
            if not games and not orphans:
                print("No installed games found.")
        elif options.all:
            saved = load_settings()
            print("\n".join(apply(None, saved["desktop"], saved["menu"])) or "Nothing to do.")
        else:
            if automatic_enabled():
                install_copy()  # use a new program version for the automatic mode too
            run_window()
    except (AppError, OSError) as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
