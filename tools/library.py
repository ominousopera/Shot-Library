"""Back up, restore and clear the library's working data.

  uv run python -m tools.library backup /Volumes/FILMS/library-backup   backup with a manifest and checksums
  uv run python -m tools.library backup FOLDER --exports     also the export cache and archive downloads
  uv run python -m tools.library restore /Volumes/FILMS/library-backup  restore from a backup
  uv run python -m tools.library clear --dry-run             show what clear would delete, change nothing
  uv run python -m tools.library clear                       delete generated data from the Mac
  uv run python -m tools.library clear --user-db             also delete collections and hidden shots

backup copies the index, thumbnails, proxies, recognized text, frame vectors, cutting stats, the
pipeline database, collections and hidden shots (user.db), and the film catalog (films.csv, which
lies in the project folder, not in data/). Each copy is read back from the drive,
bypassing the cache, and checked by sha256. The manifest with checksums is kept in the backup
(library-manifest.json). Running it again copies and checks only what changed and reports only that.
Files gone from the Mac are removed from the backup too. If a whole part of the library or more than
100 files would go, or the backup's collections and hidden shots would be replaced by an empty
user.db, backup shows what goes and waits for "yes" (--yes confirms without the question). When the
catalog changed, the backup's previous films.csv stays next to the new one as
films.before-backup-<date>.csv, and a catalog with fewer films than the backup's gets a warning. A backup
of another data folder is never changed.

restore brings the data back from a backup and checks each file against the manifest. Files that
exist on the Mac and differ from the backup are replaced only with --overwrite. films.csv goes back
to its path from the settings.

clear deletes from the Mac what can be built again from the films or restored from a backup: the
index, thumbnails, proxies, text, vectors, stats, recognized speech, shot descriptions, the pipeline
database, the export cache and temporary files. It runs only with an up-to-date checked backup:
everything it deletes, except the export cache and temporary files, is in the backup and hasn't changed
since. Collections and hidden shots (user.db) go only with --user-db. Models, reports, logs, database
backups, archive downloads, the downloader, the Vimeo cookie and the watched videos stay. Before
deleting, clear shows what goes and how much, and waits for "yes". --dry-run only shows it.

Quit Shot Library before running any of these three commands.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import shlex
import shutil
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path, PurePosixPath

from server import filmscsv

from .common import (Progress, Stop, ask, clean_parts, disk_error, disk_kind, duration, estimate, files_word,
                     free_bytes, full_sync, gb, hash_file, holders, inside, load_settings, on_disk_error, part_path,
                     port_owner, read_json, require_disk, require_folder, skip_name, write_copy, write_json)

MANIFEST = "library-manifest.json"     # the manifest in the backup folder
# In the backup folder while the backup is unfinished: what is already written. A repeat run after a stop
# doesn't copy these files again but only checks them; even the first backup can be continued.
PROGRESS = "library-backup-progress.json"
PROGRESS_SECONDS = 10                  # how often to write the backup progress
RECORD = "library-backup.json"         # in data/: where the last checked backup is
# In data/ while a restore is unfinished: from where and when. The launcher
# doesn't start the service on a half-restored library, and backup asks before
# overwriting the backup with such data. Removed at the end of restore and after clear.
RESTORING = "library-restore.json"
SYNC_BYTES = 64 * 2**20
RESERVE = 2 * 10**9
# How many files may drop out of the backup without a question. A whole section,
# or collections and hidden shots, never drop out without a question.
GONE_LIMIT = 100

# What goes into the backup (top-level folders and files of data/). exports only with --exports.
# board_frames: still frames at the chosen moment of videos in collections, kept with them (server/frames.py).
# speech and captions: what is said in the films (pipeline speech) and what happens in each shot (pipeline
# captions): rebuilt from the films, but each takes hours.
BACKUP = ("index", "index-so400m", "thumbs", "proxies", "text", "embeddings", "embeddings-so400m", "stats", "speech",
          "captions", "library.db", "user.db", "board_frames", "source-hashes.json")
# What clear deletes: it can be built again from the films or brought back from a backup. user.db only with the flag.
CLEAR = ("index", "index-so400m", "thumbs", "proxies", "text", "embeddings", "embeddings-so400m", "stats", "speech",
         "captions", "library.db", "exports", "tmp")
# In exports, clear leaves downloads from Moving Image Archive alone: they can't be rebuilt from the films.
KEEP_IN_EXPORTS = ("exports/moving-image-archive/",)
# Caches: they need no backup, they fill up again as the service works.
CACHES = ("exports/", "tmp/")

LABEL = {
    "index": "search index",
    "index-so400m": "search index for SigLIP 2 So400m",
    "thumbs": "shot thumbnails",
    "proxies": "film proxies",
    "text": "text recognized in frames",
    "embeddings": "frame vectors",
    "embeddings-so400m": "frame vectors for SigLIP 2 So400m",
    "stats": "cutting stats",
    "speech": "speech recognized in the films",
    "captions": "shot descriptions",
    "library.db": "pipeline database (films and shots)",
    "user.db": "collections and hidden shots",
    "board_frames": "stills of the chosen moments of videos in collections",
    "source-hashes.json": "where the film files are",
    "exports": "export cache and archive downloads",
    "tmp": "temporary files",
    "films.csv": "film catalog",
}
# The film catalog lies in the project folder (films_csv in the settings), not in data/, and holds the user's
# own edits (titles, rights, country, mixed, holds) that can't be rebuilt from the films. It goes into the
# backup under this name, at the top of the backup folder.
CATALOG = "films.csv"
UNTOUCHED = ("models (data/models), reports and contact sheets, logs, database backups (data/backups), "
             "shots downloaded from Moving Image Archive, the downloader, the Vimeo cookie, "
             "other videos watched for Claude (data/watch)")


def config():
    return load_settings()


def mac_path(cfg, rel: str) -> Path:
    """Where a file of the backup lives on the Mac: the catalog at its path from the settings, the rest in data/."""
    catalog = getattr(cfg, "films_csv", None)
    return Path(catalog) if rel == CATALOG and catalog else cfg.data_dir / rel


def catalog_rows(path: Path) -> int | None:
    """How many films a films.csv lists, read by the rule every reader of the catalog shares (server/filmscsv.py:
    commas or semicolons, quoted cells over several lines); None if it can't be read."""
    try:
        return sum(1 for row in filmscsv.read_rows(path)
                   if any(str(v).strip() for v in row.values() if v is not None))
    except (OSError, UnicodeDecodeError, csv.Error):
        return None


