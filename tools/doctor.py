"""Check that Shot Library is ready to work: one line per check, the details in a log file.

  uv run python -m tools.doctor                  run every check

It checks the macOS version, ffmpeg and ffprobe, yt-dlp, Node, uv, the project's Python environment, the
settings and the data folder, the model files and the search index, the films folder as this app sees it and
as the service sees it, the service on its port, free space, whether the optional Vimeo cookie is set (by the
file's date; the file isn't read), whether the After Effects and Premiere Pro panels of the AE and PR buttons
connect to the service's port, the Claude bridge with its skill, and whether the claude command of Claude
Code is on the PATH (it isn't run; with the Claude app's folder in place, its absence is no warning).

The check only reads. It doesn't load a model, doesn't start or stop the service and goes online
nowhere: it asks only the service on 127.0.0.1, GET /api/health?films=1 (and GET /api/health when that
one doesn't answer, to tell a stuck films drive from a service that is starting). An answer counts only
if it carries the service's signature, as the Claude bridge checks it (the key in data/service.key is
read for that and never printed). It doesn't read the bridge settings or Claude's settings files. It
prints the warnings and problems and one summary line; every line goes to data/logs/doctor-<time>.log.
Exit code 0 when nothing failed, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import hosts as host_ext
from . import launcher
from .common import (KEEP_LOGS, PROJECT, free_bytes, gb, hash_file, is_server, listener, new_nonce, port_open,
                     program_name, service_answer, signed, volume_root)

OK, WARN, FAIL, SKIP = "OK", "WARN", "FAIL", "SKIP"
FREE_FLOOR = 30 * 10**9          # less free space than this on the data disk is a warning
MIN_NODE = 22                    # the Claude bridge (mcp/setup.sh)
MIN_UV = (0, 14, 0)              # required-version in pyproject.toml: an older uv refuses uv sync --locked
MIN_MACOS = 15                   # uv.lock has packages (opencv-python) with macOS builds only for 15 and newer
HEALTH_SECONDS = 20              # service answer with the drive check: a sleeping hard drive takes seconds to spin up
SKILL = "shot-library-picker"
LOCAL = launcher.LOCAL_SETTINGS
NO_SETTINGS = "not checked: fix the settings first"
NO_PACKAGES = "not checked: install the Python packages first"
# The checks import the service's modules: after a uv sync that was cut short .venv is there without its packages.
PACKAGE_MISSING = "A Python package is missing or out of date"


@dataclass
class Result:
    level: str
    name: str
    text: str
    detail: list[str] = field(default_factory=list)   # log file only


@dataclass
class Config:
    films: Path
    data: Path
    port: int
    spec: object                 # server.models.ModelSpec


def load_config() -> Config:
    from server.config import data_dir, films_dir, model_spec, server_settings

    return Config(films_dir(), data_dir(), server_settings().port, model_spec())


def server_check() -> None:
    """The check of all settings tables that the server runs at startup (server/config.py, check): an error in
    [export] or [archive] keeps it from starting, and without this the check here would say all is well."""
    from server.config import check

    check()


def service_health(port: int, data: Path, films: bool = True) -> dict | None:
    """GET /api/health?films=1 (or without films=1) from the service on this Mac (127.0.0.1), or None. The check
    makes no other requests. An answer counts only if it is signed with the key of its own data folder, as the
    bridge requires: otherwise another program is on the port, and "Service: running" can't be said of it."""
    nonce = new_nonce()
    d = service_answer(port, nonce, films=films, timeout=HEALTH_SECONDS)
    return d if d is not None and signed(d, data, port, nonce) else None


def default_access(path: Path) -> str:
    from server.sources import folder_access

    return folder_access(path)


def claude_dir() -> Path | None:
    v = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(v) if v else None


