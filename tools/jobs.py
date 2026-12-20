"""The long jobs of the Settings tab, each in a process of its own that the service starts (server/setup.py).

  python -m tools.jobs models     download the search models (tools.models)
  python -m tools.jobs films      add the new films to the list and process them (pipeline catalog, pipeline all)
  python -m tools.jobs speech     install what speech recognition needs and recognize the films (pipeline speech)
  python -m tools.jobs captions   install the model for shot descriptions and describe the shots (pipeline captions)

A job runs the same commands as in GUIDE.md, one after another, so it can be stopped at any moment and started again:
finished work is skipped. How it goes is in job.json of the data folder, which the page shows; the output of the
commands is in data/logs/job-<name>-<time>.log. The Mac doesn't fall asleep while a job runs (caffeinate), and the
pipeline runs under its memory guard (pipeline.guard). The job doesn't touch the service: the service sees that the job
is done and starts itself again when the new results need it.
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
import traceback
from contextlib import closing
from datetime import datetime
from pathlib import Path

from .common import KEEP_LOGS, PROJECT, Stop, command_of, gb, load_settings, read_json, write_json
from .launcher import server_env

NAMES = ("models", "films", "speech", "captions")
CAFFEINATE = "/usr/bin/caffeinate"
POLL = 1.0                 # seconds between looks at the running command
STARTING = 20              # seconds a job has to write its process number
KILL_AFTER = 45            # seconds a stopped command has: the memory guard alone takes up to 30 to stop the pipeline
STOP_WAIT = 15             # seconds launcher stop waits for a job before it goes on
GUARD_FREE_GB = 30         # pipeline.guard doesn't start with less free space

# What the steps of pipeline all are called on the page (pipeline/runall.py, STEPS).
STEP_NAMES = {"prepare": "making proxies", "cut": "finding the cuts", "subs": "looking for subtitles",
              "embed": "reading the pictures", "recut": "checking the cuts", "index": "building the search index"}
STEP_LINE = re.compile(r"step (\d)/(\d) (\w+)(?:: film (\d+)/(\d+))?")
DONE_LINE = re.compile(r"done in .*?, (\d+) films?, steps up to \w+, (\d+) errors?(?:: ([^;]*))?")   # 1 film, 1 error
HELD = "on hold, looks like the same film: "          # a line of the catalog, like "same hash: "
LEFT_OUT_SHOWN = 3         # videos named in the result of processing that the catalog put aside
AGAIN = re.compile(r"\b(R|r)un (?:the same|this|the) command again\b")


# --- the record --------------------------------------------------------------------------------------

def record_path(data: Path) -> Path:
    return data / "job.json"


def _alive(rec: dict) -> bool:
    pid = rec.get("pid")
    if not isinstance(pid, int):
        at = rec.get("at")
        return isinstance(at, (int, float)) and time.time() - at < STARTING
    return "tools.jobs" in command_of(pid)         # not just any process that got the same number later


def running(data: Path) -> dict | None:
    """The record of the job that works now, or None."""
    rec = read_json(record_path(data))
    return rec if rec.get("state") == "running" and _alive(rec) else None


def last(data: Path) -> dict | None:
    """The record of the job that works now or worked last. A running one whose process is gone (the Mac was turned off
    in the middle) counts as stopped, or as failed when the process never wrote its pid."""
    rec = read_json(record_path(data))
    if rec.get("job") not in NAMES or rec.get("state") not in ("running", "done", "failed", "stopped"):
        return None
    if rec["state"] == "running" and not _alive(rec):
        started = isinstance(rec.get("pid"), int)
        rec |= {"state": "stopped", "text": KEPT} if started else {"state": "failed", "text": NOT_STARTED}
    return rec


def stop(data: Path, wait: bool = False) -> bool:
    """Asks the running job to stop; False when there is none. wait: gives it STOP_WAIT seconds to do so."""
    rec = running(data)
    pid = rec.get("pid") if rec else None
    if not isinstance(pid, int):
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    t0 = time.monotonic()
    while wait and time.monotonic() - t0 < STOP_WAIT and "tools.jobs" in command_of(pid):
        time.sleep(0.25)
    return True


KEPT = "It stopped before the end. Finished work is kept: start it again to go on."
NOT_STARTED = "It didn't start. Start it again. If it still doesn't start, press Check below to see why."


# --- what is there to do -----------------------------------------------------------------------------

def indexed(cfg) -> set[str]:
    """Hashes of the films in the search index."""
    db = cfg.index_dir / "index.db"
    if not db.is_file():
        return set()
    try:
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as con:
            return {r[0] for r in con.execute("SELECT file_hash FROM films")}
    except sqlite3.Error:
        return set()


def count_videos(cfg) -> tuple[int, int]:
    """(videos of the films folder that aren't in search yet, videos that may still be copying: they changed in the
    last 15 minutes, and the catalog takes them later). Only names are read, not the files."""
    from pipeline.catalog import VIDEO_EXTENSIONS, nfc, read_rows, still_downloading, walk
    from pipeline.films import HOLD_PREFIX
    from server.sources import name_problem

    known = {nfc(r["filename"]): r["file_hash"].strip().lower() for r in read_rows(cfg.films_csv)}
    done = indexed(cfg)
    new = copying = 0
    for name, path, names in walk(cfg.films_dir, (cfg.data_dir,)).files:
        if path.name.startswith(".") or path.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        file_hash = known.get(nfc(name))
        if file_hash is not None:
            new += not file_hash.startswith(HOLD_PREFIX) and file_hash not in done
        elif not name_problem(name):
            try:
                waits = still_downloading(path, names)
                # The catalog doesn't take an empty file (a copy that failed), so it isn't new either.
                empty = not waits and path.stat().st_size == 0
            except OSError:
                continue
            copying += bool(waits)
            new += not waits and not empty
    return new, copying


def search_files(cfg) -> list:
    """The files tools.models puts in place for this copy: the weights and the service's own files made from them."""
    from .models import onnx_files, specs_for, weight_files

    return [f for s in specs_for(cfg, False) for f in (*weight_files(cfg.data_dir, s), *onnx_files(cfg.data_dir, s))]