def catalog_text(n: int | None) -> str:
    return "a file that can't be read" if n is None else f"{n} film" + ("" if n == 1 else "s")


def model_of(cfg):
    """The search model from the settings; a cfg without one means Base."""
    from server import models

    return getattr(cfg, "model", models.BASE)


# Temporary folders of the service's runs inside folders that go into the backup: frames work in
# board_frames/.work (server/frames.py) and after a crash can leave a copy of the Vimeo cookie there. They are
# not part of the library, and the service clears them when it starts.
SKIP = ("board_frames/.work",)

# Leftovers of an interrupted index build (pipeline/index.py, replace_dir): index.old, index-so400m.new-4242.
LEFTOVER_DIR = re.compile(r"^index(-[a-z0-9]+)?\.(old|new-(\d+))$")
# What lies in data/ and is not part of clear: the "Kept" line already mentions it.
# watch: other videos watched for the bridge (server/watch.py), their own index and this Mac's speed.
KNOWN = ("models", "reports", "logs", "backups", "downloads", "watch", "user.db", "board_frames", "source-hashes.json", "library-backup.json",
         "film-copies.json", "service.key", "vimeo-cookie.txt", "job.json", "update.json", "news.json", "hosts.json", RESTORING)


def default_port() -> int | None:
    try:
        from server.config import server_settings

        return server_settings().port
    except Exception:   # the settings are broken: the server can't be running anyway
        return None


def top(rel: str) -> str:
    return rel.split("/", 1)[0]


def list_files(data: Path, names: tuple[str, ...]) -> tuple[dict[str, os.stat_result], list[str]]:
    """Files of these top-level folders and files of data/: path -> stat. The second item is links: the real
    files are elsewhere, and these commands don't handle them."""
    files: dict[str, os.stat_result] = {}
    links: list[str] = []
    for name in names:
        p = data / name
        if p.is_symlink():
            links.append(name)
            continue
        if p.is_file():
            files[name] = p.stat()
            continue
        if not p.is_dir():
            continue
        for dirpath, dirnames, fnames in os.walk(p, followlinks=False):
            base = Path(dirpath)
            for d in list(dirnames):
                if str((base / d).relative_to(data)) in SKIP:
                    dirnames.remove(d)
                elif (base / d).is_symlink():
                    links.append(str((base / d).relative_to(data)))
                    dirnames.remove(d)
            for n in fnames:
                f = base / n
                rel = str(f.relative_to(data))
                if n.startswith(".") and n.endswith(".part"):
                    continue
                if f.is_symlink():
                    links.append(rel)
                elif f.is_file():
                    files[rel] = f.stat()
    return dict(sorted(files.items())), sorted(links)


def summary(sizes: dict[str, int], out, indent: str = "  ", labels: dict | None = None) -> None:
    acc: dict[str, list[int]] = {}
    names = {**LABEL, **(labels or {})}
    for rel, size in sizes.items():
        a = acc.setdefault(names.get(top(rel), top(rel)), [0, 0])
        a[0] += size
        a[1] += 1
    for name, (size, n) in sorted(acc.items(), key=lambda x: -x[1][0]):
        out(f"{indent}{gb(size):>8}  {name} ({files_word(n)})")


def q(p) -> str:
    """A path in a command the user will copy: quoted if it has spaces."""
    return shlex.quote(str(p))


def ensure_stopped(cfg, port: int | None, out=print) -> None:
    """The service is stopped. Another program on its port doesn't block the commands: it doesn't count as a
    running service."""
    kind, who = port_owner(port, cfg.data_dir) if port else ("free", "")
    if kind == "service":
        raise Stop(f"Shot Library is running (port {port}). Quit it and run the command again.")
    if kind == "other-service":
        raise Stop(f"Port {port} is used by Shot Library started with another data folder{who}. Stop it and run "
                   "the command again.")
    if kind == "program":
        out(f"Port {port} is used by another program{who}, not by Shot Library. This command doesn't need the "
            "port and goes on. Shot Library can't start until you close that program or change [server] port in "
            "settings.local.toml.")
    busy = holders([cfg.data_dir / "user.db", cfg.data_dir / "library.db", cfg.data_dir / "index" / "index.db",
                    cfg.data_dir / "index-so400m" / "index.db"])
    if busy:
        raise Stop(f"The data is open in another program: {', '.join(busy)}. Quit Shot Library, stop the pipeline "
                   "and run the command again.")


def check_links(links: list[str]) -> None:
    if links:
        raise Stop("The data folder has links to other folders: " + ", ".join(links[:5])
                   + (" and more" if len(links) > 5 else "") + ". The command works only with real files: "
                   "remove the links.")


def remove_empty_dirs(root: Path, keep: frozenset[Path] = frozenset()) -> None:
    """Removes empty folders. A folder with only a .DS_Store left is empty too. A .DS_Store next to subfolders
    and the files in keep (listed in the backup manifest) are left alone: otherwise backup would delete
    thumbs/.DS_Store in the backup while keeping it in the manifest, and restore would refuse that backup."""
    for dirpath, _, _ in os.walk(root, topdown=False):
        p = Path(dirpath)
        if p == root:
            continue
        try:
            if os.listdir(p) == [".DS_Store"] and p / ".DS_Store" not in keep:
                (p / ".DS_Store").unlink()
            p.rmdir()
        except OSError:
            pass


def read_manifest(folder: Path) -> dict:
    m = read_json(folder / MANIFEST)
    files = m.get("files")
    return m if isinstance(files, dict) else {}