@dataclass
class Probe:
    """Everything the check learns about the Mac; a caller can replace any field."""
    project: Path = PROJECT
    home: Path = field(default_factory=Path.home)
    claude_dir: Path | None = field(default_factory=claude_dir)
    # The PATH the service and the bridge installer get when run from the launchers: Homebrew first.
    path: str = field(default_factory=lambda: launcher.homebrew_first(launcher.server_env()["PATH"]))
    run: Callable = subprocess.run
    settings: Callable[[], Config] = load_config
    server_check: Callable[[], None] = server_check
    health: Callable[..., dict | None] = service_health        # (port, data, films=True)
    # (port, data): a message if Shot Library answers on the port without its own key's signature, else None
    not_ours: Callable[[int, Path], str | None] = launcher.not_ours
    port_open: Callable[[int], bool] = port_open
    listener: Callable = listener
    is_server: Callable[[int], bool] = is_server
    free: Callable[[Path], int] = free_bytes
    mounted: Callable[[str], bool] = os.path.ismount
    access: Callable[[Path], str] = default_access
    macos: Callable[[], str] = lambda: platform.mac_ver()[0]
    shell_films: bool = True     # read the films folder from here (not from an update: macOS would ask again)

    def which(self, name: str) -> str | None:
        return shutil.which(name, path=self.path)

    def output(self, args: list[str], cwd: Path | None = None) -> str | None:
        try:
            r = self.run(args, capture_output=True, text=True, timeout=15, cwd=cwd, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout.strip() if r.returncode == 0 else None


def sha256(path: Path) -> str | None:
    """The file's checksum, or None if the file is missing or unreadable."""
    try:
        return hash_file(path)
    except OSError:
        return None


def volume(path: Path) -> str | None:
    """Name of the external drive that holds the path (/Volumes/NAME/...), or None."""
    root = volume_root(path)
    return root.name if root else None


def plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


# --- programs ----------------------------------------------------------------------------

def check_macos(p: Probe) -> Result:
    name = "macOS"
    v = p.macos()
    m = re.match(r"(\d+)\.", f"{v}.")
    if not v or not m:
        return Result(WARN, name, f"Can't tell the macOS version. Shot Library needs macOS {MIN_MACOS} or newer: "
                                  "check it in Apple menu → About This Mac.")
    if int(m.group(1)) < MIN_MACOS:
        return Result(FAIL, name, f"macOS {v} is too old: Shot Library needs macOS {MIN_MACOS} or newer, because some "
                                  "of its Python packages have no build for older versions. Update macOS in System "
                                  "Settings → General → Software Update.")
    return Result(OK, name, f"macOS {v}")


def check_ffmpeg(p: Probe) -> Result:
    name = "ffmpeg"
    ff, fp = p.which("ffmpeg"), p.which("ffprobe")
    missing = [n for n, x in (("ffmpeg", ff), ("ffprobe", fp)) if not x]
    if missing:
        return Result(FAIL, name, f"{' and '.join(missing)} not found, so shots can't be cut or downloaded and "
                                  "films can't be processed. Install: brew install ffmpeg")
    out = p.output([ff, "-version"])
    if out is None:
        return Result(FAIL, name, f"ffmpeg at {ff} doesn't run. Reinstall it: brew reinstall ffmpeg")
    m = re.match(r"ffmpeg version (\S+)", out)
    return Result(OK, name, f"ffmpeg {m.group(1) if m else '?'} and ffprobe: {Path(ff).parent}")


def check_ytdlp(p: Probe) -> Result:
    name = "yt-dlp"
    exe = p.which("yt-dlp")
    if not exe:
        return Result(WARN, name, "yt-dlp not found: YouTube search, the Download tab and stills of videos in "
                                  "collections don't work. Install: brew install yt-dlp")
    v = p.output([exe, "--version"])
    if v is None:
        return Result(WARN, name, f"yt-dlp at {exe} doesn't run. Reinstall it: brew reinstall yt-dlp")
    if not exe.startswith(("/opt/homebrew/", "/usr/local/")):
        return Result(WARN, name, f"yt-dlp {v} at {exe} isn't from Homebrew, so the Settings tab can't update it. "
                                  "Install it with Homebrew instead: brew install yt-dlp")
    return Result(OK, name, f"yt-dlp {v}: {exe}")


def check_node(p: Probe, bridge_installed: bool) -> Result:
    name = "Node"
    level = FAIL if bridge_installed else WARN
    why = "the installed Claude bridge can't start" if bridge_installed else "the Claude bridge needs it"
    exe = p.which("node")
    if not exe and not bridge_installed:
        return Result(OK, name, "Node: not installed (only the Claude bridge needs it: brew install node)")
    if not exe:
        return Result(level, name, f"Node not found, and {why}. Install Node 22 or newer: brew install node")
    v = p.output([exe, "-v"])
    m = re.match(r"v(\d+)\.", v or "")
    if not m:
        return Result(level, name, f"Node at {exe} doesn't run, and {why}. Reinstall it: brew reinstall node")
    if int(m.group(1)) < MIN_NODE:
        return Result(level, name, f"Node {v} at {exe} is too old: the Claude bridge needs {MIN_NODE} or newer. "
                                   "Update it: brew upgrade node")
    return Result(OK, name, f"Node {v}: {exe}")


def check_uv(p: Probe) -> Result:
    exe = p.which("uv")
    if not exe:
        return Result(WARN, "uv", "uv not found: it installs and updates the project's Python packages "
                                  "(uv sync --locked). Install: brew install uv")
    v = p.output([exe, "--version"])
    m = re.match(r"uv (\d+)\.(\d+)\.(\d+)", v or "")
    if m and tuple(int(x) for x in m.groups()) < MIN_UV:
        need = ".".join(str(x) for x in MIN_UV)
        return Result(WARN, "uv", f"uv {'.'.join(m.groups())} at {exe} is too old: this project needs uv {need} or "
                                  "newer, and an older uv refuses uv sync --locked. Update it: brew upgrade uv")
    return Result(OK, "uv", f"uv {v.split()[1] if v and len(v.split()) > 1 else '?'}: {exe}")


def check_venv(p: Probe) -> Result:
    name = "Python environment"
    py = p.project / ".venv" / "bin" / "python"
    if not py.exists():
        return Result(FAIL, name, f"The project's Python environment is missing ({p.project / '.venv'}). In the "
                                  "project folder run: uv sync --locked")
    version = "?"
    try:
        cfg = (p.project / ".venv" / "pyvenv.cfg").read_text(encoding="utf-8")
        m = re.search(r"^version(?:_info)?\s*=\s*(\S+)", cfg, re.M)
        version = m.group(1) if m else "?"
    except OSError:
        pass
    return Result(OK, name, f"Python environment: .venv with Python {version}")


# --- settings, data, models ------------------------------------------------------------------

def many(n: int, word: str) -> str:
    """"1 film", "1,200 shots"."""
    return f"{n:,} {word}" + ("" if n == 1 else "s")


def missing_package(e: ImportError) -> str:
    return f"{PACKAGE_MISSING} ({e}). In the project folder run: uv sync --locked. Then run the check again."


def check_settings(p: Probe) -> tuple[Result, Config | None]:
    """The settings as the service reads them. A package that doesn't import is a problem of its own, and the checks
    that need the service's modules are left out."""
    name = "Settings"
    try:
        cfg = p.settings()
    except ImportError as e:
        return Result(FAIL, name, missing_package(e)), None
    except (ValueError, TypeError, OSError, KeyError, tomllib.TOMLDecodeError) as e:
        return Result(FAIL, name, f"There's an error in the settings: {str(e).rstrip('.')}. Fix it in {LOCAL} "
                                  "and run the check again."), None
    try:
        p.server_check()
    except ImportError as e:
        return Result(FAIL, name, missing_package(e)), None
    except (ValueError, TypeError, OSError, tomllib.TOMLDecodeError) as e:
        # The same line the server refuses to start with: it already names the table, the key and the file.
        return Result(FAIL, name, f"There's an error in the settings: {str(e).rstrip('.')}, then run the check "
                                  "again. Until then the service doesn't start."), cfg
    return Result(OK, name, f"Settings: films in {cfg.films}, data in {cfg.data}, port {cfg.port}, "
                            f"search model {cfg.spec.name}"), cfg


def check_data(p: Probe, cfg: Config) -> Result:
    name = "Data folder"
    d = cfg.data
    if not d.is_dir():
        vol = volume(d)
        if vol and not p.mounted(f"/Volumes/{vol}"):
            return Result(FAIL, name, f"The data folder {d} is on the drive \"{vol}\", which isn't connected. "
                                      "Connect the drive.")
        if d.exists():
            return Result(FAIL, name, f"{d} is a file, not a folder. Check data_dir in {LOCAL}.")
        return Result(FAIL, name, f"Data folder {d} not found. If data_dir in {LOCAL} has a typo, fix it. The service "
                                  "doesn't make the folder itself: for a new library, create it or run "
                                  "uv run python -m tools.models, which makes it.")
    if not os.access(d, os.W_OK):
        return Result(FAIL, name, f"Can't write to the data folder {d}. Check its permissions in Finder "
                                  "(File > Get Info).")
    return Result(OK, name, f"Data folder: {d}, writable")


def _size_ok(f) -> bool:
    from .models import SIZES

    try:
        return f.path.is_file() and f.path.stat().st_size == SIZES[f.sha]
    except OSError:
        return False


def check_models(p: Probe, cfg: Config) -> Result:
    """The model files are in place (tools.models) and of the right size. stat only: no model is loaded and no
    checksum computed (tools.models check does that)."""
    from server import models

    from .models import LABEL, onnx_files, weight_files

    name = "Model files"
    spec, data = cfg.spec, cfg.data
    label = LABEL.get(spec.name, spec.name)
    service = [f for f in onnx_files(data, spec) if not _size_ok(f)]
    specs = [models.BASE] + ([spec] if spec != models.BASE else [])
    weights = [f for s in specs for f in weight_files(data, s) if not _size_ok(f)]
    cut = p.project / "pipeline" / "weights" / "transnetv2.onnx"
    names = lambda fs: ", ".join(f.name for f in fs[:3]) + (", …" if len(fs) > 3 else "")   # noqa: E731
    if service and not (data / spec.index_dir / "index.db").is_file():
        # No index yet: the service starts without these files and needs them once films are processed.
        return Result(WARN, name, f"The {label} files the service searches with are missing or incomplete in "
                                  f"{data / spec.onnx_dir} ({names(service)}). Install them before you process "
                                  f"films: Download in Settings, or {models.install_command(spec)}")
    if service:
        return Result(FAIL, name, f"The {label} files the service searches with are missing or incomplete in "
                                  f"{data / spec.onnx_dir} ({names(service)}), so the service won't start. "
                                  f"Install them: {models.install_command(spec)}")
    if weights:
        return Result(WARN, name, f"Model weights are missing or incomplete ({names(weights)}): search works, but "
                                  f"new films can't be processed. Install them: {models.install_command(spec)}")
    if not cut.is_file():
        return Result(WARN, name, f"The cutting model {cut} is missing: search works, but new films can't be "
                                  "cut into shots. Restore it with git checkout -- pipeline/weights in the project "
                                  "folder; if the project came as a ZIP, download the ZIP again and copy "
                                  f"pipeline/weights/{cut.name} from it.")
    which = " and ".join(LABEL.get(s.name, s.name) for s in specs)
    return Result(OK, name, f"Model files: {which} and the cutting model in place, sizes match (full checksums: "
                            "uv run python -m tools.models check)")


def index_arrays(path: Path, meta: dict, shots: int, frame_hi) -> str | None:
    """vectors.npy and frames.npy, which the server loads at startup (server/search.py, Index): present, readable
    and consistent with index.db. Only the headers are read (mmap), not the vectors themselves."""
    import numpy as np

    try:
        dim = int(meta.get("dim"))
    except (TypeError, ValueError):
        return "index.db has no vector size (dim)"
    arrays = {}
    for name in ("vectors.npy", "frames.npy"):
        f = path / name
        if not f.is_file():
            return f"{name} is missing"
        try:
            arrays[name] = np.load(f, mmap_mode="r", allow_pickle=False)
        except (OSError, ValueError, EOFError):
            return f"{name} can't be read"
    if arrays["vectors.npy"].shape != (shots, dim):
        return "the number of vectors doesn't match the number of shots"
    fr = arrays["frames.npy"]
    if fr.ndim != 2 or fr.shape[1] != dim or (shots and int(frame_hi or 0) > len(fr)):
        return "frames.npy doesn't match the index"
    return None


def check_index(p: Probe, cfg: Config) -> Result:
    """The index of the chosen model: present, with the version and model the server expects (the server refuses
    to start on a mismatch). Only the meta rows, the shot count and the headers of vectors.npy and frames.npy
    are read; the database is opened read-only. No index of any model is a warning, not a problem: the service
    runs without the user's films, and the line says what to do next."""
    from server.search import INDEX_VERSION, model_mismatch, no_index, not_built, other_indexes

    name = "Search index"
    spec = cfg.spec
    path = cfg.data / spec.index_dir
    db = path / "index.db"
    if not db.is_file():
        if not other_indexes(path, spec.model_id):
            return Result(WARN, name, not_built(path))
        return Result(FAIL, name, no_index(path, spec.model_id))
    try:
        conn = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)
        try:
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            shots, frame_hi = conn.execute("SELECT count(*), max(frame_hi) FROM shots").fetchone()
            films = conn.execute("SELECT count(*) FROM films").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as e:
        return Result(FAIL, name, f"The index in {path} can't be read ({e}). Rebuild it: "
                                  "uv run python -m pipeline index")
    if meta.get("index_version") != str(INDEX_VERSION):
        return Result(FAIL, name, f"The index in {path} is version {meta.get('index_version')}, version "
                                  f"{INDEX_VERSION} is needed, so the service won't start. Rebuild it: "
                                  "uv run python -m pipeline index")
    if meta.get("model_id") != spec.model_id:
        return Result(FAIL, name, "The service won't start. " + model_mismatch(path, meta.get("model_id"), spec.model_id))
    broken = index_arrays(path, meta, shots, frame_hi)
    if broken:
        return Result(FAIL, name, f"The index in {path} is incomplete or damaged: {broken}, so the service won't "
                                  "start. Copy the whole index folder again or rebuild it: uv run python -m pipeline "
                                  "index")
    built = str(meta.get("built_at") or "?")[:10]
    return Result(OK, name, f"Search index: {spec.name}, {many(shots, 'shot')} from {many(films, 'film')}, built {built}")


