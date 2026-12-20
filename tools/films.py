"""Copy the films to the films drive and check a films folder against the catalog.

  uv run python -m tools.films copy /Volumes/FILMS/films              copy and check every file
  uv run python -m tools.films copy /Volumes/FILMS/films --dry-run    show the plan and time estimate only
  uv run python -m tools.films copy /Volumes/FILMS/films --write-settings
                                    after a good copy, write films_dir to settings.local.toml
                                    (next to the SHOTS_SETTINGS file, if it is set)
  uv run python -m tools.films copy /Volumes/FILMS/films --yes        don't ask before replacing files
  uv run python -m tools.films check                  check the films folder against films.csv
  uv run python -m tools.films check /Volumes/FILMS/films   the same for any folder

copy takes every file in the films folder from the settings (films_dir), puts it in the destination
folder under the same name and checks each one: the sha256 of the copy, read back from the drive,
must match the original and the hash in films.csv. The originals stay untouched. If the destination
already has files with the same names that this command didn't copy, the plan (and --dry-run) says
how many and the command waits for "yes": such a file is replaced if its content differs from the
film. Nothing else in the destination is touched. If a copy stops halfway, run the same command
again: checked files are listed in data/film-copies.json and aren't copied twice. Checked copies
also go to data/source-hashes.json, so the service finds them on the new drive right away.

check reads every file in full (about half an hour per 200 GB on a hard drive) and changes nothing
except those two files in data/. Both commands write details to a report in data/reports/.
"""

from __future__ import annotations

import argparse
import errno
import os
import sys
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .common import (Progress, Stop, ask, disk_error, disk_kind, duration, estimate, files_word, free_bytes, gb,
                     hash_file, inside, kind_label, load_settings, on_disk_error, read_json, require_disk,
                     require_folder, set_local, skip_name, write_copy, write_json, part_path)

JOURNAL = "film-copies.json"   # in data/: which copies are already checked, per destination folder
RESERVE = 2 * 10**9            # left free on the drive


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


@dataclass
class Catalog:
    by_hash: dict[str, str]    # hash -> title
    by_name: dict[str, str]    # name in films.csv (NFC): path relative to the films folder, / between folders -> hash

    @classmethod
    def read(cls, path: Path) -> "Catalog":
        from pipeline.films import read_films_csv

        entries = read_films_csv(path)
        return cls({e.file_hash: e.short_title or e.filename for e in entries},
                   {nfc(e.filename): e.file_hash for e in entries})

    def verdict(self, rel: str, sha: str) -> str:
        """ok: a film from the catalog; changed: a name from the catalog with other content; new: not in the catalog.
        rel is the path relative to the folder, compared with films.csv names as the pipeline finds files by them."""
        if sha in self.by_hash:
            return "ok"
        return "changed" if nfc(Path(rel).as_posix()) in self.by_name else "new"

    def missing(self, results: dict[str, tuple[str, str]]) -> list[str]:
        """Hashes of catalog films that are not in the folder at all. A file with a film's name that is damaged,
        unreadable or failed the check is already counted under its own status and is not counted as missing:
        otherwise one film would show up twice."""
        found = {sha for _, sha in results.values() if sha}
        named = {self.by_name.get(nfc(Path(r).as_posix())) for r, (s, _) in results.items()
                 if s in ("changed", "unreadable", "bad")}
        return [h for h in self.by_hash if h not in found and h not in named]


def list_files(root: Path, skip: tuple[Path, ...] = ()) -> dict[str, int]:
    """Files in the folder: path relative to it -> size. Hidden folders, folders with @ or # in front, macOS
    housekeeping files, links and partial copies are skipped, and so are the folders in skip (the data folder, if
    it is inside the films folder: proxies and thumbnails aren't films)."""
    out: dict[str, int] = {}
    skipped = {os.path.realpath(p) for p in skip}
    for dirpath, dirnames, names in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith((".", "@", "#"))
                             and os.path.realpath(Path(dirpath) / d) not in skipped)
        for name in sorted(names):
            if skip_name(name) or (name.startswith(".") and name.endswith(".part")):
                continue
            p = Path(dirpath) / name
            if p.is_symlink() or not p.is_file():
                continue
            out[str(p.relative_to(root))] = p.stat().st_size
    return out


def config():
    return load_settings()


def check_films_dir(path: Path) -> None:
    require_disk(path)
    if not path.is_dir():
        raise Stop(f"Films folder not found: {path}. If the films are on the films drive, connect it. "
                   "Otherwise check films_dir in settings.local.toml.")