def user_records(path: Path) -> dict[str, int] | None:
    """How many collections, shots in collections and hidden shots user.db has. None if the file doesn't read as
    a database (damaged, wrong schema) or an unapplied journal lies next to it (a write was cut short: the real
    contents can't be known without it). The file is opened read-only and not changed."""
    if not path.is_file():
        return None
    journal = path.with_name(path.name + "-journal")
    if journal.is_file() and journal.stat().st_size > 0:
        return None
    try:
        conn = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error:
        return None
    try:
        return {t: int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
                for t in ("boards", "board_items", "hidden_shots")}
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def records_text(n: dict[str, int] | None) -> str:
    if n is None:
        return "a file that can't be read"

    def word(k: int, w: str) -> str:
        return f"{k} {w}" + ("" if k == 1 else "s")

    return (f"{word(n['boards'], 'collection')} with {word(n['board_items'], 'shot')}, "
            f"{word(n['hidden_shots'], 'hidden shot')}")


def same_folder(a: str, b: Path) -> bool:
    return os.path.realpath(a) == os.path.realpath(b)


# --- backup --------------------------------------------------------------------------

BACKUP_STATE = "The earlier manifest is untouched."
BACKUP_RESUME = ": it continues where it stopped"


@on_disk_error("The backup", BACKUP_STATE, BACKUP_RESUME)
def backup(dest: Path, exports: bool = False, verify_all: bool = False, dry_run: bool = False, yes: bool = False,
           answer: str | None = None, cfg=None, port: int | None = -1, out=print) -> int:
    cfg = cfg or config()
    port = default_port() if port == -1 else port
    data = cfg.data_dir
    dest = Path(dest).expanduser().absolute()
    require_disk(dest)
    require_folder(dest, "backup folder")
    if inside(dest, data) or inside(data, dest):
        raise Stop(f"The backup folder {dest} overlaps the data folder {data}. Choose a folder on the external "
                   "drive.")
    old = read_manifest(dest)
    progress = read_json(dest / PROGRESS)
    if not isinstance(progress.get("from"), str):
        progress = {}
    pfiles = progress.get("files") if isinstance(progress.get("files"), dict) else {}
    if (dest.exists() and any(n for n in os.listdir(dest) if not skip_name(n) and n != PROGRESS)
            and not old and not progress):
        raise Stop(f"{dest} already has other files and no backup manifest ({MANIFEST}). Choose an empty folder "
                   "or the folder of an earlier backup.")
    for rec, what in ((old, "a backup"), (progress, "an unfinished backup")):
        if rec and isinstance(rec.get("from"), str) and not same_folder(rec["from"], data):
            n = len(rec["files"]) if isinstance(rec.get("files"), dict) else 0
            raise Stop(f"{dest} holds {what} of another data folder: {rec['from']}, made {rec.get('date', '?')}, "
                       f"{files_word(n)}. It wasn't changed. Choose another folder for the backup of {data}.")
    # The backup removes files by the paths in its own manifest: a record pointing outside the backup folder
    # must stop it before anything is deleted, as it stops restore.
    for listed, what, advice in (
            (old.get("files", {}) if old else {}, "backup manifest", "Make the backup in an empty folder instead."),
            (pfiles, "progress file of the unfinished backup",
             f"Delete {PROGRESS} in that folder and run the command again.")):
        broken = bad_records(listed)
        if broken:
            raise Stop(f"The {what} in {dest} is damaged: {files_word(len(broken))} with a wrong path or record "
                       f"({', '.join(broken[:3])}). Nothing changed. {advice}")
    # Whether the library is built: the index of the chosen model or of any other. A library
    # built only with So400m is backed up the same way as one built with Base.
    from server import models

    spec = model_of(cfg)
    if not any((data / m.index_dir / "index.db").is_file() for m in (spec, *models.MODELS.values())):
        raise Stop(f"The library isn't built: {data} has no search index ({spec.index_dir} for {spec.name}), so "
                   "there is nothing to back up. The earlier backup is untouched.")
    names = BACKUP + (("exports",) if exports else ())
    files, links = list_files(data, names)
    if exports:   # unfinished clips (exports/tmp) are not copied
        files = {r: st for r, st in files.items() if not r.startswith("exports/tmp/")}
    # A catalog missing on the Mac doesn't take the backup's copy away: restore brings it back from there.
    if getattr(cfg, "films_csv", None) and mac_path(cfg, CATALOG).is_file():
        files[CATALOG] = mac_path(cfg, CATALOG).stat()
    check_links(links)
    try:
        ensure_stopped(cfg, port, out)
    except Stop as e:
        if not dry_run:
            raise
        out(f"{e} The dry run shows the plan anyway.")

    oldf: dict = old.get("files", {}) if old else {}
    selected = {top(r) for r in files} | set(names)

    def same(rel: str) -> bool:
        rec, d = oldf.get(rel), dest / rel
        st = files[rel]
        return (isinstance(rec, dict) and rec.get("size") == st.st_size and rec.get("mtime_ns") == st.st_mtime_ns
                and d.is_file() and d.stat().st_size == st.st_size)

    changed = [r for r in files if not same(r)]

    def copied_before(rel: str) -> bool:
        """Written by an earlier interrupted run, and not changed since, neither on the Mac nor in the backup."""
        rec, d = pfiles.get(rel), dest / rel
        st = files[rel]
        return (isinstance(rec, dict) and rec.get("size") == st.st_size and rec.get("mtime_ns") == st.st_mtime_ns
                and isinstance(rec.get("sha256"), str) and d.is_file() and d.stat().st_size == st.st_size)

    resumed = {r for r in changed if copied_before(r)}
    gone = [r for r in oldf if top(r) in selected and r not in files
            and not (r.startswith("exports/") and not exports)]
    need = sum(files[r].st_size for r in changed if r not in resumed)
    total = sum(st.st_size for st in files.values())
    kind = disk_kind(dest)
    free = free_bytes(dest)
    out(f"Library backup to {dest}: {files_word(len(files))}, {gb(total)}.")
    if old:
        out(f"Changed or added since the last backup ({old.get('date', '?')}): {files_word(len(changed))}, "
            f"{gb(need)}. To remove from the backup: {files_word(len(gone))}.")
    if changed:
        summary({r: files[r].st_size for r in changed}, out)
    if resumed:
        out(f"Copied before the backup stopped last time: {files_word(len(resumed))}, "
            f"{gb(sum(files[r].st_size for r in resumed))}. They are checked now, not copied again.")
    # What the backup would lose: whole sections, many files, collections and hidden shots.
    risky = False
    kept = [r for r in gone if not r.startswith(CACHES) or r.startswith(KEEP_IN_EXPORTS)]
    whole = sorted({top(r) for r in kept} - {top(r) for r in files})
    if whole or len(kept) > GONE_LIMIT:
        out(f"These are in the backup but no longer in {data}, and the backup will lose them:")
        summary({r: oldf[r].get("size", 0) if isinstance(oldf[r], dict) else 0 for r in gone}, out)
        if whole:
            out("  Gone from the Mac completely: " + ", ".join(f"{LABEL.get(n, n)} ({n})" for n in whole) + ".")
        risky = True
    if "user.db" in changed and "user.db" in oldf and (dest / "user.db").is_file():
        mac, bak = user_records(data / "user.db"), user_records(dest / "user.db")
        if (mac is None or not any(mac.values())) and (bak is None or any(bak.values())):
            out(f"Collections and hidden shots: the backup has {records_text(bak)}, and user.db on the Mac has "
                f"{records_text(mac)}. The backup would get the Mac's file instead.")
            risky = True
    # The backup's catalog holds edits that can't be rebuilt from the films: a new copy from the Mac never
    # replaces it silently. The old file stays next to the new one, and a catalog with fewer films gets a warning.
    # A file saved without edits has a new time but the same content: then there is nothing to keep.
    keep_catalog = (CATALOG in changed and CATALOG not in resumed and (dest / CATALOG).is_file()
                    and hash_file(mac_path(cfg, CATALOG)) != hash_file(dest / CATALOG))
    if keep_catalog:
        mac_n, bak_n = catalog_rows(mac_path(cfg, CATALOG)), catalog_rows(dest / CATALOG)
        if mac_n is None or (bak_n is not None and mac_n < bak_n):
            out(f"Film catalog: {mac_path(cfg, CATALOG)} on the Mac lists {catalog_text(mac_n)}, the backup's "
                f"lists {catalog_text(bak_n)}. The backup gets the Mac's file and keeps its own next to it as "
                "films.before-backup-<date>.csv.")
    unfinished = read_json(data / RESTORING)
    if isinstance(unfinished.get("from"), str):
        out(f"A restore into {data} from {unfinished['from']} didn't finish (started {unfinished.get('started', '?')}): "
            "the Mac may have only part of the library. Finish it first: uv run python -m tools.library restore "
            f"{q(unfinished['from'])}")
        risky = True
    passes = (estimate(need, len(changed) - len(resumed), kind)
              + estimate(sum(files[r].st_size for r in resumed), len(resumed), kind, 1)
              + (estimate(total - need, len(files) - len(changed), kind, 1) if verify_all else 0))
    out(f"{gb(free)} free. Copying and checking will take {duration(passes)}.")
    if need and need + RESERVE > free:
        raise Stop(f"Not enough space on the disk: {gb(need)} needed plus {gb(RESERVE)} spare, {gb(free)} free. "
                   "Free up space or choose another drive.")
    if dry_run:
        out("Dry run: nothing changed." + (" A real run will ask before the backup loses this." if risky else ""))
        return 0
    if risky and not yes and not ask("Change the backup anyway? Type yes: ", answer, out):
        out(f"Canceled. The backup is unchanged. If this data went missing on the Mac by mistake, bring it back "
            f"first: uv run python -m tools.library restore {q(dest)}. To confirm without the question, add --yes.")
        return 1

    t0 = time.monotonic()
    dest.mkdir(parents=True, exist_ok=True)
    clean_parts(dest)
    saved_catalog = None
    if keep_catalog:
        saved_catalog = dest / f"films.before-backup-{datetime.now():%Y-%m-%d-%H%M%S}.csv"
        shutil.copy2(dest / CATALOG, saved_catalog)
    sums: dict[str, str] = {r: pfiles[r]["sha256"] for r in resumed}
    # The backup progress is written to the backup folder before the first file and then every few seconds:
    # after a stop (Ctrl+C, the cable came out) a repeat run continues instead of starting over.
    done = {r: pfiles[r] for r in resumed}
    started = progress.get("date") or f"{datetime.now():%Y-%m-%d %H:%M}"

    def save_progress() -> None:
        write_json(dest / PROGRESS, {"version": 1, "from": str(data), "date": started, "files": done})

    save_progress()
    saved = time.monotonic()
    prog = Progress("Copying", need, len(changed) - len(resumed))
    try:
        for rel in changed:
            if rel in resumed:
                continue
            sums[rel] = write_copy(mac_path(cfg, rel), dest / rel, prog, sync=files[rel].st_size >= SYNC_BYTES)
            done[rel] = {"size": files[rel].st_size, "mtime_ns": files[rel].st_mtime_ns, "sha256": sums[rel]}
            if time.monotonic() - saved > PROGRESS_SECONDS:
                full_sync(dest / rel)
                save_progress()
                saved = time.monotonic()
            prog.file_done()
        prog.close()
        if changed:
            full_sync(dest / changed[-1])
        prog = Progress("Checking", need, len(changed))
        bad = []
        for rel in changed:
            if hash_file(dest / rel, prog) != sums[rel]:
                sums[rel] = write_copy(mac_path(cfg, rel), dest / rel, sync=True)
                if hash_file(dest / rel) != sums[rel]:
                    bad.append(rel)
            prog.file_done()
        prog.close()
        if verify_all:
            for rel in (r for r in files if r not in sums):
                if hash_file(dest / rel) != oldf[rel]["sha256"]:
                    bad.append(rel)
    except KeyboardInterrupt:
        prog.close()
        save_progress()
        # The first backup has no earlier manifest, so none is mentioned.
        out("\nStopped." + (f" {BACKUP_STATE}" if old else "") + " Run the command again: it continues where it "
            "stopped.")
        return 130
    except OSError as e:
        prog.close()
        try:
            save_progress()
        except OSError:
            pass
        raise disk_error(e, "The backup", BACKUP_STATE if old else "", BACKUP_RESUME) from None
    for rel in gone:
        (dest / rel).unlink(missing_ok=True)
    remove_empty_dirs(dest, keep=frozenset(dest / r for r in files))
    entries ={r: v for r, v in oldf.items() if top(r) not in selected or (r.startswith("exports/") and not exports)}
    for rel, st in files.items():
        if rel in bad:
            continue
        sha = sums.get(rel) or oldf[rel]["sha256"]
        entries[rel] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": sha}
    now = datetime.now()
    write_json(dest / MANIFEST, {"version": 1, "from": str(data), "date": f"{now:%Y-%m-%d %H:%M}",
                                 "exports": exports or bool(old.get("exports")), "files": entries})
    full_sync(dest / MANIFEST)
    (dest / PROGRESS).unlink(missing_ok=True)
    if bad:
        (data / RECORD).unlink(missing_ok=True)
        out(f"The backup failed the check: {files_word(len(bad))} ({', '.join(bad[:3])}). Run the command again. "
            "If it happens again, the drive may be faulty. Clear won't run until the backup passes the check.")
        return 1
    write_json(data / RECORD, {"dest": str(dest), "date": f"{now:%Y-%m-%d %H:%M}"})
    if old and not changed and not gone:
        out(f"The backup is up to date: nothing changed since {old.get('date', '?')} ({files_word(len(files))}, "
            f"{gb(total)}).")
    else:
        out(f"Backup: {'changed' if old else 'copied'} {files_word(len(changed) - len(resumed))}, {gb(need)}"
            + (f", {len(resumed)} more copied before the stop" if resumed else "")
            + (f", removed from the backup: {len(gone)}" if gone else "")
            + f", all checked (took {duration(time.monotonic() - t0)}). The backup has {files_word(len(entries))}, "
            f"{gb(sum(v['size'] for v in entries.values()))}: {dest}"
            + (f". Its previous films.csv is kept in {saved_catalog}" if saved_catalog else ""))
    return 0


