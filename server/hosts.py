"""AE and PR buttons: hands prepared files to the Shot Library extension in After Effects or Premiere Pro.

The extension lives in hosts/ of this repository and is installed by tools/hosts.py: a CEP panel in each app
(hosts/cep with hosts/ae or hosts/pr). Each connects out to this service on 127.0.0.1 and opens no port of its own:

- GET /api/hosts/{ae|pr}/next waits up to WAIT seconds for a job and answers it, or 204 when there is none; the
  extension asks again at once. While it keeps asking, the service knows the host is open.
- POST /api/hosts/{ae|pr}/jobs/{id} brings the job's answer: {"ok": true, "result": {...}} or
  {"ok": false, "error": {"code": ..., "message": ...}}.
- POST /api/hosts/{ae|pr}/project tells the open project's file ("" when it isn't saved): the panel asks the host
  every two seconds and sends it when it changed. server/placing.py saves a press's files next to that project.

A job is data only: the files (each path in both Unicode forms), the in and out points of a file with handles, a
photo's size, the project folder or bin, the undo step's name, the project file the files were saved next to and the
seconds it stays good for (within). The extension feeds it to a
fixed function of its own (hosts/ae/jsx/place.jsx, hosts/pr/jsx/place.jsx); nothing the service sends runs as code.

A host busy with a dialog or a render runs the extension's script only once it is free, maybe minutes later, when
the press has long given up and the playhead may be elsewhere. So the panel counts within from the moment it got the
job, and place.jsx places nothing once that time is over: it answers "late". within ends before the press gives up
(PLACE), so a job the press gave up on is never placed afterwards. Until the extension asks again, the host counts as
busy: a new press gets host_busy at once instead of waiting for a host that can't take it.

The three routes are for the extension only (server/app.py, from_extension): it sends HOST_HEADER and
PROTOCOL_HEADER and no web Origin. A web page cannot add such headers to a request to this service without its consent
(the browser asks first, and the service does not agree), so a page can neither take a job nor post an answer.

The AE and PR buttons show once the extension is installed or has asked for a job (available()): tools/hosts.py
writes data/hosts.json on install, and the service adds a host to it when its extension first asks.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
import unicodedata
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

HOST_HEADER = "x-shot-library-host"          # "ae" or "pr": which extension asks
PROTOCOL_HEADER = "x-shot-library-protocol"  # the job format the extension knows
PROTOCOL = "1"
MARKER = "hosts.json"                        # in the data folder: hosts with the extension installed or seen

WAIT = 25.0          # s a request for a job is held when there is none
TICK = 0.2           # s between looks at the queue while a request is held
TAKE = 8.0           # s a new job waits to be taken while the host is free: it asks again within a second
PLACE = 120.0        # s a taken job waits for its answer
LATE = 10.0          # s before PLACE runs out at which the job stops being good for the extension (within)
SEEN = 5.0           # s after a request ended during which the host still counts as open: the next is on its way
UNDO_PREFIX = "Shot Library: "
REASON_MAX = 300     # characters of a host's own error text in a message
PROJECT_MAX = 4096   # characters of a project path the extension may tell
WARNINGS = 3         # a host's warnings passed on with a placement, each up to REASON_MAX characters


@dataclass(frozen=True)
class Host:
    key: str         # "ae" or "pr": the route and the button
    app: str         # the host's name in messages
    button: str      # the button's label
    how: str         # how to get the extension running, for the message when the host doesn't answer


AE = Host("ae", "After Effects", "AE", "open After Effects and the panel Window > Extensions > Shot Library")
PR = Host("pr", "Premiere Pro", "PR", "open Premiere Pro and the panel Window > Extensions > Shot Library")
HOSTS = {h.key: h for h in (AE, PR)}

# Errors the extension reports on purpose -> the message code.
HOST_ERRORS = {"no_comp": "host_no_comp", "past_end": "host_past_end", "no_sequence": "host_no_sequence",
               "no_file": "host_no_file", "import_failed": "host_import_failed", "no_length": "host_no_length",
               "no_track": "host_no_track", "project_changed": "host_project_changed", "late": "host_timeout"}


class HostError(Exception):
    """A placement that did not happen: the message code (server/messages.py) and its parameters."""

    def __init__(self, status: int, code: str, **params):
        super().__init__(code)
        self.status, self.code, self.params = status, code, params


@dataclass
class Clip:
    """One file to place. in_point and out_point (s of the file) trim it to the shot when the file has handles;
    None keeps the whole file. duration is the file's length, for Premiere when it cannot read its own. still: a
    photo, placed for as long as the host's own setting for stills says; size: its width and height in pixels, so
    Premiere can fit a photo larger than the frame."""
    path: Path
    in_point: float | None = None
    out_point: float | None = None
    duration: float | None = None
    still: bool = False
    size: tuple[int, int] | None = None


@dataclass
class Job:
    id: str
    body: dict
    done: threading.Event = field(default_factory=threading.Event)
    taken: float | None = None       # when the extension took it (monotonic)
    answer: dict | None = None


def spellings(path: Path) -> list[str]:
    """The file's path in both Unicode forms: a host may spell a non-ASCII name either way, and a file already in
    the project must be found under either."""
    s = str(path)
    return list(dict.fromkeys([s, unicodedata.normalize("NFC", s), unicodedata.normalize("NFD", s)]))


def words(h: Host) -> dict:
    return {"app": h.app, "button": h.button, "how": h.how}


def undo_name(label: str) -> str:
    """The undo step's name: one line, at most 100 characters."""
    return (UNDO_PREFIX + " ".join(label.split()))[:100]