def search_weights(cfg) -> list:
    """The files among them that are downloaded."""
    from .models import specs_for, weight_files

    return [f for s in specs_for(cfg, False) for f in weight_files(cfg.data_dir, s)]


def in_place(files) -> bool:
    """All there with the right size. The checksums were compared when the files were downloaded."""
    return all(f.path.is_file() and f.path.stat().st_size == f.size for f in files)


def downloaded(files) -> int:
    n = 0
    for f in files:
        for p in (f.path, f.part_path):
            try:
                n += min(p.stat().st_size, f.size)
                break
            except OSError:
                continue
    return n


# --- the job -----------------------------------------------------------------------------------------

class Stopped(Exception):
    """The person pressed Stop, or Shot Library was quit."""


class Job:
    def __init__(self, name: str, cfg, popen=subprocess.Popen, poll: float = POLL):
        self.name, self.cfg, self.data, self.popen, self.poll = name, cfg, cfg.data_dir, popen, poll
        self.child: subprocess.Popen | None = None
        self.stopping = False
        self.started = time.time()
        self.step = ""
        logs = self.data / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        self.log = logs / f"job-{name}-{datetime.now():%Y-%m-%d-%H%M%S}.log"
        for old in sorted(logs.glob("job-*.log"), key=lambda p: p.stat().st_mtime)[:-(KEEP_LOGS - 1)]:
            old.unlink(missing_ok=True)

    def write(self, state: str, **k) -> None:
        write_json(record_path(self.data), {"job": self.name, "state": state, "pid": os.getpid(), "at": time.time(),
                                            "started": self.started, **k})

    def note(self, step: str) -> None:
        if step != self.step and not self.stopping:
            self.step = step
            self.write("running", step=step)

    def on_stop(self, *_) -> None:
        """Only a mark: run() passes it on. A handler that did more could cut into a record being written or a command
        being started."""
        self.stopping = True

    def _signal(self, sig: int) -> None:
        if self.child.poll() is None:
            try:
                os.killpg(self.child.pid, sig)
            except (ProcessLookupError, PermissionError):      # macOS says the second one when it has just ended
                pass

    def command(self, *args: str, guard: bool = False) -> list[str]:
        cmd = [sys.executable, "-m", *args]
        if guard:          # the guard writes the command's output into the log itself
            cmd = [sys.executable, "-m", "pipeline.guard", "--with-parent", "--log", str(self.log), "--", *cmd]
        return cmd

    def run(self, cmd: list[str], line=None, tick=None) -> tuple[int, str]:
        """Runs a command with its output in the log. line(text) gets every line of it, tick() comes once a look.
        Returns the exit code and the last line that isn't the guard's; a guard that stopped the command raises Stop
        with the reason."""
        if self.stopping:
            raise Stopped
        guarded = "pipeline.guard" in cmd
        with open(self.log, "a", encoding="utf-8") as out:
            out.write(f"\n$ {' '.join(cmd)}\n")
            out.flush()
            start = out.tell()
            self.child = self.popen(cmd, cwd=str(PROJECT), env=server_env(), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL if guarded else out, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        end, why, asked = "", None, None
        with open(self.log, encoding="utf-8", errors="replace") as f:
            f.seek(start)
            rest = ""
            while True:
                code = self.child.poll()          # first the state, then the output: the last lines aren't missed
                rest += f.read()
                *lines, rest = rest.split("\n")
                for text in filter(None, map(str.strip, lines + ([rest] if code is not None else []))):
                    if text.startswith("[guard]"):
                        why = why or guard_reason(text)
                        continue
                    end = text
                    if line:
                        line(text)
                if code is not None:
                    break
                if tick:
                    tick()
                if self.stopping and asked is None:
                    asked = time.monotonic()
                    self.write("running", step="Stopping…")
                    self._signal(signal.SIGTERM)
                elif asked and time.monotonic() - asked > KILL_AFTER:
                    self._signal(signal.SIGKILL)
                time.sleep(self.poll)
        if self.stopping:
            raise Stopped
        if why:
            raise Stop(why)
        return code, end

    def must(self, cmd: list[str], **k) -> str:
        code, end = self.run(cmd, **k)
        if code:
            raise Stop(end or f"The command stopped with code {code}.")
        return end

    # --- the four jobs ---

    def get_models(self, what: str, files, *args: str) -> None:
        """tools.models with the size downloaded so far."""
        total = sum(f.size for f in files)

        def tick() -> None:
            have = downloaded(files)
            self.note(f"Downloading {what}: {gb(have)} of {gb(total)}" if have < total else
                      f"Checking {what} and preparing the files")

        tick()
        self.must(self.command("tools.models", *args), tick=tick)

    def models(self) -> dict:
        self.get_models("the search models", search_weights(self.cfg))
        return {"text": ""}

    def films(self) -> dict:
        self.note("Looking for new films…")
        added = 0
        left_out: list[str] = []

        def line(text: str) -> None:
            nonlocal added
            if text.startswith("added "):
                added += 1
                self.note(f"Reading new films, {added} so far…")
            elif text.startswith(("same hash: ", HELD)):
                left_out.append(text)

        code, end = self.run(self.command("pipeline", "catalog"), line=line)
        if code and not end.startswith("catalog: "):      # a file that can't be read gives a code too
            raise Stop(end or f"The list of films wasn't made, code {code}.")
        todo = self.new_films()
        parts = left_out_parts(left_out, self.cfg.films_csv)
        if not todo:
            text = "There are no new films to process."
            return {"text": joined(text, parts, self.cfg.films_csv), "base": text, "left_out": parts}
        result: list[str] = []

        def step(text: str) -> None:
            if m := STEP_LINE.search(text):
                k, of, name, i, n = m.groups()
                self.note(f"Step {k} of {of}, {STEP_NAMES.get(name, name)}" + (f": film {i} of {n}" if i else ""))
            elif m := DONE_LINE.search(text):
                result[:] = [m[2], (m[3] or "").strip()]

        code, end = self.run(self.command("pipeline", "all", "--only", *todo, guard=True), line=step)
        if not result:
            raise Stop(f"{end or f'Processing stopped with code {code}.'} Details: {self.log}")
        errors, names = result
        if errors != "0":
            text = (f"Some films weren't processed completely: {names}. Press Process to try them again. "
                    f"Details: {self.log}")
        else:
            n = len(todo)
            text = f"{n} new {'film is' if n == 1 else 'films are'} in the library."
        return {"restart": True, "text": joined(text, parts, self.cfg.films_csv), "base": text, "left_out": parts}

    def new_films(self) -> list[str]:
        """The hashes of the listed films that are in the films folder and not in search yet."""
        from pipeline.films import locate, read_films_csv

        if not self.cfg.films_csv.is_file():
            return []
        done = indexed(self.cfg)
        return [e.file_hash for e in read_films_csv(self.cfg.films_csv)
                if e.file_hash not in done and locate(self.cfg.films_dir, e.filename)]

    def speech(self) -> dict:
        from pipeline import speech

        from .models import speech_file

        if speech.whisper_cli() is None:
            self.note("Installing whisper.cpp, which recognizes the speech…")
            try:
                self.must(["brew", "install", "whisper-cpp"])
            except FileNotFoundError:
                raise Stop("Homebrew isn't installed, and speech recognition needs whisper.cpp from it. Install "
                           "Homebrew from https://brew.sh, then start this again.") from None
        file = speech_file(self.data)
        if not in_place([file]):
            self.get_models("the speech model", [file], "speech")
        return self.over_films("speech", "Listening", speech.speech_dir(self.data))

    def captions(self) -> dict:
        from pipeline import captions

        from .models import File

        if captions.missing(self.data):
            source = self.data / "models" / captions.MODEL.source_dir
            files = [File(n, source / n, s) for n, s in captions.MODEL.source.items()]
            self.get_models("the model for shot descriptions", files, "captions")
        return self.over_films("captions", "Describing the shots", captions.captions_dir(self.data))

    def over_films(self, command: str, what: str, results: Path) -> dict:
        """A pipeline command that writes one file per film into the results folder."""
        from pipeline.films import read_films_csv

        films = indexed(self.cfg) & {e.file_hash for e in read_films_csv(self.cfg.films_csv)}
        if not films:
            return {"text": "There are no films in the library yet. Process them first."}
        before = results_of(results, films)

        def tick() -> None:
            self.note(f"{what}: film {min(results_of(results, films) + 1, len(films))} of {len(films)}")

        tick()
        code, end = self.run(self.command("pipeline", command, "--only", *sorted(films), guard=True), tick=tick)
        if not end.startswith(f"{command}:"):
            raise Stop(f"{end or f'The command stopped with code {code}.'} Details: {self.log}")
        failed = re.search(r"(\d+) failed", end)
        return {"restart": results_of(results, films) > before,
                "text": f"It didn't work for {failed[1]} of {len(films)} films. Details: {self.log}" if failed else ""}

    # --- the run ---

    def work(self) -> int:
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, self.on_stop)
        self.note("Starting…")
        try:
            subprocess.Popen([CAFFEINATE, "-i", "-w", str(os.getpid())])       # it ends together with this process
        except OSError:
            pass
        try:
            done = getattr(self, self.name)()
        except Stopped:
            self.write("stopped", text=KEPT)
            return 1
        except (Stop, SystemExit) as e:
            self.write("failed", text=for_page(str(e)))
            return 1
        except Exception as e:
            with open(self.log, "a", encoding="utf-8") as f:
                traceback.print_exc(file=f)
            self.write("failed", text=f"Something went wrong ({type(e).__name__}: {e}). Details: {self.log}")
            return 1
        self.write("done", **done)
        return 0