# --- restore -------------------------------------------------------------------------

def bad_records(listed: dict) -> list[str]:
    """Manifest records that restore doesn't trust: a path outside the data folder or not from the backup,
    a record of the wrong shape."""
    names = BACKUP + ("exports", CATALOG)
    bad = []
    for rel, rec in listed.items():
        p = PurePosixPath(rel) if isinstance(rel, str) else None
        ok = (p is not None and rel and not p.is_absolute() and ".." not in p.parts and "\\" not in rel
              and p.parts[0] in names and isinstance(rec, dict)
              and all(isinstance(rec.get(k), int) and not isinstance(rec.get(k), bool) and rec[k] >= 0
                      for k in ("size", "mtime_ns"))
              and isinstance(rec.get("sha256"), str) and len(rec["sha256"]) == 64)
        if not ok:
            bad.append(str(rel))
    return bad


def service_check(cfg) -> str | None:
    """What the service lacks with the chosen model, or None. Models are not in the backup, and the index of the
    chosen model may not be in it either. Without any index the service starts and only the search of the user's
    own films waits; it refuses to start when another model's index lies there, or when the index is there but
    the model files that search needs are not (server/library.py)."""
    from server import models
    from server.search import other_indexes

    spec = model_of(cfg)
    data = cfg.data_dir
    has_index = (data / spec.index_dir / "index.db").is_file()
    stop, wait = [], []
    if not has_index:
        text = (f"There's no search index for {spec.name} in {data / spec.index_dir}: the backup doesn't have it. "
                "Build it with uv run python -m pipeline embed, then uv run python -m pipeline index")
        # Switching models helps only when another model's index is there; that case also stops the service.
        if other_indexes(data / spec.index_dir, spec.model_id):
            stop.append(text + ", or set [model] name in settings.local.toml to a model whose index you have.")
        else:
            wait.append(text + ".")
    need = (models.TOKENIZER, models.TOKEN_TABLE, f"text.{spec.text_variant}.onnx")
    lost = [n for n in need if not (data / spec.onnx_dir / n).is_file()]
    if lost:
        (stop if has_index else wait).append(
            f"The model files for {spec.name} are missing in {data / spec.onnx_dir} ({', '.join(lost)}). "
            f"Models aren't part of the backup: install them with {models.install_command(spec)}")
    if stop:
        return "Shot Library won't start yet. " + " ".join(stop + wait)
    if wait:
        return "Shot Library starts, but it can't search your own films yet. " + " ".join(wait)
    return None


