"""Setup in the Settings tab: the films folder, the data folder, the search models, new films, speech and shot
descriptions.

The two folders are lines of the personal settings file, which the service reads only when it starts, so a new folder
restarts it. The rest are long jobs, one at a time, each in a process of its own (tools/jobs.py): a job outlives the
page and a restart of the service, and when its results are for search the service restarts itself at the end. Nothing
here starts by itself.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import tomllib
import uuid
from pathlib import Path

from tools import jobs, launcher
from tools.common import PROJECT, Stop, free_bytes, gb, set_local, write_json

from . import config
from .library import ApiError
from .program import RESTARTING
from .search import never_processed
from .sources import folder_access

LIBRARY_FOLDER = "Shot Library data"      # made inside the folder the person chooses for the data folder
NEED_GB = jobs.GUARD_FREE_GB + 1          # a job that starts with less would be stopped by pipeline.guard at once
FOLLOW = 2.0                              # seconds between looks at the running job
STOP_WAIT = 2.0                           # seconds Stop waits for a job that has just started to write its pid


class Setup:
    """library: the running library. ask: the system folder window, (prompt, folders to open it at) -> path or None.
    busy: whether a download is running, which a restart would cut short. watching: whether Claude's videos are being
    watched."""

    def __init__(self, library, ask, busy=lambda: False, watching=lambda: False, project: Path = PROJECT,
                 popen=subprocess.Popen, follow: float = FOLLOW):
        self.library, self.ask, self.busy, self.watching = library, ask, busy, watching
        self.data, self.project, self.popen, self.follow_seconds = Path(library.data), project, popen, follow
        self.run = uuid.uuid4().hex          # tells the page that another start of the service is answering
        self.since = time.time()
        self.lock = threading.Lock()
        if jobs.running(self.data):          # the service was started in the middle of a job
            self._follow()

    # --- what the page shows ---

    def info(self) -> dict:
        cfg = self._config()
        lib = self.library
        films = set(lib.by_hash)
        return {
            "run": self.run,
            "restarting": self._restarting() or self._will_restart(),
            "films": self._films(),
            "library": {"folder": str(self.data), "can_change": self._empty(), "films": len(films),
                        "shots": len(lib.index) if films else 0},
            "models": self._models(cfg),
            "speech": self._results("speech", films),
            "captions": self._results("captions", films),
            "job": self._job(cfg),
        }

    def _restarting(self) -> bool:
        """An update or a restart is at work. With a new data folder its record is already there (restart)."""
        return launcher.update_running(self.data) or launcher.update_running(config.data_dir())

    def _will_restart(self) -> bool:
        """A job of this start of the service has new results for search: _wait restarts it as soon as it can."""
        rec = jobs.last(self.data) or {}
        return rec.get("state") == "done" and bool(rec.get("restart")) and (rec.get("at") or 0) > self.since

    def _config(self):
        from pipeline.config import load_config

        return load_config()

    def _films(self) -> dict:
        """The films folder and why it can't be used. The files aren't read: the drive may sleep. chosen: the folder
        was chosen, so a missing one was moved or renamed; a new copy has the films folder of settings.toml, which
        may not be there yet."""
        path = config.films_dir()
        problem = config.films_folder_problem(path)
        offline = config.drive_offline(path) if problem else None
        return {"folder": str(path), "state": "ok" if not problem else "offline" if offline else "missing",
                "drive": offline, "chosen": self._chosen("films_dir")}

    def _chosen(self, key: str) -> bool:
        """The line is in the personal settings file, where _save writes it and where it goes at installation."""
        path = config.settings_path()
        try:
            return key in tomllib.loads((config.local_path(path) or path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False

    def _models(self, cfg) -> dict:
        files = jobs.search_files(cfg)
        return {"ready": jobs.in_place(files), "size": gb(sum(f.size for f in jobs.search_weights(cfg)))}

    def _results(self, what: str, films: set[str]) -> dict:
        """How many films of the library have speech or shot descriptions."""
        return {"films": jobs.results_of(self.data / what, films)}

    def _job(self, cfg) -> dict | None:
        rec = jobs.last(self.data)
        if not rec:
            return None
        return {**{k: rec.get(k) for k in ("job", "state", "step", "at")}, "text": jobs.job_text(rec, cfg.films_csv)}

    def _empty(self) -> bool:
        """Nothing in the data folder would be left behind in another place."""
        return (not self.library.by_hash and never_processed(self.data) and not self.library.user.board_count()
                and not next((self.data / "models").glob("*"), None))

    def videos(self) -> dict:
        """How many new films wait for processing. It reads the listing of the films folder, so the page asks for it
        separately and once."""
        cfg = self._config()
        access = folder_access(cfg.films_dir)
        if access != "ok":
            return {"access": access, "new": 0, "copying": 0}
        try:
            new, copying = jobs.count_videos(cfg)
        except (OSError, SystemExit) as e:          # SystemExit: films.csv can't be read, the text says why
            return {"access": "error", "new": 0, "copying": 0, "text": str(e)}
        return {"access": "ok", "new": new, "copying": copying}

    # --- the folders ---

    def choose_films(self) -> dict:
        self._quiet()
        current = config.films_dir()
        chosen = self.ask("Choose the folder with your films",
                          [str(current), str(Path.home() / "Movies"), str(Path.home())])
        if chosen is None:
            return {"canceled": True}
        folder = Path(os.path.realpath(chosen))
        if folder in (Path("/"), Path("/Volumes"), Path("/Users"), Path(os.path.realpath(Path.home()))):
            raise ApiError(400, "setup_folder_wide", folder=str(folder))
        # The folder in use again changes nothing, wherever it is: settings.toml puts it inside the project as shipped.
        if folder == Path(os.path.realpath(current)):
            return {"same": True}
        data = Path(os.path.realpath(self.data))
        if folder == data or data in folder.parents or self.project in (folder, *folder.parents):
            raise ApiError(400, "setup_folder_library")
        access = folder_access(folder)
        if access != "ok":
            raise ApiError(400, "setup_folder_unreadable" if access == "no_access" else "setup_folder_gone",
                           folder=str(folder))
        self._quiet()                  # the window may have been open for a while
        self._save("films_dir", folder)
        return self.restart()

    def choose_library(self) -> dict:
        """A data folder for a new library, or the data folder of a library made earlier: on another drive, say."""
        self._quiet()
        if not self._empty():
            raise ApiError(409, "setup_library_full")
        chosen = self.ask("Choose where to keep the data folder", [str(self.data.parent), str(Path.home())])
        if chosen is None:
            return {"canceled": True}
        folder = Path(os.path.realpath(chosen))
        if not (folder / "user.db").is_file():
            folder = folder / LIBRARY_FOLDER
        if folder == Path(os.path.realpath(self.data)):
            return {"same": True}
        if self.project in (folder, *folder.parents):
            raise ApiError(400, "setup_library_write", folder=str(folder), why="Shot Library itself is there")
        self._quiet()                  # the window may have been open for a while
        made = not folder.exists()
        try:
            try:
                folder.mkdir(exist_ok=True)
                probe = folder / f".check-{os.getpid()}"
                probe.touch()
                probe.unlink()
            except OSError as e:
                raise ApiError(400, "setup_library_write", folder=str(folder), why=e.strerror or str(e)) from None
            self._save("data_dir", folder)
        except ApiError:
            if made:
                try:
                    folder.rmdir()     # only while it is empty
                except OSError:
                    pass
            raise
        return self.restart()

    def _save(self, key: str, folder: Path) -> None:
        """One line of the personal settings file: the rest of it stays as it is."""
        path = config.settings_path()
        try:
            set_local(key, str(folder), config.local_path(path) or path)
        except (Stop, OSError, ValueError) as e:
            raise ApiError(500, "setup_settings", why=str(e)) from None

    def restart(self) -> dict:
        """Starts the service again in a process of its own, the way Update does (tools.launcher restart). The record
        goes where the new settings keep the data folder."""
        record = launcher.update_record(config.data_dir())
        write_json(record, {"state": "running", "step": RESTARTING, "at": time.time(), "pid": None})
        try:
            self._spawn("tools.launcher", "restart")
        except OSError as e:
            record.unlink(missing_ok=True)
            raise ApiError(500, "setup_restart_failed", why=e.strerror or str(e)) from None
        return {"restarting": True}

    # --- the jobs ---

    def _quiet(self) -> None:
        """Nothing that a restart would cut short."""
        if self._restarting():
            raise ApiError(409, "setup_restarting")
        if jobs.running(self.data):
            raise ApiError(409, "program_job")
        if self.busy():
            raise ApiError(409, "setup_download")

    def start(self, name: str) -> dict:
        with self.lock:
            if self._restarting():
                raise ApiError(409, "setup_restarting")
            if jobs.running(self.data):
                raise ApiError(409, "setup_job_running")
            if name != "models":
                self._can_process(name)
            # The record goes in before the process starts, so the page never takes the previous one for the answer.
            write_json(jobs.record_path(self.data), {"job": name, "state": "running", "step": "Starting…",
                                                     "at": time.time(), "pid": None})
            try:
                self._spawn("tools.jobs", name, "--data", str(self.data))
            except OSError as e:
                jobs.record_path(self.data).unlink(missing_ok=True)
                raise ApiError(500, "setup_failed", why=e.strerror or str(e)) from None
        self._follow()
        return self.info()

    def _can_process(self, name: str) -> None:
        if self.watching():
            raise ApiError(409, "setup_watching")
        if not jobs.in_place(jobs.search_files(self._config())):
            raise ApiError(409, "setup_no_models")
        if name != "films" and not self.library.by_hash:
            raise ApiError(409, "setup_no_videos")
        if name != "captions":                      # descriptions are made from the pictures in the library folder
            problem = config.films_folder_problem(config.films_dir())
            if problem:
                raise ApiError(409, "setup_videos_offline", why=problem[0][:1].upper() + problem[0][1:], fix=problem[1])
        free = free_bytes(self.data) / 2**30
        if free < NEED_GB:
            raise ApiError(507, "setup_disk", need=jobs.GUARD_FREE_GB, free=int(free))

    def stop(self) -> dict:
        deadline = time.monotonic() + STOP_WAIT
        while not jobs.stop(self.data) and jobs.running(self.data) and time.monotonic() < deadline:
            time.sleep(0.1)            # a job that has just started has no pid to stop yet
        return self.info()

    def _spawn(self, *args: str) -> None:
        self.popen([sys.executable, "-m", *args], cwd=str(self.project), env=launcher.server_env(),
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   start_new_session=True)

    def _follow(self) -> None:
        threading.Thread(target=self._wait, name="setup-job", daemon=True).start()

    def _wait(self) -> None:
        """Waits for the job to end. New results are read at the start of the service, so it restarts, after the
        downloads that are running."""
        while jobs.running(self.data):
            time.sleep(self.follow_seconds)
        rec = jobs.last(self.data) or {}
        if rec.get("state") != "done" or not rec.get("restart"):
            return
        while self.busy():
            time.sleep(self.follow_seconds)
        if not self._restarting():
            try:
                self.restart()
            except ApiError:
                pass          # the page keeps saying that the search index is newer than the running service