# --- films folder and service --------------------------------------------------------------

def drive_missing(p: Probe, films: Path) -> str | None:
    """Name of the films drive if it is not connected."""
    vol = volume(films)
    return vol if vol and not p.mounted(f"/Volumes/{vol}") else None


def offline_text(vol: str, films: Path) -> str:
    return (f"The films drive \"{vol}\" isn't connected ({films} not found). Search works; downloading shots and "
            "processing new films need the drive. Connect it.")


def library_empty(cfg: Config) -> bool:
    """No index of any model yet: the service runs without the user's films (server/search.py, not_built). Then a
    films folder that isn't there is a warning: nothing needs it until the first film is processed."""
    from server.search import other_indexes

    path = cfg.data / cfg.spec.index_dir
    return not (path / "index.db").is_file() and not other_indexes(path, cfg.spec.model_id)


def films_switch(films: Path, home: Path) -> str | None:
    """The switch in Files & Folders that lets an app read the films folder. macOS guards external and network
    drives and the Desktop, Documents and Downloads folders for each app separately; elsewhere only the folder's
    own permissions count, and then there is no switch (None)."""
    where = Path(os.path.abspath(films))
    if where.parts[1:2] == ("Volumes",):
        return "Removable Volumes (Network Volumes for a network share)"
    for folder in ("Desktop", "Documents", "Downloads"):
        if where.is_relative_to(home / folder):
            return f"{folder} Folder"
    return None


