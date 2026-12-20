"""Server settings from settings.toml in the project folder (or from the file in SHOTS_SETTINGS):
data_dir, films_dir, themes, films_csv, the model [model] with overrides [model.<name>] and the sections [server],
[search], [export], [order], [music], [storyboard]. The sections [archive], [ia], [nasa], [youtube], [commons],
[downloader], [updates] and [attrs] are read by their own modules through load(); at startup check() validates
every server section except [model] and [attrs]. The other sections ([detector], [recut], [repair], [dialog],
[defect] and others) are for the pipeline only.

A settings file can build on another one: the line extends = "path" (relative to the file itself)
takes that file whole, and the values of this file replace its values; sections are merged by
key. This makes it easy to run a trial server with its own data folder: its file holds only the differences.

Local settings: settings.local.toml next to settings.toml (kept out of git) is read on top of it
with the same merge rules. It holds the paths of this Mac (films_dir, data_dir), so that settings.toml
from the repository is the same for everyone. Order, from weakest to strongest: settings.toml,
settings.local.toml, a file that builds on them through extends (a trial server with its own data
folder stays on its folder). The local file is looked for only next to a file named settings.toml:
a file from SHOTS_SETTINGS with another name and without extends is read alone, so a trial run with such a
file does not see local paths."""

from __future__ import annotations

import copy
import os
import re
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def settings_path() -> Path:
    return Path(os.environ.get("SHOTS_SETTINGS", PROJECT_ROOT / "settings.toml"))


LOCAL_NAME = "settings.local.toml"
PATH_KEYS = ("data_dir", "films_dir", "themes", "films_csv")


def local_path(path: Path) -> Path | None:
    """Local file for this settings file: settings.local.toml next to it, only for settings.toml."""
    return path.parent / LOCAL_NAME if path.name == "settings.toml" else None


def merge(base: dict, raw: dict) -> dict:
    """raw on top of base: values are replaced, sections are merged by key. The [model] section is merged
    deeply: a name line in a local or trial file does not erase the model overrides from settings.toml."""
    for key, value in raw.items():
        if key == "model" and isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = deep_merge(copy.deepcopy(base[key]), value)
        elif isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **value}
        else:
            base[key] = value
    return base


def _load_toml(path: Path) -> dict:
    with open(path, "rb") as f:
        try:
            return tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            # The file name goes into the text: otherwise it is unclear which of the two files has the error.
            raise tomllib.TOMLDecodeError(f"{path.name}: {e}") from None


def deep_merge(base: dict, raw: dict) -> dict:
    """raw on top of base at any depth: tables are merged by key, everything else is replaced."""
    for key, value in raw.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def apply_model(raw: dict) -> dict:
    """Search model: [model] name (server/models.py). The table [model.<name>] with overrides of other
    sections for this model (paths of trained rules, attribute thresholds, the defect model) goes
    on top of them when this model is selected; overrides for other models have no effect."""
    from . import models

    table = raw.get("model", {})
    if not isinstance(table, dict):
        raise ValueError("[model] must be a table with name = \"...\"")
    spec = models.get(table.get("name"))
    over = table.get(spec.name)
    if over is not None and not isinstance(over, dict):
        raise ValueError(f"[model.{spec.name}] must be a table of settings")
    if over:
        deep_merge(raw, {k: v for k, v in over.items() if k != "model"})
    return raw


def read(path: Path, depth: int = 0) -> dict:
    """The settings file together with the local file (settings.local.toml) and the file it
    builds on (extends). Relative paths in the base file are relative to the base file:
    they are made absolute during the merge. Overrides of the selected model ([model.<name>])
    are applied at the very end, to the result of all files."""
    raw = _read(path, depth)
    return apply_model(raw) if depth == 0 else raw