def for_page(text: str) -> str:
    """A command's advice for the page, where a button starts it again."""
    return AGAIN.sub(lambda m: f"{'S' if m[1] == 'R' else 's'}tart it again", text)


def with_left_out(text: str, lines: list[str], films_csv: Path) -> str:
    """text with the videos the catalog put aside as a second copy of a film, from its own lines."""
    return joined(text, left_out_parts(lines, films_csv), films_csv)


def left_out_parts(lines: list[str], films_csv: Path) -> list[list[str]]:
    """[name in films.csv, sentence] for each video the catalog put aside as a second copy, from its own lines."""
    from pipeline.films import HOLD_PREFIX

    parts = []
    for line in lines:
        name, _, other = line.split(": ", 1)[1].rpartition(" = ")
        parts.append([name, f"{name} was left out: it " + (
            f"looks like the same film as {other}. If it is a different one, delete {HOLD_PREFIX} in its row of "
            f"{films_csv} and press Process again." if line.startswith(HELD) else f"is the same file as {other}.")])
    return parts


def joined(text: str, parts: list[list[str]], films_csv: Path) -> str:
    said = [sentence for _, sentence in parts[:LEFT_OUT_SHOWN]]
    if len(parts) > LEFT_OUT_SHOWN:
        said.append(f"{len(parts) - LEFT_OUT_SHOWN} more were left out too: their rows of {films_csv} say why.")
    return " ".join([text, *said])