def check_films_here(p: Probe, cfg: Config) -> Result:
    name = "Films folder"
    films = cfg.films
    vol = drive_missing(p, films)
    if vol:
        return Result(WARN, name, offline_text(vol, films))
    if not p.shell_films:
        return Result(SKIP, name, "Films folder from this app: not read here (the service's access is checked "
                                  "below)")
    on = f" on the drive \"{volume(films)}\"" if volume(films) else ""
    state = p.access(films)
    if state == "ok":
        return Result(OK, name, f"Films folder: {films}{on}, readable from this app")
    if state == "offline":
        if films.exists():
            return Result(FAIL, name, f"{films} is a file, not a folder. Check films_dir in {LOCAL}.")
        return Result(WARN if library_empty(cfg) else FAIL, name,
                      f"The films folder {films} doesn't exist. Check films_dir in {LOCAL}.")
    if state == "no_access":
        switch = films_switch(films, p.home)
        if switch is None:
            return Result(WARN, name, f"No permission to read {films} from the app you ran this from. The service's "
                                      "access is checked below. Check the folder's permissions in Finder (File > "
                                      "Get Info).")
        return Result(WARN, name, f"macOS doesn't let the app you ran this from read {films}. The service has "
                                  "its own access (checked below), but processing films from this app won't "
                                  "work. To allow it: System Settings → Privacy & Security → Files & Folders, "
                                  f"find this app and turn on {switch}.")
    return Result(FAIL, name, f"The films drive doesn't respond when reading {films}. Check the cable, or eject "
                              "the drive and connect it again.")


