"""Processing pipeline. Run: uv run python -m pipeline <command>.

  prepare  check the films and make proxies (step 1)
  cut      cut into shots, thumbnails, report and contact sheets (step 2)
  subs     burned-in subtitles and watermarks: text recognition on proxy frames (before embed);
           --no-scan only maps text already recognized onto the current shots (after a new cut)
  embed    SigLIP 2 frame vectors on a time grid (step 3), finished films are skipped
  index    build the search index from frame vectors of all films in films.csv, replaces the index folder
           of the selected model as a whole (data/index/ for Base, data/index-so400m/ for So400m);
           with --only it refuses unless --partial-index is given
  recheck  second check of the cut using vectors: what to split and what to join (database unchanged)
  recut    applies the splits and joins to the shots, adds thumbnails (after embed, before index)
  all      full run: prepare, cut, subs, embed, recut, index; an interrupted run resumes with the same command,
           --until STEP stops after that step (for example, --until cut); --only limits the steps before
           index, the index is always built from all films
  catalog  adds newly downloaded files from the films folder to films.csv as drafts
  speech   optional: what is said in the films and when (whisper.cpp on this Mac), into data/speech/; finished
           films are skipped, a stopped film continues; needs brew install whisper-cpp and
           uv run python -m tools.models speech; not part of all
  captions optional: one short line a shot about what happens in it, made on this Mac by a vision-language model,
           into data/captions/; finished films are skipped, a stopped film continues with its next shot; needs
           uv run python -m tools.models captions; not part of all
"""

from __future__ import annotations

import argparse
import os
import shutil
from contextlib import nullcontext
from pathlib import Path

from .config import (PROJECT_ROOT, SETTINGS_ERRORS, check_values, disk_full, full_message, load_config,
                     settings_message)
from .films import read_films_csv, select_films


# Commands that need the original films. The rest work with proxies and vectors in data/.
NEEDS_FILMS = {"prepare", "catalog", "all", "speech"}
# Commands that start ffmpeg or ffprobe.
NEEDS_FFMPEG = {"prepare", "cut", "all", "speech"}
# Steps that write into data/: only one at a time (runall.hold_lock). all holds the same lock itself, speech and
# captions write into folders of their own and hold locks of their own, catalog guards films.csv.
LOCKED = {"prepare", "cut", "subs", "embed", "index", "recheck", "recut"}


def unavailable(cfg, command: str) -> str | None:
    """Why the command can't run: the films folder is missing (drive not connected or a mistake in films_dir) or
    macOS won't let us read it. Without macOS permission the folder is visible (stat) but its listing and files are
    not: without this check the command would fail with a traceback on the first read."""
    from server.config import films_folder_problem
    from server.sources import folder_access

    if command not in NEEDS_FILMS:
        return None
    films = cfg.films_dir
    if folder_access(films) == "no_access":
        if Path(os.path.abspath(films)).parts[1:2] == ("Volumes",):
            # macOS grants access to an external drive to the app the command is run from.
            return (f"macOS doesn't let this app read the films folder {films}. The {command} command needs the "
                    "original films. Open System Settings → Privacy & Security → Files & Folders, find the app you "
                    "run the command from (Terminal, or Claude if Claude runs it) and turn on Removable Volumes "
                    "(Network Volumes for a network share). Then run the command again.")
        home = Path.home()
        for folder, setting in (("Desktop", "Desktop Folder"), ("Documents", "Documents Folder"),
                                ("Downloads", "Downloads Folder")):
            if Path(os.path.abspath(films)).is_relative_to(home / folder):
                # macOS guards these folders for each app: file permissions in Finder don't change that.
                return (f"No permission to read the films folder {films}. The {command} command needs the original "
                        f"films. macOS guards the {folder} folder for each app: open System Settings → Privacy & "
                        "Security → Files & Folders, find the app you run the command from (Terminal, or Claude if "
                        f"Claude runs it) and turn on {setting}. Then run the command again.")
        return (f"No permission to read the films folder {films}. The {command} command needs the original films. "
                "Check the folder's permissions in Finder (File > Get Info) and run the command again.")
    problem = films_folder_problem(films)
    if problem:
        what, todo = problem
        return (f"{what[0].upper()}{what[1:]}. The {command} command needs the original films. "
                f"{todo} and run it again.")
    return None