def job_text(rec: dict, films_csv: Path) -> str | None:
    """The text of a job record for the page. A video the films job named as left out whose row in films.csv is no
    longer on hold (the second copy was deleted and the catalog dropped its row, or the person took hold- away) is
    not named any more. Only films.csv is read, not the films folder: the drive may sleep."""
    from pipeline.catalog import nfc, read_rows
    from pipeline.films import HOLD_PREFIX

    text, base, parts = rec.get("text"), rec.get("base"), rec.get("left_out")
    if not (isinstance(base, str) and isinstance(parts, list) and parts):
        return text
    try:
        held = {nfc(r["filename"]) for r in read_rows(films_csv)
                if r["file_hash"].strip().lower().startswith(HOLD_PREFIX)}
    except (OSError, SystemExit):         # films.csv can't be read now: the text as it was written
        return text
    kept = [p for p in parts if isinstance(p, list) and len(p) == 2 and all(isinstance(x, str) for x in p)
            and nfc(p[0]) in held]
    return text if len(kept) == len(parts) else joined(base, kept, films_csv)


def results_of(folder: Path, films) -> int:
    """How many of the films have a result in the folder of pipeline speech or captions: <hash>.json.gz."""
    try:
        return sum(e.name.removesuffix(".json.gz") in films for e in os.scandir(folder))
    except OSError:
        return 0


def guard_reason(text: str) -> str | None:
    """Why pipeline.guard stopped the run or didn't start it, in words for the page."""
    if "free on the disk" in text and ("STOPPED" in text or "not starting" in text):
        return (f"It stopped because less than {GUARD_FREE_GB} GB is free on the drive with the data folder. Free up "
                "space and start it again: finished work is kept.")
    if "STOPPED: process" in text or "STOPPED: swap" in text:
        return ("It stopped because this Mac was running short of memory. Close other programs and start it again: "
                "finished work is kept. If it happens again, see Search model in GUIDE.md about the smaller model.")
    return None


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m tools.jobs", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("job", choices=NAMES)
    # The service's data folder: the page learns there why a job that can't read the settings didn't start.
    p.add_argument("--data", type=Path, help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    try:
        cfg = load_settings()
    except Stop as e:
        print(str(e), file=sys.stderr)
        if args.data:
            try:
                write_json(record_path(args.data), {"job": args.job, "state": "failed", "pid": os.getpid(),
                                                    "at": time.time(), "text": for_page(str(e))})
            except OSError:
                pass                   # the page then says only that it didn't start
        return 1
    return Job(args.job, cfg).work()


if __name__ == "__main__":
    sys.exit(main())