RESTORE_STATE = "Files restored so far are checked."
RESTORE_RESUME = ": it skips the finished files"


@on_disk_error("The restore", RESTORE_STATE, RESTORE_RESUME)
def restore(src: Path, overwrite: bool = False, dry_run: bool = False, yes: bool = False, answer: str | None = None,
            cfg=None, port: int | None = -1, out=print) -> int:
    cfg = cfg or config()
    port = default_port() if port == -1 else port
    data = cfg.data_dir
    src = Path(src).expanduser().absolute()
    require_disk(src)
    m = read_manifest(src)
    listed: dict = m.get("files", {})
    if not listed:
        raise Stop(f"{src} has no backup manifest ({MANIFEST}). It isn't a library backup, or the backup didn't "
                   "finish.")
    broken = bad_records(listed)
    if broken:
        raise Stop(f"The backup manifest in {src} is damaged: {files_word(len(broken))} with a wrong path or record "
                   f"({', '.join(broken[:3])}). Nothing changed. Use another backup, or make the backup again.")
    lost = [r for r, rec in listed.items() if not (src / r).is_file() or (src / r).stat().st_size != rec["size"]]
    if lost:
        raise Stop(f"The backup is missing {files_word(len(lost))} from its manifest ({', '.join(lost[:3])}). "
                   "Nothing changed. Use another backup.")
    require_folder(data, "data folder")
    try:
        ensure_stopped(cfg, port, out)
    except Stop as e:
        if not dry_run:
            raise
        out(f"{e} The dry run shows the plan anyway.")
    unfinished = read_json(data / RESTORING)
    same, differ, missing = [], [], []
    for rel, rec in listed.items():
        p = mac_path(cfg, rel)
        if not p.exists():
            missing.append(rel)
        elif p.is_file() and not p.is_symlink() and p.stat().st_size == rec["size"] and hash_file(p) == rec["sha256"]:
            same.append(rel)
        else:
            differ.append(rel)
    # Collections and hidden shots. An empty user.db on the Mac (a service started after an interrupted
    # restore creates one) is replaced from the backup without a question: there is nothing in it to lose.
    # A non-empty or unreadable one stays, and the command says plainly what the backup has and how to take it.
    empty_user, user_note = [], ""
    if "user.db" in differ:
        mac, bak = user_records(data / "user.db"), user_records(src / "user.db")
        if mac is not None and not any(mac.values()):
            differ.remove("user.db")
            empty_user = ["user.db"]
        else:
            user_note = (f"Collections and hidden shots: user.db on the Mac has {records_text(mac)}, the backup has "
                         f"{records_text(bak)}.")
    # The catalog on the Mac may hold edits made after the backup: it stays unless --overwrite, like user.db.
    catalog_note = ""
    if CATALOG in differ:
        catalog_note = (f"Film catalog: {mac_path(cfg, CATALOG)} on the Mac lists "
                        f"{catalog_text(catalog_rows(mac_path(cfg, CATALOG)))}, the backup's lists "
                        f"{catalog_text(catalog_rows(src / CATALOG))}.")
    # Missing files are always restored; files that differ stay as they are and are replaced only with
    # --overwrite: one changed file doesn't stop the rest from coming back.
    todo = missing + empty_user + (differ if overwrite else [])
    need = sum(listed[r]["size"] for r in todo)
    total = sum(r["size"] for r in listed.values())
    free = free_bytes(data if data.exists() else data.parent)
    out(f"Backup in {src} from {m.get('date', '?')}: {files_word(len(listed))}, {gb(total)}.")
    if isinstance(unfinished.get("from"), str):
        out(f"The restore from {unfinished['from']} started {unfinished.get('started', '?')} didn't finish. "
            + ("This run finishes it." if same_folder(unfinished["from"], src) else
               "This run restores from another backup."))
    out(f"On the Mac and matching: {len(same)}. Missing: {len(missing)}. On the Mac but different: "
        f"{len(differ) + len(empty_user)}.")
    if todo:
        summary({r: listed[r]["size"] for r in todo}, out)
    if empty_user:
        out(f"Collections and hidden shots: user.db on the Mac is empty, the backup has "
            f"{records_text(user_records(src / 'user.db'))}. The empty file is replaced with the backup's.")
    kept = differ if not overwrite else []
    if kept:
        one = len(kept) == 1
        # films.csv lives in the project folder, the rest in the data folder: "the Mac" covers both
        out(f"The Mac has {files_word(len(kept))} that {'differs' if one else 'differ'} from the backup "
            f"({', '.join(kept[:3])}" + (" and more" if len(kept) > 3 else "") + f"). {'It is' if one else 'They are'} "
            f"kept as {'it is' if one else 'they are'}. To replace {'it' if one else 'them'} with the backup, run "
            "the command with --overwrite.")
    if differ:
        # With --overwrite too: the question below replaces these, so it comes after the counts
        if user_note:
            out(user_note)
        if catalog_note:
            out(catalog_note)
    out(f"{gb(free)} free on the Mac. Copying and checking will take "
        f"{duration(estimate(need, len(todo), disk_kind(src)))}.")
    if need and need + RESERVE > free:
        raise Stop(f"Not enough space on the Mac: {gb(need)} needed plus {gb(RESERVE)} spare, {gb(free)} free. "
                   "Free up space and run the command again.")
    if dry_run:
        out("Dry run: nothing changed.")
        return 0
    if overwrite and differ and not yes and not ask(
            f"Replace {files_word(len(differ))} on the Mac with the backup? Type yes: ", answer, out):
        out("Canceled. Nothing changed.")
        return 1

    t0 = time.monotonic()
    data.mkdir(parents=True, exist_ok=True)
    stamp = f"{datetime.now():%Y-%m-%d-%H%M%S}"
    saved_user = None
    if "user.db" in todo and "user.db" not in missing + empty_user:
        # --overwrite replaces a non-empty or unreadable user.db: the old one goes next to the database backups.
        saved_user = data / "backups" / f"user.before-restore-{stamp}.db"
        saved_user.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(data / "user.db", saved_user)
    saved_catalog = None
    if CATALOG in todo and CATALOG not in missing:
        # --overwrite replaces the Mac's catalog: the old one goes next to the database backups too.
        saved_catalog = data / "backups" / f"films.before-restore-{stamp}.csv"
        saved_catalog.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(mac_path(cfg, CATALOG), saved_catalog)
    for rel in todo:
        part_path(mac_path(cfg, rel)).unlink(missing_ok=True)   # own partial copy; other .part files are left alone
        journal = data / f"{rel}-journal"
        if rel.endswith(".db") and journal.is_file():
            # SQLite would apply the old database's journal of a cut-short write to the restored one and damage it.
            journal.rename(journal.with_name(f"{journal.name}.before-restore-{stamp}"))
    write_json(data / RESTORING, {"version": 1, "from": str(src), "date": m.get("date", ""),
                                  "started": f"{datetime.now():%Y-%m-%d %H:%M}"})
    # Each copy is read back before it takes the file's name, so a file that fails stays on the Mac as it was.
    damaged, unwritten = [], []
    prog = Progress("Restoring", 2 * need, len(todo), passes=2)
    try:
        for rel in todo:
            rec = listed[rel]
            dst = mac_path(cfg, rel)
            for _ in range(2):
                got = write_copy(src / rel, dst, prog, sync=False, expect=rec["sha256"], check=True)
                if got:
                    break      # "" means the copy read back wrong: write it once more
            if got == rec["sha256"]:
                os.utime(dst, ns=(time.time_ns(), rec["mtime_ns"]))
            elif got:
                damaged.append(rel)      # damaged in the backup itself: a retry won't help
            else:
                unwritten.append(rel)
            prog.file_done()
    except KeyboardInterrupt:
        prog.close()
        out("\nStopped. The library on the Mac is only partly restored: don't open Shot Library yet. Run the "
            "command again: it skips the finished files.")
        return 130
    prog.close()
    if saved_user:
        out(f"The Mac's previous user.db is kept in {saved_user}.")
    if saved_catalog:
        out(f"The Mac's previous films.csv is kept in {saved_catalog}.")
    if damaged or unwritten:
        # The RESTORING mark stays: the launcher won't start the service on a library with files missing.
        for names, what in ((damaged, "Damaged in the backup"), (unwritten, "Copied wrong to the Mac twice")):
            if names:
                out(f"{what}, not restored: {files_word(len(names))} ({', '.join(names[:3])}"
                    + (" and more" if len(names) > 3 else "") + ").")
        advice = " and ".join((["take the damaged files from another backup or build them again from the films"]
                               if damaged else []) + (["check the Mac's disk in Disk Utility"] if unwritten else []))
        out("The Mac's own copies of these files, if it had any, weren't changed. The restore isn't finished, so "
            f"Shot Library won't start yet. Run the command again. If it happens again, {advice}. To open Shot "
            f"Library without these files, delete {data / RESTORING}")
        return 1
    (data / RESTORING).unlink(missing_ok=True)
    write_json(data / RECORD, {"dest": str(src), "date": m.get("date", "")})
    if kept:
        state = (f"{len(listed) - len(kept)} of {files_word(len(listed))} on the Mac match the backup manifest, "
                 f"{len(kept)} kept as {'it was' if len(kept) == 1 else 'they were'}.")
    else:
        state = f"All {files_word(len(listed))} on the Mac match the backup manifest."
    gaps = service_check(cfg)
    if gaps:
        tail = ""
    elif user_note and "user.db" in kept:
        tail = (f" {user_note} The Mac's file is kept. If those are the collections you want, you can open Shot "
                f"Library. To take the backup's instead: uv run python -m tools.library restore {q(src)} "
                "--overwrite (it asks first and keeps the Mac's file in data/backups).")
    else:
        tail = " You can open Shot Library."
    out(f"Restored: {files_word(len(todo))}, {gb(need)} (took {duration(time.monotonic() - t0)}). {state}{tail}")
    if catalog_note and CATALOG in kept:
        out(f"{catalog_note} The Mac's file is kept. To take the backup's instead: uv run python -m tools.library "
            f"restore {q(src)} --overwrite (it asks first and keeps the Mac's file in data/backups).")
    if gaps:
        out(gaps)
    return 0