def require_data(cfg) -> None:
    """The data folder exists: a typo in data_dir doesn't create a new one."""
    require_folder(cfg.data_dir, "data folder")
    if not cfg.data_dir.is_dir():
        raise Stop(f"Data folder {cfg.data_dir} not found. If data_dir in settings.local.toml has a typo, fix it. "
                   "For a new library, create that folder or run uv run python -m tools.models, which creates it.")


def report_path(cfg, name: str) -> Path:
    """A name of its own for each run: two runs in the same second don't overwrite each other's report."""
    d = cfg.data_dir / "reports"
    d.mkdir(parents=True, exist_ok=True)
    stem = f"{name}-{datetime.now():%Y-%m-%d-%H%M%S}"
    p, n = d / f"{stem}.md", 1
    while p.exists():
        n += 1
        p = d / f"{stem}_{n}.md"         # "_" sorts after ".": the repeat comes after the first one
    p.touch()
    return p


LABEL = {"ok": "matches the catalog", "changed": "DOESN'T MATCH the catalog (a different file with this name)",
         "new": "not in the catalog",
         "bad": "COPY FAILED the check against the original",
         "missing": "in the catalog, missing from the folder", "unreadable": "COULDN'T BE READ"}


# --- copy ----------------------------------------------------------------------------

COPY_STATE = "Finished films are checked and saved."
COPY_RESUME = ": it continues where it stopped"


def settings_target() -> Path:
    """Where --write-settings writes films_dir: settings.local.toml next to the settings file in use (SHOTS_SETTINGS,
    or settings.toml of the project). A settings file with another name reads no local file (server/config.py), so
    the line goes into that file itself."""
    from server.config import local_path, settings_path

    path = settings_path()
    return local_path(path) or path


