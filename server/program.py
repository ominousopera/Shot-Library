"""The Settings tab: updating Shot Library, checking the setup and turning the service off.

An update stops this very service, so it runs in a process of its own (tools.launcher update --record) and leaves what
it did in update.json of the data folder: the page reads it once the service is back. Turning off leaves a mark for the
Shot Library program, which quits when it sees it, and stops the service the way Stop does: with SIGTERM to itself.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

from tools import jobs, launcher
from tools.common import PROJECT, read_json, write_json

from .library import ApiError
from .news import News

OFF_DELAY = 0.4        # the answer to the page leaves before the service stops
# The step of a restart from the Settings tab (server/setup.py, tools.launcher restart), which keeps its record in
# update.json as an update does. No step of an update has these words.
RESTARTING = "Restarting Shot Library…"


def version(project: Path = PROJECT) -> str:
    try:
        return str(tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"])
    except (OSError, KeyError, ValueError):
        return ""


class Program:
    """data: the data folder. busy: whether a download is running, a shot file or a collection ZIP is being prepared
    (an update or turning off would cut it short). news: whether a newer
    version is out (server/news.py); without it the page is told nothing about new versions."""

    def __init__(self, data: Path, busy=lambda: False, project: Path = PROJECT, popen=subprocess.Popen,
                 stop=lambda: os.kill(os.getpid(), signal.SIGTERM), check=None,
                 news: News | None = None):
        self.data, self.busy, self.project = data, busy, project
        self.popen, self.stop, self.check_setup, self.news = popen, stop, check, news
        self.version = version(project)        # of the running code: an update changes the file, not this service
        self.lock = threading.Lock()

    def record(self) -> dict | None:
        """What the last update or restart did, for the page. A record whose process is gone is one that broke off."""
        d = read_json(launcher.update_record(self.data))
        if d.get("state") not in ("running", "done", "failed"):
            return None
        if d["state"] == "running" and not launcher.update_running(self.data):
            text = ("The restart stopped before it finished. Quit Shot Library and open it again." if restart(d) else
                    "The update stopped before it finished. Press Update to try again.")
            return {"state": "failed", "text": text, "at": d.get("at")}
        return {k: d.get(k) for k in ("state", "step", "text", "at")}

    def info(self) -> dict:
        # busy: whether turning off would cut a download, a shot file or a collection ZIP short. The page asks first.
        return {"version": self.version, "update": self.record(), "new": self.new(), "busy": bool(self.busy())}

    def new(self) -> dict | None:
        """{version, changes} when a newer version is out."""
        return self.news.latest(self.version) if self.news else None

    def page_open(self) -> str | None:
        """A page of the service is open: the moment to ask GitHub, at most once a day. Returns the newer version."""
        if not self.news:
            return None
        self.news.maybe_ask()
        new = self.new()
        return new["version"] if new else None

    def update(self) -> dict:
        with self.lock:
            if launcher.update_running(self.data):
                return self.info()
            if self.busy():
                raise ApiError(409, "program_busy")
            if jobs.running(self.data):
                raise ApiError(409, "program_job")
            # The record goes in before the process starts, so the page never reads the previous one as the answer.
            record = launcher.update_record(self.data)
            write_json(record, {"state": "running", "step": "Starting…", "at": time.time(), "pid": None})
            try:
                self.popen([sys.executable, "-m", "tools.launcher", "update", "--record"], cwd=str(self.project),
                           env=launcher.server_env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, start_new_session=True)
            except OSError as e:
                record.unlink(missing_ok=True)
                raise ApiError(500, "program_update_failed", why=e.strerror or str(e)) from None
            return self.info()

    def check(self) -> dict:
        """tools.doctor from inside the service. The films folder is read only through the service: macOS gives access to
        an external drive to the program that started it."""
        from tools import doctor

        report = self.check_setup() if self.check_setup else doctor.run(doctor.Probe(shell_films=False))
        return {"ok": not report.problems, "summary": report.summary,
                "problems": [{"level": r.level, "text": r.text} for r in report.problems]}

    def turn_off(self) -> dict:
        if launcher.update_running(self.data):
            raise ApiError(409, "program_restarting" if restart(read_json(launcher.update_record(self.data)))
                           else "program_updating")
        if jobs.running(self.data):
            raise ApiError(409, "program_job")
        launcher.mark_off(self.project)
        threading.Timer(OFF_DELAY, self.stop).start()
        return {"ok": True}


def restart(record: dict) -> bool:
    """Whether the record of update.json is a restart's, not an update's."""
    return record.get("step") == RESTARTING