# --- clear ---------------------------------------------------------------------------

def backup_status(cfg, targets: dict[str, os.stat_result]) -> tuple[str | None, list[str], dict]:
    """(error or None, files to delete that are not in the backup or changed after it, the record)."""
    data = cfg.data_dir
    rec = read_json(data / RECORD)
    if not rec.get("dest"):
        return ("There is no checked backup. Make one first: uv run python -m tools.library backup FOLDER.", [],
                rec)
    dest = Path(rec["dest"])
    try:
        require_disk(dest)
    except Stop as e:
        return f"The backup from {rec.get('date', '?')} is in {dest}, but {str(e)[0].lower()}{str(e)[1:]}", [], rec
    m = read_manifest(dest)
    if not m:
        return (f"{dest} has no backup manifest. Make the backup again: uv run python -m tools.library backup "
                "FOLDER.", [], rec)
    listed = m["files"]
    stale = []
    for rel, st in targets.items():
        if rel.startswith(CACHES):
            continue
        r = listed.get(rel)
        if (not isinstance(r, dict) or r.get("size") != st.st_size or r.get("mtime_ns") != st.st_mtime_ns
                or not (dest / rel).is_file() or (dest / rel).stat().st_size != st.st_size):
            stale.append(rel)
    return None, stale, {**rec, "dest": str(dest), "date": m.get("date", rec.get("date", "?"))}


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def tree_stats(p: Path) -> tuple[int, int]:
    """Size and file count of a folder (or a file); links are not followed."""
    if p.is_symlink() or p.is_file():
        return p.lstat().st_size, 1
    total = count = 0
    for dirpath, _, names in os.walk(p, followlinks=False):
        for n in names:
            try:
                total += (Path(dirpath) / n).lstat().st_size
                count += 1
            except OSError:
                pass
    return total, count