def _read(path: Path, depth: int = 0) -> dict:
    raw = _load_toml(path)
    local = local_path(path)
    if local is not None and local.is_file():
        own = _load_toml(local)
        own.pop("extends", None)   # the local file only adjusts settings.toml
        raw = merge(raw, own)
    base_name = raw.pop("extends", None)
    if not base_name:
        return raw
    if depth >= 3:
        raise ValueError(f"{path}: the extends chain is too long")
    if not isinstance(base_name, str):
        raise ValueError(f"{path}: extends needs the path of another settings file in quotes, got {base_name!r}")
    base_path = Path(base_name).expanduser()
    base_path = base_path if base_path.is_absolute() else path.parent / base_path
    if not base_path.is_file():
        # One line with both paths instead of a FileNotFoundError traceback at startup.
        # No "Fix ...": the pipeline and tools.* add "Fix it in <file> and run the command again" themselves.
        raise ValueError(f"{path}: extends = \"{base_name}\" points to {base_path}, but there is no such file; "
                         "point it to an existing file or remove the line")
    base = _read(base_path, depth + 1)
    for key in PATH_KEYS:
        # An empty path stays empty for the check of that key to refuse: joined, it would mean the base file's folder.
        if isinstance(base.get(key), str) and base[key].strip() and not Path(base[key]).expanduser().is_absolute():
            # abspath, not normpath: with a relative path to the settings file the base file's path would
            # stay relative and later be resolved a second time from the trial file's folder.
            base[key] = os.path.abspath(base_path.parent / base[key])
    return merge(base, raw)


def load() -> dict:
    return read(settings_path())


def _chain(path: Path, depth: int = 0) -> list[Path]:
    """Files that read(path) builds the result from, weakest to strongest: the extends base (with its own
    base), the file itself, its settings.local.toml. The chain stops at a file that cannot be read."""
    try:
        raw = _load_toml(path)
    except (OSError, ValueError):
        return [path]
    out: list[Path] = []
    base = raw.get("extends")
    if isinstance(base, str) and base and depth < 3:
        p = Path(base).expanduser()
        out = _chain(p if p.is_absolute() else path.parent / p, depth + 1)
    local = local_path(path)
    return out + [path] + ([local] if local is not None and local.is_file() else [])


def origin(section: str, key: str | None = None) -> Path:
    """File the value [section] key came from (without key: the section itself): the strongest file that
    has it. If none has it (the default applies): the main settings file. The path has no "..", so the user
    can find the extends base by it."""
    for f in reversed(_chain(settings_path())):
        try:
            t = _load_toml(f).get(section)
        except (OSError, ValueError):
            continue
        if t is not None and (key is None or not isinstance(t, dict) or key in t):
            return Path(os.path.normpath(f))
    return Path(os.path.normpath(settings_path()))


# Start of a section error text: "[export] max_seconds: ..." or "[archive]: ...".
SECTION_KEY = re.compile(r"\[([A-Za-z0-9_-]+)\](?: ([A-Za-z0-9_]+))?")
# Unknown key: "[archive]: unknown keys foo, bar..." - the file is found by the first of them.
UNKNOWN_KEY = re.compile(r"unknown keys ([A-Za-z0-9_-]+)")


def check() -> None:
    """Every section the server parses at startup, all at once and before the index loads. A wrong value
    gives a one-line ValueError: section, key, what is wrong and the file where it is set. Otherwise an error
    in [archive], [downloader], [youtube], [ia], [commons] or [updates] would give a traceback while the app is built,
    and a wrong type in [export] would pass startup and break every cut. A missing extends file is reported by _read."""
    from .archive import Settings as ArchiveSettings
    from .commons import Settings as CommonsSettings
    from .downloader import Settings as DownloaderSettings
    from .export import Settings as ExportSettings
    from .music import Settings as MusicSettings
    from .nasa import Settings as NasaSettings
    from .news import Settings as UpdatesSettings
    from .openarchives import Settings as IASettings
    from .search import OrderSettings, SearchSettings
    from .storyboard import Brand
    from .youtube import Settings as YouTubeSettings

    raw = load()
    parsers = {"server": ServerSettings.from_toml, "search": SearchSettings.from_toml,
               "export": ExportSettings.from_toml, "order": OrderSettings.from_toml, "music": MusicSettings.from_toml,
               "archive": ArchiveSettings.from_toml, "downloader": DownloaderSettings.from_toml,
               "youtube": YouTubeSettings.from_toml, "ia": IASettings.from_toml, "commons": CommonsSettings.from_toml,
               "nasa": NasaSettings.from_toml, "updates": UpdatesSettings.from_toml,
               "storyboard": Brand.from_toml}
    for section, parse in parsers.items():
        t = raw.get(section, {})
        try:
            if not isinstance(t, dict):
                raise ValueError(f"[{section}] needs to be a section: a line [{section}] with key = value lines under it")
            parse(t)
        except (ValueError, TypeError) as e:
            text = str(e).rstrip(".")
            m = SECTION_KEY.match(text)
            key = m.group(2) if m and m.group(1) == section else None
            extra = UNKNOWN_KEY.search(text)
            where = origin(section, key or (extra.group(1) if extra else None))
            raise ValueError(f"{text}. Fix it in {where}") from None