@on_disk_error("The copy", COPY_STATE, COPY_RESUME)
def copy(dest: Path, dry_run: bool = False, write_settings: bool = False, local: Path | None = None,
         yes: bool = False, answer: str | None = None, out=print, cfg=None) -> int:
    from server.sources import record

    cfg = cfg or config()
    src_root = cfg.films_dir
    check_films_dir(src_root)
    require_data(cfg)
    dest = Path(dest).expanduser().absolute()
    require_disk(dest)
    require_folder(dest, "films")
    if os.path.realpath(dest) == os.path.realpath(src_root):
        # The same command run again after --write-settings: the films are already here.
        out(f"The films folder in the settings is already {dest}: the films are there. To check them against the "
            "catalog: uv run python -m tools.films check")
        return 0
    if inside(dest, src_root) or inside(src_root, dest):
        raise Stop(f"The destination {dest} overlaps the films folder {src_root}. "
                   "Choose a folder on the films drive, for example /Volumes/FILMS/films.")
    if inside(dest, cfg.data_dir):
        raise Stop(f"The destination {dest} is inside the data folder {cfg.data_dir}. "
                   "Choose a folder on the films drive.")
    catalog = Catalog.read(cfg.films_csv)
    files = list_files(src_root, skip=(cfg.data_dir,))
    if not files:
        raise Stop(f"The films folder {src_root} has no files. Check films_dir in settings.local.toml.")

    jpath = cfg.data_dir / JOURNAL
    journal = read_json(jpath)
    done: dict = journal.get(str(dest), {}) if isinstance(journal.get(str(dest)), dict) else {}

    def verified(rel: str) -> bool:
        rec, p = done.get(rel), dest / rel
        if not isinstance(rec, dict) or rec.get("damaged") or not p.is_file():
            return False
        st = p.stat()
        return st.st_size == rec.get("size") == files[rel] and st.st_mtime_ns == rec.get("mtime_ns")

    todo = [r for r in files if not verified(r)]
    need = sum(files[r] for r in todo) - sum((dest / r).stat().st_size for r in todo if (dest / r).is_file())
    kind = disk_kind(dest)
    total = sum(files[r] for r in todo)
    free = free_bytes(dest)
    out(f"Films: {files_word(len(files))}, {gb(sum(files.values()))} in {src_root}.")
    if len(todo) < len(files):
        out(f"Already on the drive and checked: {len(files) - len(todo)}. Left: {files_word(len(todo))}, "
            f"{gb(total)}.")
    if todo:
        out(f"Destination: {dest}{kind_label(kind)}, {gb(free)} free. "
            f"Copying and checking will take {duration(estimate(total, len(todo), kind))}.")
    # Files with the same names that this command didn't put there are not replaced without asking.
    # This command's own copies that changed on the drive after the check are also replaced only after "yes",
    # but the message names them separately.
    on_drive = [r for r in todo if (dest / r).is_file()]
    # Written by this command but not checked yet (stopped during the check): its own file, no question needed;
    # it is compared with the film and copied again if different.
    unchecked = [r for r in on_drive if isinstance(done.get(r), dict) and done[r].get("pending")]
    foreign = [r for r in on_drive if r not in unchecked]
    own = [r for r in foreign if r in done]
    strangers = [r for r in foreign if r not in done]
    if unchecked:
        out(f"Copied before the last stop but not checked yet: {files_word(len(unchecked))} ("
            + ", ".join(unchecked[:3]) + (" and more" if len(unchecked) > 3 else "") + "). Checked now, copied again "
            "if different.")
    if own:
        out(f"Changed on the drive since this command copied and checked {'it' if len(own) == 1 else 'them'}: "
            f"{files_word(len(own))} (" + ", ".join(own[:3]) + (" and more" if len(own) > 3 else "") + ").")
    if strangers:
        out(f"Already in {dest} under the same names, not copied by this command: {files_word(len(strangers))} ("
            + ", ".join(strangers[:3]) + (" and more" if len(strangers) > 3 else "") + ").")
    if foreign:
        other = [r for r in foreign if (dest / r).stat().st_size != files[r]]
        if other:
            out(f"  {files_word(len(other))} {'differs' if len(other) == 1 else 'differ'} in size from the films: "
                f"{'it' if len(other) == 1 else 'they'} will be replaced.")
        if len(other) < len(foreign):
            k = len(foreign) - len(other)
            out(f"  {files_word(k)} {'has' if k == 1 else 'have'} the same size: read and compared with the film, "
                "replaced only if the content differs.")
    if todo and need + RESERVE > free:
        raise Stop(f"Not enough space on the disk: {gb(need)} needed plus {gb(RESERVE)} spare, {gb(free)} free. "
                   "Free up space or choose another drive.")
    if dry_run:
        out("Dry run: nothing copied." + (" A real run will ask before replacing files." if foreign else ""))
        return 0
    if foreign and not yes and not ask(f"Replace files in {dest} that differ from the films? Type yes: ", answer,
                                       out):
        out("Canceled. Nothing copied." + (f" Move those files out of {dest} or choose another folder."
                                           if strangers else "") + " To confirm without the question, add --yes.")
        return 1

    # The destination folder is created at once: otherwise an unreadable first film would look like a lost drive.
    dest.mkdir(parents=True, exist_ok=True)
    for rel in todo:            # own partial copies from the last stop; other .part files are left alone
        part_path(dest / rel).unlink(missing_ok=True)
    t0 = time.monotonic()
    prog = Progress("Copying and checking", 2 * total, len(todo), passes=2)
    # Checked earlier: the catalog verdict is worked out again from the recorded checksum, so a file with a name
    # from the catalog and other content doesn't become "matches the catalog" on a repeat run either.
    results: dict[str, tuple[str, str]] = {r: (catalog.verdict(r, done[r]["sha256"]), done[r]["sha256"])
                                           for r in files if r not in todo}
    try:
        for rel in todo:
            src, dst = src_root / rel, dest / rel
            done[rel] = {"pending": True}       # own copy, not checked yet: a repeat after a stop won't ask about it
            journal[str(dest)] = done
            write_json(jpath, journal)
            status, sha, err = _copy_one(src, dst, catalog, rel, prog)
            if status == "unreadable":    # the drive is gone: every further file would be "unreadable"
                require_disk(dest)
                if not dest.is_dir():
                    raise Stop(f"{dest} is gone: the drive may have been disconnected, or the folder was moved or "
                               f"deleted. {COPY_STATE} Connect the drive, then run the same command again"
                               f"{COPY_RESUME}.")
                require_disk(src_root)
                if not src_root.is_dir():
                    raise Stop(f"The films folder {src_root} is gone: the drive may have been disconnected. "
                               f"{COPY_STATE} Connect it, then run the same command again{COPY_RESUME}.")
                prog.note(f"Couldn't copy {rel}: {err}.")   # no raw error line before the clear one
            results[rel] = (status, sha)
            if status in ("ok", "changed", "new"):
                st = dst.stat()
                done[rel] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": sha}
            else:
                done.pop(rel, None)
            journal[str(dest)] = done
            write_json(jpath, journal)
            prog.file_done()
    except KeyboardInterrupt:
        prog.close()
        part_path(dest / rel).unlink(missing_ok=True)
        out("Stopped. Finished files are checked and saved. Run the same command again to continue.")
        return 130
    except (OSError, Stop) as e:
        prog.close()
        try:
            part_path(dest / rel).unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(e, Stop):
            raise
        raise disk_error(e, "The copy", COPY_STATE, COPY_RESUME) from None
    prog.close()
    good = {r: sha for r, (s, sha) in results.items() if s in ("ok", "changed", "new")}
    if good:
        # Names are recorded as the drive returns them: Mac OS Extended stores Cyrillic in another Unicode
        # normalization, and the server compares the records with what it sees in the folder.
        real = {nfc(k): k for k in list_files(dest)}
        record(dest, cfg.data_dir / "source-hashes.json", {real.get(nfc(r), r): sha for r, sha in good.items()})

    missing = catalog.missing(results)
    rpath = report_path(cfg, "films-copy")
    _write_report(rpath, f"Copy of the films to {dest}", src_root, results, files, catalog, missing,
                  time.monotonic() - t0)
    bad = [r for r, (s, _) in results.items() if s == "bad"]
    unread = [r for r, (s, _) in results.items() if s == "unreadable"]
    changed = [r for r, (s, _) in results.items() if s == "changed"]
    ok_cat = sum(1 for s, _ in results.values() if s == "ok")
    line = (f"Copy: {ok_cat} of {len(catalog.by_hash)} catalog films are on the drive and match"
            + (f", files not in the catalog: {sum(1 for s, _ in results.values() if s == 'new')}"
               if any(s == "new" for s, _ in results.values()) else "")
            + (f", failed the check: {len(bad)}" if bad else "")
            + (f", couldn't be read: {len(unread)}" if unread else "")
            + (f", differ from the catalog: {len(changed)}" if changed else "")
            + (f", missing from the folder: {len(missing)}" if missing else "")
            + f". Report: {rpath}")
    out(line)
    if unread:
        out(f"Couldn't read {files_word(len(unread))} in {src_root} ({', '.join(unread[:3])}"
            + (" and more" if len(unread) > 3 else "") + "): the reason is above and in the report. Check those "
            "files and run the command again.")
    if bad:
        out("Copies that failed the check were removed. Run the command again to copy them anew. "
            "If they fail again, the drive may be faulty.")
    if bad or unread:
        return 1
    local = local or settings_target()
    if write_settings:
        set_local("films_dir", str(dest), local)
        out(f"Wrote films_dir = \"{dest}\" to {local}. Quit Shot Library and open it "
            "again.")
    else:
        out(f"Next: add the line  films_dir = \"{dest}\"  to {local} (or run the command again with "
            "--write-settings), then quit Shot Library and open it again.")
    out("To test downloading shots, open any shot and click Download shot. The originals on the Mac are untouched: "
        "delete them yourself once everything works from the drive.")
    return 0