def leftovers(data: Path, names: tuple[str, ...]) -> tuple[list[Path], dict[Path, int], list[str]]:
    """Leftovers of interrupted work that clear deletes too: folders of an interrupted index build
    (index.old, index-so400m.new-4242) and partial copies (.name.part) in the clear sections.
    Returns (folders, files -> size, folders of a build a live process is still running)."""
    dirs, parts, running = [], {}, []
    if not data.is_dir():
        return dirs, parts, running
    for p in sorted(data.iterdir()):
        m = LEFTOVER_DIR.match(p.name)
        if not m or not p.is_dir() or p.is_symlink():
            continue
        if m.group(3) and int(m.group(3)) != os.getpid() and pid_alive(int(m.group(3))):
            running.append(p.name)
        else:
            dirs.append(p)
    for name in names:
        d = data / name
        if not d.is_dir() or d.is_symlink():
            continue
        for dirpath, _, fnames in os.walk(d, followlinks=False):
            for n in fnames:
                f = Path(dirpath) / n
                if n.startswith(".") and n.endswith(".part") and not f.is_symlink():
                    parts[f] = f.lstat().st_size
    return dirs, parts, running


def others(data: Path, skip: set[str]) -> list[tuple[str, int]]:
    """What else lies in data/ and is not named in the "Kept" line: name and size."""
    known = set(CLEAR) | set(BACKUP) | set(KNOWN) | skip
    try:
        names = sorted(os.listdir(data))
    except OSError:
        return []
    return [(n, tree_stats(data / n)[0]) for n in names if n not in known and not skip_name(n) and not n.startswith(".")]