def check_service(p: Probe, cfg: Config) -> tuple[Result, dict | None]:
    name = "Service"
    port = cfg.port
    address = launcher.url(port)
    h = p.health(port, cfg.data)
    if h is None and p.port_open(port):
        # No answer with the drive check, but the port is taken: if the service answers without it, the films
        # drive is stuck (reading took longer than HEALTH_SECONDS), and the service is not just starting.
        plain = p.health(port, cfg.data, films=False)
        if plain is not None:
            h = {**plain, "films_access": "stuck"}
    if h is not None:
        shots, films = h.get("shots"), h.get("films")
        text = f"Service: running at {address}" + (f", {many(shots, 'shot')} from {many(films, 'film')}"
                                                   if isinstance(shots, int) and isinstance(films, int) else "")
        if h.get("restart_needed"):
            return Result(WARN, name, f"The service runs at {address}, but the index was rebuilt and it still uses "
                                      "the old one. Quit Shot Library and open it again."), h
        # The index is behind the library: the service sees this at startup and reports it in /api/health.
        if isinstance(h.get("index_behind"), str) and h["index_behind"]:
            return Result(WARN, name, f"The service runs at {address}, but {h['index_behind']}"), h
        return Result(OK, name, text), h
    if p.port_open(port):
        found = p.listener(port)
        if found and p.is_server(found[0]):
            why = p.not_ours(port, cfg.data)          # answers, but not with its own signature: not a startup
            if why:
                return Result(FAIL, name, why), None
            return Result(WARN, name, f"The service is starting on port {port} (it reads the index first). Run the "
                                      "check again in a minute."), None
        return Result(FAIL, name, f"Port {port} is in use by another program{program_name(found)}, so the service "
                                  f"can't start on it. Close that program or change [server] port in {LOCAL}."), None
    return Result(WARN, name, f"The service isn't running on port {port}. Start it with Shot Library (or: uv run "
                              "python -m tools.launcher start)."), None


def check_films_service(p: Probe, cfg: Config, h: dict | None) -> Result:
    """Whether the service itself sees the films folder: macOS grants access to an external drive to the app that
    started the server (Shot Library), not to Terminal. The service is asked: GET /api/health?films=1."""
    name = "Films folder (service)"
    if h is None:
        return Result(SKIP, name, "Films folder from the service: not checked, the service isn't answering")
    films = cfg.films
    state = h.get("films_access")
    if state == "ok":
        return Result(OK, name, "Films folder from the service: readable, shots can be downloaded")
    if state == "offline":
        vol = drive_missing(p, films)
        if vol:
            return Result(WARN, name, f"The service doesn't see the films drive \"{vol}\": it isn't connected. "
                                      "Connect it; no restart needed.")
        if films.is_dir():
            return Result(FAIL, name, f"The service doesn't see the films folder {films}, though it's in place. "
                                      "It may have started with other settings. Quit Shot Library and open it "
                                      "again.")
        return Result(WARN if library_empty(cfg) else FAIL, name,
                      f"The service doesn't see the films folder {films}: it doesn't exist. Check films_dir in {LOCAL}.")
    if state == "stuck":
        return Result(FAIL, name, f"The service answers, but reading the films drive took over {HEALTH_SECONDS} s: "
                                  "the drive seems stuck. Search works; downloading shots may hang. Check the cable, "
                                  "or eject the drive and connect it again, then run the check again.")
    if state == "no_access":
        switch = films_switch(films, p.home)
        if switch is None:
            return Result(FAIL, name, f"The service has no permission to read the films folder {films}, so shots "
                                      "can't be downloaded. Check the folder's permissions in Finder (File > Get "
                                      "Info), then quit Shot Library and open it again.")
        return Result(FAIL, name, "macOS doesn't let Shot Library read the films folder, so shots can't be "
                                  "downloaded. Open System Settings → Privacy & Security → Files & Folders, find "
                                  f"Shot Library and turn on {switch}. Then quit Shot Library and open it again.")
    return Result(FAIL, name, "The films drive doesn't respond when the service reads it. Check the cable, or "
                              "eject the drive and connect it again.")