def _resolve(raw: dict, key: str) -> Path:
    value = raw.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{key} needs the path of a folder in quotes, got {value!r}. Fix it in {origin(key, None)}")
    if not (value or "").strip():
        raise ValueError(f"{settings_path()} has no {key}. Set the folder, for example {key} = \"{'data' if key == 'data_dir' else 'films'}\"")
    p = Path(raw[key]).expanduser()
    return p if p.is_absolute() else settings_path().parent / p


def data_dir() -> Path:
    return _resolve(load(), "data_dir")


def model_spec():
    """Search model from [model] name (server/models.py); settings.toml sets So400m. Without the line (a file
    from SHOTS_SETTINGS without extends): SigLIP 2 Base."""
    from . import models

    return models.get(load().get("model", {}).get("name"))


def films_dir() -> Path:
    return _resolve(load(), "films_dir")


def films_folder_problem(path: Path) -> tuple[str, str] | None:
    """Why the films folder is missing: (what happened, what to do), or None if the folder is in place.

    Tells a disconnected drive from a wrong path: the path is on /Volumes/NAME and the drive NAME
    is not connected: "connect the drive"; in all other cases: "check films_dir"."""
    try:
        if path.is_dir():
            return None
        is_file = path.exists()
    except OSError:
        is_file = False
    check = f"Check films_dir in {settings_file()}"
    if is_file:
        return f"{path} is a file, not a folder", check
    drive = drive_offline(path)
    if drive:
        return f"the films drive \"{drive}\" isn't connected: {path} not found", "Connect the drive"
    return f"the films folder {path} doesn't exist", check


def drive_offline(path: Path) -> str | None:
    """Name of the external drive that should hold the path when that drive isn't connected, otherwise None.

    The path is on /Volumes/NAME (a link to such a folder counts as that drive) and NAME isn't mounted. A missing
    folder on a connected drive or on the Mac itself is a wrong path: connecting a drive won't bring it back."""
    parts = Path(os.path.realpath(path)).parts
    if len(parts) >= 3 and parts[1] == "Volumes" and not os.path.ismount(Path("/", "Volumes", parts[2])):
        return parts[2]
    return None


def settings_file(settings: Path | None = None) -> str:
    """The settings file to fix a path in, for a message: settings.local.toml for settings.toml, otherwise the file
    given with --settings or SHOTS_SETTINGS (a settings.local.toml next to a file of another name isn't read)."""
    path = Path(settings) if settings else settings_path()
    return LOCAL_NAME if path.name == "settings.toml" else str(path)