def missing_programs(command: str) -> str | None:
    """Why the command can't run: ffmpeg or ffprobe isn't there. Otherwise every film would fail with the same error."""
    missing = [p for p in ("ffmpeg", "ffprobe") if command in NEEDS_FFMPEG and shutil.which(p) is None]
    if not missing:
        return None
    return (f"The command didn't run: no {' or '.join(missing)} found. Install ffmpeg (ffprobe comes with it): "
            "brew install ffmpeg. Then run the command again.")


def check_sections(cfg) -> None:
    """Checks [detector], [recut] and [repair] once, before any work: a typo in a key or a value of the wrong type
    would otherwise fail every film of the step that reads it, hours into a run. Raises ValueError naming the section
    and the key."""
    from .detect import DetectorParams
    from .recheck import RecheckParams
    from .repair import RepairParams

    for name, table, known in (("detector", cfg.detector, DetectorParams), ("recut", cfg.recut, RecheckParams),
                               ("repair", cfg.repair, RepairParams)):
        if not isinstance(table, dict):
            raise ValueError(f"[{name}] must be a section with keys")
        table = dict(table)
        films = table.pop("films", None) or {} if known is not RepairParams else {}
        if not isinstance(films, dict):
            raise ValueError(f"[{name}.films] must hold sections named by the start of a film's hash")
        check_values(name, table, known)
        known(**table)                  # the limits a section has of its own (detect.DetectorParams)
        for prefix, over in films.items():
            where = f'{name}.films."{prefix}"'
            if not isinstance(over, dict):
                raise ValueError(f"[{where}] must be a section with keys")
            check_values(where, over, known)
            known(**{**table, **over})


def check_rules(cfg) -> None:
    """Checks [attrs], [dialog] and [defect] before any work: they are read by index, the last step of a run. The
    descriptions aren't encoded here, so it takes no model. Raises ValueError naming the section."""
    import numpy as np

    from .attrs import attrs_from_settings, learned_for_other_model
    from .defect import load_model
    from .dialog import rule_from_settings

    def encode(texts):
        return np.zeros((len(texts), 1), np.float32)

    checks = [("defect", cfg.defect, lambda table: load_model(cfg)),
              ("dialog", cfg.dialog, lambda table: rule_from_settings(table, encode, PROJECT_ROOT))]
    if not isinstance(cfg.attrs, dict):
        raise ValueError("[attrs] must be a section with keys")
    checks += [(f"attrs.{key}", table, lambda table, key=key: attrs_from_settings({key: table}, encode, PROJECT_ROOT))
               for key, table in cfg.attrs.items()]
    for name, table, read in checks:
        if not isinstance(table, dict):
            raise ValueError(f"[{name}] must be a section with keys")
        try:
            read(table)
        except KeyError as e:
            raise ValueError(f"[{name}]: there is no {e.args[0]}") from None
        except Exception as e:  # noqa: BLE001 — a missing or damaged rule file, a value of the wrong type
            raise ValueError(str(e) if f"[{name}]" in str(e) else f"[{name}]: {e}") from None
    # A learned file of the other model would fail every film at the index, hours into a run.
    problem = learned_for_other_model(cfg, rule_from_settings(cfg.dialog, encode, PROJECT_ROOT),
                                      attrs_from_settings(cfg.attrs, encode, PROJECT_ROOT))
    if problem:
        raise ValueError(problem)


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m pipeline", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["prepare", "cut", "subs", "embed", "index", "recheck", "recut", "all",
                                            "catalog", "speech", "captions"])
    parser.add_argument("--only", nargs="+", metavar="HASH",
                        help="only these films: start of the hash from films.csv")
    parser.add_argument("--settings", type=Path, help="another settings file instead of settings.toml")
    parser.add_argument("--until", choices=["prepare", "cut", "subs", "embed", "recut", "index"],
                        help="for all: the last step of the run")
    parser.add_argument("--partial-index", action="store_true",
                        help="for index with --only: build the index from these films alone, the rest of the "
                             "library drops out of search until the next full index")
    parser.add_argument("--no-scan", action="store_true",
                        help="for subs: skip recognition, only map the text already in data/text/ onto the shots")
    args = parser.parse_args()

    try:
        cfg = load_config(args.settings)
    except SETTINGS_ERRORS as e:          # one line instead of a Python traceback
        raise SystemExit(settings_message(e, args.settings)) from None
    if args.command != "catalog":
        # The data folder must exist, as for the service: a typo in data_dir would otherwise start a new, empty
        # library elsewhere. Its subfolders are created as needed.
        from server.config import data_folder_problem

        problem = data_folder_problem(cfg.data_dir, "the pipeline", args.settings)
        if problem:
            raise SystemExit(f"The command didn't run: {problem}")
        try:
            check_sections(cfg)
            if args.command in ("all", "index"):
                check_rules(cfg)
        except (ValueError, TypeError) as e:
            raise SystemExit(settings_message(e, args.settings)) from None
    stop = missing_programs(args.command) or unavailable(cfg, args.command)
    if stop:
        raise SystemExit(stop)
    try:
        failed = run_command(cfg, args)
    except Exception as e:
        if not disk_full(e):
            raise
        raise SystemExit(full_message(cfg.films_csv.parent if args.command == "catalog" else cfg.data_dir)) from None
    if failed:
        raise SystemExit(1)