def _copy_one(src: Path, dst: Path, catalog: Catalog, rel: str, prog: Progress) -> tuple[str, str, str]:
    """Copies one file and checks it; on a mismatch, one more try. Returns (status, sha256 of the original,
    reason for failure). An unreadable file is "unreadable"; no space on the drive or a read-only drive raises
    further up: there is no point copying the rest."""
    try:
        size = src.stat().st_size
        if dst.is_file() and dst.stat().st_size == size:
            # The file is already on the drive (copied in Finder, for example): compare it instead of copying.
            want = hash_file(src)
            if hash_file(dst, prog) == want:
                prog.add(size)
                return catalog.verdict(rel, want), want, ""
            prog.add(-size)
        for attempt in range(2):
            want = write_copy(src, dst, prog)
            if hash_file(dst, prog) == want:
                return catalog.verdict(rel, want), want, ""
            if attempt == 0:
                prog.add(-2 * size)
        dst.unlink(missing_ok=True)
        return "bad", want, ""
    except OSError as e:
        try:
            part_path(dst).unlink(missing_ok=True)
        except OSError:
            pass
        if e.errno in (errno.ENOSPC, errno.EROFS):
            raise
        return "unreadable", "", str(e.strerror or e)


def _write_report(path: Path, title: str, src_root: Path, results: dict, files: dict, catalog: Catalog,
                  missing: list[str], seconds: float) -> None:
    lines = [f"# {title}", "", f"{datetime.now():%Y-%m-%d %H:%M}, from: {src_root}, "
             f"{files_word(len(files))}, {gb(sum(files.values()))}, took {duration(seconds)}.", "",
             "| File | Size | Result | sha256 |", "|---|---|---|---|"]
    for rel in sorted(results):
        s, sha = results[rel]
        lines.append(f"| {rel} | {gb(files.get(rel, 0))} | {LABEL[s]} | {sha[:16]} |")
    for h in missing:
        lines.append(f"| {catalog.by_hash[h]} | | {LABEL['missing']} | {h[:16]} |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --- check ---------------------------------------------------------------------------

@on_disk_error("The check", "", "")
def check(folder: Path | None = None, out=print, cfg=None) -> int:
    from server.sources import record

    cfg = cfg or config()
    folder = Path(folder).expanduser().absolute() if folder else cfg.films_dir
    check_films_dir(folder)
    require_data(cfg)
    catalog = Catalog.read(cfg.films_csv)
    files = list_files(folder, skip=(cfg.data_dir,))
    total = sum(files.values())
    out(f"Checking {folder}: {files_word(len(files))}, {gb(total)}. Reading will take "
        f"{duration(estimate(total, len(files), disk_kind(folder), passes=1))}.")
    t0 = time.monotonic()
    prog = Progress("Checking", total, len(files))
    results: dict[str, tuple[str, str]] = {}
    try:
        for rel in files:
            try:
                sha = hash_file(folder / rel, prog)
                results[rel] = (catalog.verdict(rel, sha), sha)
            except OSError as e:
                require_disk(folder)
                prog.note(f"Couldn't read {rel}: {e.strerror or e}.")
                results[rel] = ("unreadable", "")
            prog.file_done()
    except KeyboardInterrupt:
        prog.close()
        out("Stopped. Nothing changed.")
        return 130
    prog.close()
    good = {r: sha for r, (s, sha) in results.items() if s != "unreadable"}
    # The copy log of this folder: mismatches are marked (copy will copy them again and call the file its own
    # changed copy, not a foreign file).
    jpath = cfg.data_dir / JOURNAL
    journal = read_json(jpath)
    if isinstance(journal.get(str(folder)), dict):
        done = journal[str(folder)]
        for rel, (s, sha) in results.items():
            rec = done.get(rel)
            if isinstance(rec, dict) and rec.get("sha256") != sha:
                rec["damaged"] = True
        write_json(jpath, journal)
    if folder == cfg.films_dir.absolute() and good:
        record(folder, cfg.data_dir / "source-hashes.json", good)
    missing = catalog.missing(results)
    rpath = report_path(cfg, "films-check")
    _write_report(rpath, f"Check of {folder} against the catalog", folder, results, files, catalog, missing,
                  time.monotonic() - t0)
    ok = sum(1 for s, _ in results.values() if s == "ok")
    changed = sum(1 for s, _ in results.values() if s == "changed")
    new = sum(1 for s, _ in results.values() if s == "new")
    unread = sum(1 for s, _ in results.values() if s == "unreadable")
    if ok == len(catalog.by_hash) and not changed and not unread:
        line = f"Check: all {ok} catalog films are in place and match"
    else:
        line = f"Check: {ok} of {len(catalog.by_hash)} catalog films are in place and match"
    line += ((f", differ from the catalog: {changed}" if changed else "")
             + (f", missing from the folder: {len(missing)}" if missing else "")
             + (f", couldn't be read: {unread}" if unread else "")
             + (f", files not in the catalog: {new}" if new else "") + f". Report: {rpath}")
    out(line)
    return 0 if not (changed or missing or unread) else 1


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m tools.films", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("copy", help="copy the films to a folder on the films drive and check them")
    c.add_argument("dest", type=Path, help="folder on the films drive, for example /Volumes/FILMS/films")
    c.add_argument("--dry-run", action="store_true", help="show the plan and time estimate, copy nothing")
    c.add_argument("--write-settings", action="store_true",
                   help="after a good copy, write films_dir to settings.local.toml (next to the SHOTS_SETTINGS "
                        "file, if it is set)")
    c.add_argument("--yes", action="store_true",
                   help="don't ask before replacing files with the same names in the destination")
    k = sub.add_parser("check", help="check that the folder matches the films.csv catalog")
    k.add_argument("folder", type=Path, nargs="?", help="folder to check (default: films_dir from the settings)")
    a = p.parse_args(argv)
    try:
        if a.command == "copy":
            code = copy(a.dest, a.dry_run, a.write_settings, yes=a.yes)
        else:
            code = check(a.folder)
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