def data_folder_problem(path: Path, command: str = "", settings: Path | None = None) -> str | None:
    """Why the data folder can't be used: what happened and what to do in one line, or None if it is a folder.
    command names what runs in a terminal and needs the folder ("the pipeline", say); empty means the service.
    settings: the file the command was given with --settings, if any (settings_file).

    The server and the launcher never create it: a typo in data_dir would otherwise give an empty library in a new
    place, with collections and history seemingly gone. A new library gets the folder from setup, from
    tools.models or from the person."""
    again = "run the command again" if command else "start again"
    try:
        st = os.stat(path)
    except PermissionError:
        # macOS privacy settings hide the folder (an external drive after the launcher app was rebuilt, for one):
        # it is in place, so "create it" would be wrong advice.
        if command:
            return (f"macOS doesn't let {command} open the data folder {path}. In System Settings → Privacy & "
                    "Security → Files & Folders, find the app you run the command in (Terminal, or Claude if Claude "
                    f"runs it) and allow access to that drive or folder. Then {again}.")
        return (f"macOS doesn't let the service open the data folder {path}. In System Settings → Privacy & "
                "Security → Files & Folders, find the app you start the service from (Shot Library or Terminal) and "
                f"allow access to that drive or folder. Then {again}.")
    except OSError:
        st = None
    if st is not None:
        if stat.S_ISDIR(st.st_mode):
            return None
        return f"{path} is a file, not a folder. Check data_dir in {settings_file(settings)}."
    drive = drive_offline(path)
    if drive:
        return f"the data folder {path} is on the drive \"{drive}\", which isn't connected. Connect the drive."
    return (f"the data folder {path} doesn't exist. If data_dir in {settings_file(settings)} has a typo, fix it. "
            f"For a new library, create that folder and {again}.")


def films_csv() -> Path | None:
    """Film catalog (films.csv): the server reads burned-in marks, the shooting country and mixed footage from it
    (library.read_catalog). Without the key: None."""
    raw = load()
    return _resolve(raw, "films_csv") if raw.get("films_csv") else None


# The server listens on this computer only: it has no sign-in, so it must not be visible from the network.
# The Host header is accepted only with these names (protection against DNS rebinding).
LOCAL_HOSTS = ("127.0.0.1", "localhost")


@dataclass(frozen=True)
class ServerSettings:
    """The [server] section: only the port. The address is always 127.0.0.1."""
    port: int = 8700
    host = "127.0.0.1"    # not a field: no other address can be set

    @classmethod
    def from_toml(cls, t: dict) -> "ServerSettings":
        host = str(t.get("host", "127.0.0.1")).strip().lower()
        if host not in LOCAL_HOSTS:
            raise ValueError(f"[server] host = \"{t.get('host')}\": the service only runs on this computer "
                             "and has no sign-in. Remove the host line or set it to 127.0.0.1")
        if t.get("site"):
            raise ValueError(f"[server] site = \"{t.get('site')}\": site names aren't supported, the service only runs "
                             "on this computer. Remove the site line")
        port = t.get("port", 8700)
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
            raise ValueError(f"[server] port: {port!r} won't work, use a number from 1 to 65535")
        return cls(port=port)


def server_settings() -> ServerSettings:
    return ServerSettings.from_toml(load().get("server", {}))


def search_settings():
    """The [search] section: the glossary for Russian queries (ru_glossary) and the "more like this, less like
    this" weights (more_weight, less_weight); server/search.py, SearchSettings."""
    from .search import SearchSettings

    return SearchSettings.from_toml(load().get("search", {}))


def export_settings():
    from .export import Settings

    return Settings.from_toml(load().get("export", {}))


def music_settings():
    """The [music] section: track tempo measuring for the Claude bridge, the on/off switch and allowed folders
    (server/music.py)."""
    from .music import Settings

    return Settings.from_toml(load().get("music", {}))


def brand_settings():
    """The [storyboard] section: the studio name, logo and heading font of the board (server/storyboard.py, Brand)."""
    from .storyboard import Brand

    return Brand.from_toml(load().get("storyboard", {}))


def order_settings():
    """The [order] section: film shuffling and adjustments to the result order (server/search.py)."""
    from .search import OrderSettings

    return OrderSettings.from_toml(load().get("order", {}))


def themes_path() -> Path:
    """Themes file for the "Themes" buttons (GET /api/themes), rules/themes.md by default."""
    raw = load()
    if "themes" not in raw:
        return PROJECT_ROOT / "rules" / "themes.md"
    value = raw["themes"]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"themes needs the path of a file in quotes, got {value!r}. Fix it in {origin('themes')}")
    p = Path(value).expanduser()
    return p if p.is_absolute() else settings_path().parent / p