def job_body(clips: list[Clip], bin_path: list[str], label: str, project: str | None = None) -> dict:
    """What the extension gets: plain JSON values only. Finite numbers only: NaN is not JSON. project: the project
    file the files were saved next to; the extension places nothing when another project is open by then. Times keep
    nine digits: at 23.976 fps a frame starts at 1.001, 1.042708333 s, and After Effects sets the next clip by them."""
    def num(x):
        return round(float(x), 9) if isinstance(x, (int, float)) and x == x and abs(x) != float("inf") else None

    def extra(c: Clip) -> dict:
        if not c.still:
            return {}
        return {"still": True, **({"size": [int(c.size[0]), int(c.size[1])]} if c.size else {})}
    return {"bin": [str(b) for b in bin_path],
            "clips": [{"paths": spellings(c.path), "inPoint": num(c.in_point), "outPoint": num(c.out_point),
                       "duration": num(c.duration), **extra(c)} for c in clips],
            "undo": undo_name(label), **({"project": project} if project else {})}


def _reason(value) -> str:
    text = " ".join(str(value or "").split())
    return (text[:REASON_MAX - 1] + "…") if len(text) > REASON_MAX else (text or "no reason given")


def _count(result: dict, key: str) -> int:
    v = result.get(key)
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


class Hosts:
    """The job queue of each host. Requests for jobs come from the event loop (next, async); presses wait in worker
    threads (place). One lock guards the queues: nothing waits while holding it."""

    def __init__(self, data: Path | None = None, clock=time.monotonic):
        self.data = data
        self.clock = clock
        self._lock = threading.Lock()
        self._queue: dict[str, deque[Job]] = {k: deque() for k in HOSTS}
        self._taken: dict[str, dict[str, Job]] = {k: {} for k in HOSTS}
        self._asking: dict[str, int] = {k: 0 for k in HOSTS}
        self._last: dict[str, float] = {k: float("-inf") for k in HOSTS}
        self._busy: dict[str, bool] = {k: False for k in HOSTS}   # a press gave up on a job the extension took
        self._project: dict[str, str | None] = {k: None for k in HOSTS}  # the open project's file; None: not told
        self._known: set[str] = set(self._read_marker())

    # --- which buttons show -----------------------------------------------------------------------

    def _marker(self) -> Path | None:
        return self.data / MARKER if self.data is not None else None

    def _read_marker(self) -> list[str]:
        p = self._marker()
        if p is None:
            return []
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [k for k in HOSTS if isinstance(d, dict) and isinstance(d.get(k), dict)]

    def _remember(self, key: str) -> None:
        """Adds the host to data/hosts.json the first time its extension asks: the button then shows after a
        restart of the service too, before the host is open again. A failed write only costs that."""
        p = self._marker()
        if p is None:
            return
        try:
            d = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
            if not isinstance(d, dict):
                d = {}
            if isinstance(d.get(key), dict):
                return
            d[key] = {"seen": True}
            tmp = p.with_name(f".{MARKER}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, p)
        except (OSError, ValueError):
            pass

    def available(self) -> dict:
        with self._lock:
            return {k: {"ready": k in self._known, "open": self._open(k)} for k in HOSTS}

    def _open(self, key: str) -> bool:
        return (self._asking[key] > 0 or bool(self._taken[key])
                or self.clock() - self._last[key] < SEEN)

    def host(self, key: str) -> Host:
        h = HOSTS.get(key)
        if h is None:
            raise HostError(404, "not_found")
        return h

    def check(self, key: str) -> Host:
        """The host, if a job can go to it now: HostError when its extension is busy with a job a press gave up on,
        or isn't asking for jobs."""
        h = self.host(key)
        with self._lock:
            self._refuse(key, h)
        return h

    def _refuse(self, key: str, h: Host) -> None:
        if self._busy[key]:
            raise HostError(503, "host_busy", **words(h))
        if not self._open(key):
            raise HostError(503, "host_closed", **words(h))

    # --- the extension's side ---------------------------------------------------------------------

    async def next(self, key: str, gone, sleep) -> dict | None:
        """The next job for the host, or None after WAIT s without one or once the extension is gone (gone() is
        true: it closed the connection, so a job handed to it would be lost). sleep is anyio.sleep."""
        self.host(key)
        first = False
        with self._lock:
            self._asking[key] += 1
            self._busy[key] = False         # it asks, so it is done with any job before
            if key not in self._known:
                self._known.add(key)
                first = True
        if first:
            self._remember(key)
        try:
            deadline = self.clock() + WAIT
            while True:
                with self._lock:
                    q = self._queue[key]
                    while q:
                        job = q.popleft()
                        if job.done.is_set():       # the press already gave up on it
                            continue
                        job.taken = self.clock()
                        self._taken[key][job.id] = job
                        return {"id": job.id, **job.body, "within": max(PLACE - LATE, 0.0)}
                if self.clock() >= deadline or await gone():
                    return None
                await sleep(TICK)
        finally:
            with self._lock:
                self._asking[key] -= 1
                self._last[key] = self.clock()

    def set_project(self, key: str, path: str) -> None:
        """The open project's file as the host's panel tells it; "" when the project isn't saved. Kept as text: it is
        checked when a press uses it (server/placing.py, Placer.where), since the folder may change meanwhile."""
        self.host(key)
        if not isinstance(path, str) or len(path) > PROJECT_MAX or any(ord(ch) < 32 or ch == "\x7f" for ch in path):
            raise HostError(400, "host_bad_project")
        with self._lock:
            self._project[key] = path

    def project(self, key: str) -> str | None:
        """What the host's panel last told about its project: a path, "" (not saved), None (nothing yet, or the
        host isn't asking for jobs: closed, its project may be another when it opens again)."""
        self.host(key)
        with self._lock:
            return self._project[key] if self._open(key) else None

    def answer(self, key: str, job_id: str, body: dict) -> bool:
        """The extension's answer to a job it took. False when no press waits for it any more."""
        self.host(key)
        with self._lock:
            job = self._taken[key].pop(job_id, None)
            if job is None or job.done.is_set():
                return False
            job.answer = body
            job.done.set()
            return True

    # --- the press's side -------------------------------------------------------------------------

    def place(self, key: str, clips: list[Clip], bin_path: list[str], label: str, project: str | None = None) -> dict:
        """Hands the files to the host's extension and waits for its answer: the placement's summary, or HostError.
        A job not taken within TAKE s while the host is free means the extension isn't running."""
        h = self.host(key)
        if not clips:
            raise HostError(400, "host_nothing")
        job = Job(secrets.token_hex(12), job_body(clips, bin_path, label, project))
        with self._lock:
            self._refuse(key, h)
            self._queue[key].append(job)
        take_by = self.clock() + TAKE
        while not job.done.wait(TICK):
            now = self.clock()
            with self._lock:
                if job.done.is_set():
                    break
                if job.taken is None:
                    # Behind another job the host is placing, the wait for a turn starts again.
                    if self._taken[key]:
                        take_by = now + TAKE
                    elif self._busy[key] or now > take_by:
                        job.done.set()
                        try:
                            self._queue[key].remove(job)
                        except ValueError:
                            pass
                        raise HostError(503, "host_busy" if self._busy[key] else "host_closed", **words(h))
                elif now > job.taken + PLACE:
                    job.done.set()
                    self._taken[key].pop(job.id, None)
                    self._busy[key] = True
                    raise HostError(504, "host_timeout", **words(h))
        return self._result(h, job.answer)

    def _result(self, h: Host, answer) -> dict:
        if not isinstance(answer, dict):
            raise HostError(502, "host_refused", **words(h), reason="the extension gave no answer")
        if answer.get("ok") is True:
            r = answer.get("result")
            if not isinstance(r, dict):
                raise HostError(502, "host_refused", **words(h), reason="the extension didn't say what it placed")
            out = {k: _count(r, k) for k in ("placed", "imported", "reused", "skipped", "cut")}
            out["target"] = str(r.get("target") or "")[:200]
            out["app"] = h.app  # the page names the host in its line about the placement
            if isinstance(r.get("track"), str):
                out["track"] = r["track"][:20]
            warnings = r.get("warnings")
            if isinstance(warnings, list):
                out["warnings"] = [_reason(w) for w in warnings[:WARNINGS] if isinstance(w, str) and w.strip()]
            return out
        err = answer.get("error") if isinstance(answer.get("error"), dict) else {}
        code = err.get("code")
        if isinstance(code, str) and code in HOST_ERRORS:
            raise HostError(409, HOST_ERRORS[code], **words(h))
        raise HostError(502, "host_refused", **words(h), reason=_reason(err.get("message") or code))