@on_disk_error("Clear", "Some files may be deleted already: they are all in the backup.")
def clear(user_db: bool = False, dry_run: bool = False, yes: bool = False, answer: str | None = None, cfg=None,
          port: int | None = -1, out=print) -> int:
    cfg = cfg or config()
    port = default_port() if port == -1 else port
    data = cfg.data_dir
    # Video still frames go with the collections: without user.db they belong to nothing (the server would remove
    # them at startup anyway).
    names = CLEAR + (("user.db", "board_frames") if user_db else ())
    targets, links = list_files(data, names)
    targets = {r: st for r, st in targets.items() if not r.startswith(KEEP_IN_EXPORTS)}
    check_links(links)
    left_dirs, left_parts, running = leftovers(data, names)
    if running:
        raise Stop(f"The pipeline is building the search index right now ({', '.join(running)} in {data}). Wait "
                   "until it finishes, then run the command again.")
    dir_stats = [tree_stats(d) for d in left_dirs]
    left_size = sum(sz for sz, _ in dir_stats) + sum(left_parts.values())
    n_left = len(left_parts) + sum(n for _, n in dir_stats)
    if not targets and not left_dirs and not left_parts:
        out(f"Nothing to clear: {data} has no generated library data.")
        return 0
    try:
        ensure_stopped(cfg, port, out)
    except Stop as e:
        if not dry_run:
            raise
        out(f"{e} The dry run shows the plan anyway.")
    sizes = {r: st.st_size for r, st in targets.items()}
    total = sum(sizes.values())
    out(f"Clear will delete from the Mac, in {data}: {files_word(len(targets) + n_left)}, {gb(total + left_size)}.")
    summary(sizes, out, labels={"exports": "export cache and collection archives"})
    if left_dirs or left_parts:
        names_left = [d.name for d in left_dirs] + [str(f.relative_to(data)) for f in left_parts]
        out(f"  {gb(left_size):>8}  leftovers of an interrupted index build or copy ({', '.join(names_left[:3])}"
            + (" and more" if len(names_left) > 3 else "") + ")")
    out("Kept: " + ("" if user_db else "collections and hidden shots (user.db, board_frames), ") + UNTOUCHED + ".")
    rest = others(data, {d.name for d in left_dirs})
    if rest:
        out(f"Also left in {data}, clear doesn't delete them: "
            + ", ".join(f"{n} ({gb(size)})" for n, size in rest[:8]) + (" and more" if len(rest) > 8 else "")
            + ". Delete them by hand if you don't need them.")
    err, stale, rec = backup_status(cfg, targets)
    if err:
        out(err)
    elif stale:
        out(f"The backup from {rec['date']} in {rec['dest']} isn't up to date: {files_word(len(stale))} changed "
            f"after it or aren't in it ({', '.join(stale[:3])}).")
    else:
        out(f"Up-to-date checked backup: {rec['dest']} from {rec['date']}, it has everything clear deletes. "
            f"To restore: uv run python -m tools.library restore {q(rec['dest'])}")
    if dry_run:
        out("Dry run: nothing changed.")
        return 0
    if err or stale:
        raise Stop("Clear didn't run: it deletes nothing without an up-to-date checked backup. Make a backup: "
                   "uv run python -m tools.library backup FOLDER")
    if not yes and not ask("Delete this from the Mac? Type yes: ", answer, out):
        out("Canceled. Nothing changed.")
        return 1
    for rel in targets:
        (data / rel).unlink(missing_ok=True)
    for f in left_parts:
        f.unlink(missing_ok=True)
    for d in left_dirs:
        shutil.rmtree(d)
    (data / RESTORING).unlink(missing_ok=True)   # nothing left to restore: the data is gone entirely
    for name in names:
        if (data / name).is_dir():
            remove_empty_dirs(data / name)
            try:
                (data / name).rmdir()
            except OSError:
                pass
    out(f"Cleared: {files_word(len(targets) + n_left)}, {gb(total + left_size)}. To restore from the backup: uv run python -m "
        f"tools.library restore {q(rec['dest'])}. To build again from the films: caffeinate -i uv run python -m pipeline.guard -- uv run python -m pipeline all.")
    return 0


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m tools.library", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    b = sub.add_parser("backup", help="back up the library's working data with a manifest and checksums")
    b.add_argument("dest", type=Path, help="backup folder, for example /Volumes/FILMS/library-backup")
    b.add_argument("--exports", action="store_true", help="also the export cache and archive downloads")
    b.add_argument("--verify-all", action="store_true", help="read back and check the whole backup, unchanged files too")
    b.add_argument("--yes", action="store_true", help="don't ask before the backup loses a part of the library, "
                   "many files, or its collections and hidden shots")
    r = sub.add_parser("restore", help="restore the data from a backup and check it")
    r.add_argument("src", type=Path, help="backup folder")
    r.add_argument("--overwrite", action="store_true", help="replace files on the Mac that differ from the backup")
    c = sub.add_parser("clear", help="delete generated library data from the Mac")
    c.add_argument("--user-db", action="store_true", help="also delete collections and hidden shots (user.db)")
    for x in (b, r, c):
        x.add_argument("--dry-run", action="store_true", help="only show the plan, change nothing")
    for x in (r, c):
        x.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    a = p.parse_args(argv)
    try:
        if a.command == "backup":
            code = backup(a.dest, a.exports, a.verify_all, a.dry_run, a.yes)
        elif a.command == "restore":
            code = restore(a.src, a.overwrite, a.dry_run, a.yes)
        else:
            code = clear(a.user_db, a.dry_run, a.yes)
    except Stop as e:
        sys.exit(str(e))
    except OSError as e:          # a drive error the commands didn't catch themselves
        sys.exit(str(disk_error(e, "The command")))
    except KeyboardInterrupt:     # Ctrl+C at a question or before the work started
        print("\nStopped. Run the command again when you're ready.", file=sys.stderr)
        sys.exit(130)
    sys.exit(code)


if __name__ == "__main__":
    main()