def check_space(p: Probe, cfg: Config) -> Result:
    name = "Free space"
    where = f"the drive \"{volume(cfg.data)}\" with the data folder" if volume(cfg.data) else "the Mac"
    try:
        mac = p.free(cfg.data)
    except OSError as e:
        return Result(FAIL, name, f"Can't tell the free space for {cfg.data}: {e.strerror or e}. Check the drive.")
    text = f"{gb(mac)} free on {where}"
    vol = volume(cfg.films)
    if vol and vol != volume(cfg.data) and p.mounted(f"/Volumes/{vol}"):
        try:
            text += f", {gb(p.free(Path('/Volumes') / vol))} on the films drive \"{vol}\""
        except OSError:
            pass
    if mac < FREE_FLOOR:
        return Result(WARN, name, f"Only {text}: below {gb(FREE_FLOOR)}, processing films and downloading shots "
                                  "may stop halfway. Free up space.")
    return Result(OK, name, f"Free space: {text}")


def check_vimeo_cookie(cfg: Config) -> Result:
    """Whether the user set their Vimeo cookie (tools/vimeo_cookie.py) and when, by the file's date only: the file
    is never read. Never a warning: the cookie is optional."""
    from server import vimeocookie as vc

    at = vc.set_at(cfg.data)
    if at is None:
        return Result(OK, "Vimeo cookie", "Vimeo cookie: not set (optional: uv run python -m tools.vimeo_cookie set)")
    return Result(OK, "Vimeo cookie", f"Vimeo cookie: set on {datetime.fromtimestamp(at):%Y-%m-%d}")