def run_command(cfg, args) -> bool:
    """Runs the command. True if some of the films failed: the exit code is then 1."""
    if args.command == "catalog":
        from .catalog import run
        # A file that couldn't be read is left out of films.csv: a script that checks the exit code must not go
        # on as if the catalog were complete.
        # The data folder holds proxies and cut shots: if it sits inside the films folder, they aren't films.
        return bool(run(cfg.films_dir, cfg.films_csv, skip=(cfg.data_dir,)).unreadable)
    catalog = read_films_csv(cfg.films_csv)
    entries = select_films(catalog, args.only)
    if args.command == "index" and args.only and not args.partial_index:
        raise SystemExit(
            f"The index wasn't changed. The index is replaced as a whole, so building it with --only would leave "
            f"only {len(entries)} of {len(catalog)} films in search. To add new films to the index, run "
            "uv run python -m pipeline index without --only: it takes the finished films and skips the rest. "
            "If you really want an index of these films alone, add --partial-index.")
    from .runall import hold_lock, missing_models, models_message

    if args.command in ("embed", "index"):      # all checks the models of its steps itself, recut says it when it loads
        missing = missing_models(cfg, (args.command,))
        if missing:
            raise SystemExit(models_message(cfg, missing))
    with hold_lock(cfg) if args.command in LOCKED else nullcontext():
        return run_step(cfg, args, entries, catalog)


def run_step(cfg, args, entries, catalog) -> bool:
    if args.command == "all":
        from .runall import run
        return bool(run(cfg, entries, until=args.until, catalog=catalog))
    if args.command == "prepare":
        from .prepare import run
        return any(r.status == "error" for r in run(cfg, entries))
    if args.command == "cut":
        from .cut import run
        return any(r.status == "error" for r in run(cfg, entries))
    if args.command == "subs":
        from .subs import run
        return bool(run(cfg, entries, scan_frames=not args.no_scan))
    if args.command == "embed":
        from .embed import run
        return any("error" in statuses for statuses in run(cfg, entries).values())
    if args.command == "index":
        from .index import run
        return bool(run(cfg, entries))
    if args.command == "speech":
        from .speech import run
        return bool(run(cfg, entries))
    if args.command == "captions":
        from .captions import run
        return bool(run(cfg, entries))
    from .recut import run
    return bool(run(cfg, entries, apply=args.command == "recut").get("errors"))


if __name__ == "__main__":
    main()