def check_panels(p: Probe, cfg: Config) -> Result:
    """The After Effects and Premiere Pro panels (tools/hosts.py) connect to the port in their config.js, written
    on install and on Update: after a change of the port in the settings they would look for the service on the old
    one. Never a problem: the buttons are optional."""
    name = "AE and PR buttons"
    wrong, damaged, found = [], [], []
    for key, app in host_ext.APPS.items():
        folder = host_ext.cep_dir(p.home, key)
        if not folder.is_dir():
            continue
        found.append(app)
        try:
            port = host_ext.port_of((folder / "config.js").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            port = None
        if port is None:
            damaged.append(f"the {app} panel's config.js is damaged")
        elif port != cfg.port:
            wrong.append(f"the {app} panel looks for the service on port {port}")
    if not found:
        return Result(OK, name, f"{name}: not installed (optional: uv run python -m tools.hosts install)")
    if wrong or damaged:
        tail = f", but the service runs on port {cfg.port}" if wrong else ""
        # Not Update in Settings: with the newest version already here it may leave the panels as they are. The command
        # always writes config.js with the settings' port.
        return Result(WARN, name, f"{name}: {' and '.join(wrong + damaged)}{tail}. Run uv run python -m tools.hosts "
                                  f"install, then restart {' and '.join(found)}.")
    panels = "panels connect" if len(found) > 1 else "panel connects"
    return Result(OK, name, f"{name}: the {' and '.join(found)} {panels} to port {cfg.port}")


# --- Claude bridge ------------------------------------------------------------------------------

def manifest_path(home: Path) -> Path:
    """install.json of the installed bridge copy (mcp/installer/lib.mjs, makeEnv: manifestFile). The check doesn't
    read the bridge settings (config.json one level up, which holds the key)."""
    return home / "Library" / "Application Support" / "ShotLibraryBridge" / "app" / "install.json"


def safe_rel(key) -> bool:
    """A file path from install.json stays inside its folder: relative, without "..". Otherwise a foreign or
    damaged install.json could make the check read, for example, ../config.json with the service key."""
    if not isinstance(key, str) or not key or "\x00" in key or "\\" in key:
        return False
    return not key.startswith(("/", "~")) and ".." not in key.split("/")


def read_manifest(home: Path) -> dict | None:
    """install.json of the bridge copy. Only safe paths (safe_rel) stay in files; the rest go to dropped."""
    try:
        m = json.loads(manifest_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not (isinstance(m, dict) and isinstance(m.get("files"), dict)):
        return None
    files = m["files"]
    m["files"] = {k: v for k, v in files.items() if safe_rel(k) and isinstance(v, str)}
    m["dropped"] = sorted(str(k) for k in files if k not in m["files"])
    return m


def skill_path(home: Path, claude: Path | None) -> Path:
    """The skill copy that the bridge installer puts in place (lib.mjs, makeEnv: skillDir)."""
    return (claude or home / ".claude") / "skills" / SKILL / "SKILL.md"


def bridge_snapshot(home: Path, claude: Path | None) -> tuple:
    """What is installed now: version, checksums of the copy's files, the skill's checksum. update compares these
    to tell whether anything changed."""
    m = read_manifest(home) or {}
    files = json.dumps(m.get("files"), sort_keys=True) if m else None
    return m.get("version"), files, sha256(skill_path(home, claude))


def project_bridge(project: Path) -> tuple[str | None, list[str]]:
    try:
        version = json.loads((project / "mcp" / "package.json").read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError):
        version = None
    rels = sorted(f"server/{f.name}" for f in (project / "mcp" / "server").glob("*.mjs"))
    return version, rels


def check_bridge(p: Probe, man: dict | None) -> Result:
    name = "Claude bridge"
    version, rels = project_bridge(p.project)
    git = p.which("git")
    head = p.output([git, "-C", str(p.project), "rev-parse", "--short=12", "HEAD"]) if git else None
    if man is None:
        return Result(OK, name, "Claude bridge: not installed (optional: sh mcp/setup.sh, with Node 22 or newer and after the "
                                "service has run once)")
    mcp = p.project / "mcp"
    installed = manifest_path(p.home).parent
    keys = sorted(set(man["files"]) | set(rels))
    differ = [k for k in keys if man["files"].get(k) != sha256(mcp / k)]
    edited = [k for k, h in man["files"].items() if sha256(installed / k) != h]
    was = f"{man.get('version', '?')}" + (f", commit {man['commit']}" if man.get("commit") else "")
    detail = [f"installed: {was}, {man.get('installed_at', '?')}, {installed}",
              f"project: {version}, commit {head or '?'}, {mcp}"] + [f"differs: {k}" for k in differ[:20]]
    detail += [f"not checked, unsafe path in install.json: {k!r}" for k in man.get("dropped", [])[:20]]
    if man.get("dropped"):
        return Result(WARN, name, f"The installed bridge's install.json lists {plural(len(man['dropped']), 'file')} "
                                  "outside its folder, so the check skipped them. Install the bridge again "
                                  "with Update in Settings or sh mcp/setup.sh", detail)
    if edited:
        return Result(WARN, name, f"The installed bridge copy was changed after installation ({', '.join(edited[:3])}). "
                                  "Install it again with Update in Settings or sh mcp/setup.sh", detail)
    if differ or man.get("version") != version:
        return Result(WARN, name, f"The installed Claude bridge ({was}) differs from the project's ({version}"
                                  f"{f', commit {head}' if head else ''}; {plural(len(differ), 'file')}). Update it "
                                  "with Update in Settings or sh mcp/setup.sh. Then quit Claude with Cmd+Q and "
                                  "open it again. In the Code tab you can go on in the same session. In Claude Code "
                                  "in Terminal, start a new session.", detail)
    same = "" if not head or not man.get("commit") or head.startswith(man["commit"]) or man["commit"].startswith(head) \
        else f"; the project moved on to {head} with no bridge changes"
    return Result(OK, name, f"Claude bridge {was}, installed {str(man.get('installed_at', '?'))[:10]}, matches the "
                            f"project{same}", detail)


def check_skill(p: Probe, bridge_installed: bool = True) -> Result:
    name = "Skill"
    copy = skill_path(p.home, p.claude_dir)
    src = p.project / "mcp" / "skill" / SKILL / "SKILL.md"
    have = sha256(copy)
    if have is None and not bridge_installed:
        return Result(OK, name, f"Skill {SKILL}: not installed (it comes with the Claude bridge)")
    if have is None:
        return Result(WARN, name, f"The {SKILL} skill isn't installed ({copy.parent}), so /{SKILL} isn't in "
                                  "Claude Code. Install it: sh mcp/setup.sh")
    if have != sha256(src):
        return Result(WARN, name, f"The {SKILL} skill in {copy.parent} differs from the project's. Update it "
                                  "with Update in Settings or sh mcp/setup.sh")
    return Result(OK, name, f"Skill {SKILL}: matches the project")


def claude_app_dir(home: Path) -> Path:
    """The Claude app's folder (mcp/installer/lib.mjs, makeEnv: desktopDir). The bridge setup adds the bridge to the
    app whenever this folder exists. Only whether it exists is looked at: no file in it is read."""
    return home / "Library" / "Application Support" / "Claude"


def check_claude(p: Probe, bridge_installed: bool = False) -> Result:
    """Whether the claude command of Claude Code is on the PATH, where the bridge installer looks for it to register
    the bridge in Claude Code (claude mcp add --scope user). Claude Code's own installer puts it in ~/.local/bin,
    which the installer also searches when Update runs it. The command is only looked up, never run. Without it the
    installer adds the bridge only to the Claude app's settings (claude_desktop_config.json), when the app is there:
    that is no warning, the line says what was done and what to do if Claude Code has no Shot Library tools."""
    name = "Claude Code"
    exe = p.which("claude")
    local = p.home / ".local" / "bin" / "claude"
    if not exe and local.is_file() and os.access(local, os.X_OK):
        exe = str(local)
    if exe:
        return Result(OK, name, f"Claude Code: the claude command is at {exe}")
    if not bridge_installed:
        return Result(OK, name, "Claude Code: the claude command isn't in Terminal (only the Claude bridge uses it)")
    if claude_app_dir(p.home).is_dir():
        return Result(OK, name, "Claude Code: the claude command isn't on the PATH, so the bridge setup added the "
                                "bridge only to the Claude app's settings. If Claude in the Code tab or in Terminal "
                                "has no Shot Library tools after the restart, install Claude Code "
                                "(code.claude.com/docs/en/setup), then run sh mcp/setup.sh again.")
    return Result(WARN, name, "Claude Code: the claude command isn't on the PATH and the Claude app isn't found, so "
                              "the bridge setup can't add the bridge to either. Install the Claude app or Claude Code "
                              "(code.claude.com/docs/en/setup), then run sh mcp/setup.sh again.")


# --- all together ------------------------------------------------------------------------------

def checks(p: Probe) -> list[Result]:
    man = read_manifest(p.home)
    out = [check_macos(p), check_ffmpeg(p), check_ytdlp(p), check_node(p, man is not None), check_uv(p),
           check_venv(p)]
    settings, cfg = check_settings(p)
    out.append(settings)
    if cfg is None:
        why = NO_PACKAGES if settings.text.startswith(PACKAGE_MISSING) else NO_SETTINGS
        out += [Result(SKIP, n, f"{n}: {why}") for n in
                ("Data folder", "Model files", "Search index", "Films folder", "Service", "Films folder (service)",
                 "Free space", "Vimeo cookie", "AE and PR buttons")]
    else:
        data = check_data(p, cfg)
        out.append(data)
        if data.level == OK:
            out += [check_models(p, cfg), check_index(p, cfg)]
        else:
            out += [Result(SKIP, n, f"{n}: not checked, the data folder isn't there") for n in ("Model files",
                                                                                               "Search index")]
        out.append(check_films_here(p, cfg))
        service, h = check_service(p, cfg)
        out += [service, check_films_service(p, cfg, h), check_space(p, cfg)]
        out.append(check_vimeo_cookie(cfg) if data.level == OK else
                   Result(SKIP, "Vimeo cookie", "Vimeo cookie: not checked, the data folder isn't there"))
        out.append(check_panels(p, cfg))
    out += [check_bridge(p, man), check_skill(p, man is not None), check_claude(p, man is not None)]
    return out


def summary(results: list[Result], log: Path | None) -> str:
    n = {lvl: sum(r.level == lvl for r in results) for lvl in (OK, WARN, FAIL, SKIP)}
    text = (f"Shot Library check: {n[OK]} OK, {plural(n[WARN], 'warning')}, {plural(n[FAIL], 'problem')}"
            + (f", {n[SKIP]} not checked" if n[SKIP] else "") + ".")
    return text + (f" Details: {log}" if log else " No log: the data folder isn't available, details are above.")


def project_version(project: Path) -> str:
    """The version in pyproject.toml: a bug report needs it."""
    try:
        return str(tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"])
    except (OSError, ValueError, KeyError, TypeError):
        return "of an unknown version"


def log_lines(results: list[Result], p: Probe) -> list[str]:
    lines = [f"Shot Library check, {datetime.now():%Y-%m-%d %H:%M:%S}",
             f"Project: {p.project}, Shot Library {project_version(p.project)}", ""]
    for r in results:
        lines.append(f"{r.level:<5} {r.text}")
        lines += [f"      {d}" for d in r.detail]
    return lines


def write_log(lines: list[str], folder: Path) -> Path | None:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        log = folder / f"doctor-{datetime.now():%Y-%m-%d-%H%M%S}.log"
        log.write_text("\n".join(lines) + "\n", encoding="utf-8")
        for old in sorted(folder.glob("doctor-*.log"))[:-KEEP_LOGS]:
            old.unlink(missing_ok=True)
        return log
    except OSError:
        return None


@dataclass
class Report:
    results: list[Result]
    log: Path | None
    summary: str

    @property
    def fails(self) -> list[Result]:
        return [r for r in self.results if r.level == FAIL]

    @property
    def problems(self) -> list[Result]:
        return [r for r in self.results if r.level in (WARN, FAIL)]


def run(p: Probe | None = None) -> Report:
    p = p or Probe()
    results = checks(p)
    try:
        log_dir = p.settings().data / "logs"
        if not log_dir.parent.is_dir():
            log_dir = None
    except (ValueError, TypeError, OSError, KeyError, ImportError, tomllib.TOMLDecodeError):
        log_dir = None
    lines = log_lines(results, p)
    log = write_log(lines, log_dir) if log_dir else None
    text = summary(results, log)
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(f"\n{text}\n")
    return Report(results, log, text)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m tools.doctor", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.parse_args(argv)
    report = run(Probe())
    print(f"Shot Library {project_version(PROJECT)}")
    shown = report.results if report.log is None else report.problems
    for r in shown:
        print(f"{r.level:<5} {r.text}")
    print(report.summary)
    sys.exit(1 if report.fails else 0)


if __name__ == "__main__":
    main()
