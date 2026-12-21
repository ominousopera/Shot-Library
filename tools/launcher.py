"""Start, stop and update the service. The Shot Library program in the Launchers folder runs these commands.

  uv run python -m tools.launcher install      build the Shot Library program in the project's Launchers folder if it
                                               is missing; --force builds it again (after moving the project
                                               folder; macOS then asks again for the films drive)
  uv run python -m tools.launcher start        start the service in the background and print its address
                                               (does nothing if it is already running)
  uv run python -m tools.launcher stop         stop the service
  uv run python -m tools.launcher status       show whether the service is running
  uv run python -m tools.launcher restart      stop the service and start it again through Shot Library (the
                                               Settings tab uses it)
  uv run python -m tools.launcher update       get the newest version if this is a copy of the public repository,
                                               stop the service, update the Claude bridge and the After Effects
                                               and Premiere Pro extension if they are installed, start the service
                                               through Shot Library, run the check. Let downloads finish first:
                                               stopping the service cuts them short
  uv run python -m tools.launcher autostart on|off|status
                                               start the service at login (off by default)

Shot Library is a small AppleScript app (built with osacompile from macOS). Opening it starts the service and the page
in the browser, and it stays in the Dock while the service runs: a click on its icon opens the page again, and quitting
it (Cmd+Q) stops the service. Update and Turn off are in the Settings tab of the page (server/program.py).
If the service fails to start, the program shows a window with the reason. Service output goes to
data/logs/launcher-*.log.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import shlex
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from .common import (KEEP_LOGS, PROJECT, Stop, is_server, listener, new_nonce, port_open, program_name, read_json,
                     service_answer, service_key, signed, write_json)

APPS_DIR = "Launchers"
APP = "Shot Library.app"
# The program's icon: the SVG source, the .icns file and its build script (build.sh) are in icons/ next to this file.
ICON = Path(__file__).resolve().parent / "icons" / "shot-library.icns"
# The mark Turn off in Settings leaves for the program, which looks for it every OFF_SECONDS and quits.
OFF_MARK = ".turned-off"
OFF_SECONDS = 2
# Where the program that opened this copy last lies: the person may have moved it out of Launchers.
PROGRAM_NOTE = ".program"
TITLE = "Shot Library"
WAIT_SECONDS = 120          # how long to wait for the server to answer (the index is read from disk)
STOP_SECONDS = 20           # how long to wait for a stop after SIGTERM, then SIGKILL to the whole group
AGENT_LABEL = "local.shot-library"
LOCAL_SETTINGS = "settings.local.toml"
# Apps and launchd give programs a short PATH without Homebrew, and the server needs ffmpeg from there.
EXTRA_PATH = ("/opt/homebrew/bin", "/usr/local/bin")
# Line starts the server uses to explain why it refused to start (server/__main__.py).
REASON_PREFIXES = ("The service didn't start",)
INSTALLER_SECONDS = 300     # the bridge installer (mcp/setup.sh): usually seconds
PULL_SECONDS = 300          # git pull
SYNC_SECONDS = 1800         # uv sync: a new version may bring new packages
RECORD_SECONDS = 20         # an update started from Settings writes its process number within this time
JOB_PID_SECONDS = 2         # a job started from Settings writes its process number within this time
# An update fetches a new version only in a copy of this repository: any other origin is somebody's own fork.
PUBLIC_REPO = "https://github.com/ominousopera/shot-library"


# Start of the settings error message for each command: stop and status don't say
# "The service didn't start".
SETTINGS_ERROR = {
    "start": "The service didn't start because of an error in the settings: {e}",
    "stop": "Couldn't stop the service: there's an error in the settings, so the service's port and data folder "
            "aren't known: {e}. Fix the settings and stop it with: "
            "uv run python -m tools.launcher stop",
    "status": "Couldn't check the service: there's an error in the settings: {e}. Fix the settings and run the "
              "command again.",
    "update": "The update didn't start: there's an error in the settings: {e}. Fix the settings and update "
              "again. Nothing was changed.",
    "hosts": "The extension wasn't installed: there's an error in the settings: {e}. Fix the settings and run the "
             "command again.",
}


class SettingsError(Stop):
    """An error in the settings; detail says what is wrong (with the file name where it is known)."""

    def __init__(self, detail: str, action: str = "start"):
        self.detail = detail
        super().__init__(SETTINGS_ERROR[action].format(e=detail))


def settings() -> tuple[int, Path]:
    """Port and data folder from the settings; an error raises SettingsError with the reason."""
    import tomllib

    from server.config import data_dir, server_settings

    try:
        return server_settings().port, data_dir()
    except (ValueError, TypeError, OSError, tomllib.TOMLDecodeError) as e:
        raise SettingsError(str(e).rstrip(".")) from None


def settings_for(action: str) -> tuple[int, Path]:
    try:
        return settings()
    except SettingsError as e:
        raise SettingsError(e.detail, action) from None


def url(port: int) -> str:
    return f"http://127.0.0.1:{port}/"


def answer(port: int, data: Path) -> tuple[dict | None, bool | None]:
    """The /api/health answer if Shot Library answers on the port, and whether its signature matches the key of
    its own data folder: True; False for another key; None when there is nothing to check against (the key
    can't be read or the answer has no signature). No answer or another program: (None, None)."""
    nonce = new_nonce()
    d = service_answer(port, nonce)
    return (d, signed(d, data, port, nonce)) if d is not None else (None, None)


def health(port: int, data: Path) -> dict | None:
    """The /api/health answer of our service, or None: no answer, another program, or the signature doesn't
    match the key of its own data folder (or can't be checked). A doubt is settled as "not ours": this answer
    decides which page opens in the browser, and a foreign page posing as the service would see whatever is typed in."""
    d, ok = answer(port, data)
    return d if ok else None


def unverified(port: int, data: Path, ok: bool | None) -> str:
    """What to say when Shot Library answers on the port but the signature doesn't match or can't be checked.
    This is not a startup, there is nothing to wait for. If the key of our own folder is there but unreadable,
    the key is the problem; otherwise the service on the port has another data folder (our own service would
    have created the key in this folder and signed its answer with it). A damaged key needs only a restart: the
    service replaces it with a new one when it starts (server/identity.py, load_or_create)."""
    key = data / "service.key"
    if ok is None and key_unreadable(data):
        return (f"Port {port} is used by Shot Library, but its key {key} is damaged or can't be read, so Shot Library "
                "can't confirm that the service on this port is yours. Quit Shot Library and open it again: the "
                "service replaces a damaged key with a new one. If this message comes back, check the file's "
                "permissions in Finder (File > Get Info). Then press Update in Settings so the Claude bridge gets "
                "the new key.")
    return (f"Port {port} is used by Shot Library with another data folder, not {data}. Quit that Shot "
            f"Library, or change [server] port in {LOCAL_SETTINGS}, then open Shot Library again.")


def key_unreadable(data: Path) -> bool:
    """The key of this data folder is there but damaged or can't be read."""
    return os.path.exists(data / "service.key") and service_key(data) is None


def not_ours(port: int, data: Path) -> str | None:
    """The unverified message if Shot Library answers on the port without its own key's signature, else None."""
    d, ok = answer(port, data)
    return unverified(port, data, ok) if d is not None and not ok else None


def ready(port: int, data: Path) -> bool:
    """For waiting on our own server to start: True if it answers with its own signature, False if it doesn't
    answer yet. Shot Library answering without its own signature raises Stop with the unverified message, not
    "starting"."""
    d, ok = answer(port, data)
    if d is not None and not ok:
        raise Stop(unverified(port, data, ok))
    return bool(ok)


def server_env() -> dict:
    env = dict(os.environ)
    env["PATH"] = homebrew_first(env.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"))
    env.setdefault("LANG", "en_US.UTF-8")
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def pid_file(data: Path) -> Path:
    return data / "logs" / "launcher.pid"


def listening_pid(port: int) -> int | None:
    found = listener(port)
    return found[0] if found else None


def busy_port(port: int) -> str:
    """The "port is in use by another program" message with the program's name."""
    return (f"Port {port} is in use by another program{program_name(listener(port))}, so the service can't start "
            "on it. Close that program or change [server] port in settings.local.toml.")


def unfinished_restore(data: Path) -> str | None:
    """A restore from a backup is unfinished (tools/library.py, RESTORING): a service on such a library would
    create an empty user.db and show only part of the shots."""
    path = data / "library-restore.json"
    rec = read_json(path)
    if not isinstance(rec.get("from"), str):
        return None
    return (f"The service didn't start: a restore from the backup in {rec['from']} didn't finish (started "
            f"{rec.get('started', '?')}). Finish it first: uv run python -m tools.library restore "
            f"{shlex.quote(rec['from'])}. Then open Shot Library again. If you don't need the restore, delete {path}.")


def log_text(log: Path) -> str:
    try:
        return log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def reason(log: Path) -> str:
    """The reason from the server output: the "The service didn't start…" line or the last meaningful one. A
    missing Python package (the project was updated and uv.lock got a new one) says how to install it."""
    try:
        lines = [s.strip() for s in log.read_text(encoding="utf-8", errors="replace").splitlines() if s.strip()]
    except OSError:
        return "The service stopped right after it started."
    for s in reversed(lines):
        if s.startswith(REASON_PREFIXES):
            return s
    for s in reversed(lines):
        if not s.startswith(("Traceback", "File ", "^", "  ")):
            if s.startswith(("ModuleNotFoundError:", "ImportError:")):
                return (f"The service didn't start: a Python package is missing or out of date ({s}). In Terminal, "
                        f"run: cd {shlex.quote(str(PROJECT))} && uv sync --locked. Then open Shot Library again.")
            return s
    return "The service stopped right after it started."


def pid_record(data: Path) -> dict:
    try:
        rec = json.loads(pid_file(data).read_text())
    except (OSError, ValueError):
        return {}
    return rec if isinstance(rec, dict) else {}


def recorded_pid(port: int, data: Path) -> int | None:
    """The pid from the file if it was recorded for this port and is our server. The file is shared by all
    settings files with the same data folder: without the port check, stop would kill another server."""
    rec = pid_record(data)
    pid = rec.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool) and rec.get("port") == port and is_server(pid):
        return pid
    return None


def films_problem() -> tuple[str, str] | None:
    """Why the films folder is missing: (what happened, what to do) or None. Tells a disconnected drive from a
    mistake in films_dir."""
    from server.config import films_dir, films_folder_problem

    try:
        return films_folder_problem(films_dir())
    except (ValueError, TypeError, OSError, KeyError):
        return None


def films_note() -> str | None:
    """A line about the films folder if it is missing: start says so at once, not only status."""
    problem = films_problem()
    if not problem:
        return None
    return f"Note: {problem[0]}. Search works, but shots can't be downloaded. {problem[1]}."


def started(port: int, out) -> int:
    note = films_note()
    if note:
        out(note)              # before the address: the launcher opens the last output line as the address
    out(url(port))
    return 0


def prune_logs(logs: Path) -> None:
    old = sorted(logs.glob("launcher-*.log"))[:-KEEP_LOGS]
    for p in old:
        p.unlink(missing_ok=True)


def start_record(data: Path) -> Path:
    return data / "logs" / "start.json"


def off_mark(project: Path = PROJECT) -> Path:
    return project / APPS_DIR / OFF_MARK


def program_app(project: Path = PROJECT) -> Path | None:
    """The Shot Library program of this copy: the one that opened it last, or the one built into Launchers."""
    try:
        app = Path((project / APPS_DIR / PROGRAM_NOTE).read_text(encoding="utf-8").strip())
        if app.suffix == ".app" and app_built(app):
            return app
    except (OSError, ValueError):
        pass
    app = project / APPS_DIR / APP
    return app if app_built(app) else None


def note_program(app: str, project: Path = PROJECT) -> None:
    """Remembers the program that has just opened this copy. One that doesn't say where it lies is in Launchers."""
    note = project / APPS_DIR / PROGRAM_NOTE
    if app:
        note.parent.mkdir(exist_ok=True)
        note.write_text(app + "\n", encoding="utf-8")
    else:
        note.unlink(missing_ok=True)


def mark_off(project: Path = PROJECT) -> None:
    """Tells the Shot Library program to quit. Without the program there is nobody to tell."""
    if program_app(project):
        off_mark(project).parent.mkdir(exist_ok=True)
        off_mark(project).touch()


def start_from_app(out=print, project: Path = PROJECT, app: str = "") -> int:
    """start for the Shot Library program, which lies at app: the last line is the address to open, or "running" while
    an update from Settings restarts the service, since its page is already open. How the start went is left in
    start.json for the update, which can't see the program's window."""
    off_mark(project).unlink(missing_ok=True)
    note_program(app, project)
    port, data = settings()
    lines: list[str] = []
    try:
        start(out=lines.append)
    except Stop as e:
        if (data / "logs").is_dir():
            write_json(start_record(data), {"ok": False, "text": str(e), "at": time.time()})
        raise
    write_json(start_record(data), {"ok": True, "at": time.time()})
    if update_running(data):
        lines[-1] = "running"
    for line in lines:
        out(line)
    return 0


def start(out=print, python: str | None = None) -> int:
    port, data = settings()
    if health(port, data):
        return started(port, out)
    from server.config import data_folder_problem

    problem = data_folder_problem(data)
    if problem:
        raise Stop(f"The service didn't start: {problem}")
    # Simultaneous starts take turns: the second waits for the first and then
    # sees the running service, not "the port is in use by another program".
    (data / "logs").mkdir(parents=True, exist_ok=True)
    with open(data / "logs" / "launcher.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _start(port, data, out, python)


def _start(port: int, data: Path, out, python: str | None) -> int:
    if health(port, data):
        return started(port, out)
    # The service is already starting (a second click on the launcher): wait for it, don't start a second one.
    # Otherwise the second server stops at once on the taken port and says another program has it.
    pid = recorded_pid(port, data)
    if pid is None:
        found = listening_pid(port)       # a server started elsewhere is still reading the index
        pid = found if found is not None and is_server(found) else None
    if pid is not None:
        log = pid_record(data).get("log", "")
        t0 = time.monotonic()
        while time.monotonic() - t0 < WAIT_SECONDS and is_server(pid):
            if ready(port, data):
                return started(port, out)
            time.sleep(0.5)
        if ready(port, data):
            return started(port, out)
        if is_server(pid):
            raise Stop(f"The service is taking more than {WAIT_SECONDS // 60} min to start and isn't answering yet. "
                       f"Wait a little and open Shot Library again. Details: {log}")
    if port_open(port):
        raise Stop(busy_port(port))
    unfinished = unfinished_restore(data)
    if unfinished:
        raise Stop(unfinished)
    logs = data / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log = logs / f"launcher-{datetime.now():%Y-%m-%d-%H%M%S}.log"
    with open(log, "ab") as f:
        proc = subprocess.Popen([python or sys.executable, "-m", "server", "serve"], cwd=PROJECT, env=server_env(),
                                stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, start_new_session=True)
    pid_file(data).write_text(json.dumps({"pid": proc.pid, "port": port, "log": str(log)}))
    prune_logs(logs)
    t0 = time.monotonic()
    while time.monotonic() - t0 < WAIT_SECONDS:
        if proc.poll() is not None:
            if pid_record(data).get("pid") == proc.pid:   # a record of another start is left alone
                pid_file(data).unlink(missing_ok=True)
            if health(port, data):        # while this one read the index, the service started some other way
                return started(port, out)
            text = log_text(log)
            if "port " in text and "in use by another program" in text:
                raise Stop(f"{busy_port(port)}\n\nDetails: {log}")
            raise Stop(f"{reason(log)}\n\nDetails: {log}")
        if ready(port, data):
            return started(port, out)
        time.sleep(0.5)
    raise Stop(f"The service is taking more than {WAIT_SECONDS // 60} min to start and isn't answering yet. Wait "
               f"a little and open Shot Library again. Details: {log}")


def find_pid(port: int, data: Path) -> int | None:
    """Our server on this port: the process that listens on the port, or the process recorded for this port
    while it is still starting and not listening yet."""
    found = listening_pid(port)
    if found is not None:
        return found if is_server(found) else None
    return recorded_pid(port, data)


def stop(out=print) -> int:
    """Stops the service and the job it runs for the Settings tab (tools/jobs.py), which goes on from the same place
    the next time it is started."""
    port, data = settings_for("stop")
    from . import jobs

    deadline = time.monotonic() + JOB_PID_SECONDS
    while not (stopped := jobs.stop(data, wait=True)) and jobs.running(data) and time.monotonic() < deadline:
        time.sleep(0.1)          # a job started a moment ago has no pid to stop yet
    if stopped:
        out("The job started in Settings was stopped. Finished work is kept: start it again in Settings to go on.")
    pid = find_pid(port, data)
    if pid is None:
        rec = pid_record(data)
        if rec.get("port") == port or not (isinstance(rec.get("pid"), int) and is_server(rec["pid"])):
            pid_file(data).unlink(missing_ok=True)   # the file of another live server is left alone
        if health(port, data):
            raise Stop(f"Port {port} is used by Shot Library started some other way, so it can't be stopped from "
                       "here. Close its Terminal window.")
        if port_open(port):               # another program: not the service, left alone
            out(f"The service isn't running. Port {port} is used by another program"
                f"{program_name(listener(port))}, not by the service, so it was left alone.")
            return 0
        out("The service isn't running.")
        return 0
    # Another copy of Shot Library, with its own data folder, may listen on the same port: it answers with another
    # key's signature, or without one while this folder has no key, and is left alone. A server this launcher recorded
    # is ours; one that is still starting doesn't answer yet and is stopped by its record. With this folder's key
    # damaged nothing can be told apart, and the server is stopped, as the message about the damaged key advises.
    if pid != recorded_pid(port, data):
        d, ok = answer(port, data)
        if d is not None and not ok and not (ok is None and key_unreadable(data)):
            raise Stop(f"{unverified(port, data, ok)} Nothing was stopped.")
    os.kill(pid, signal.SIGTERM)
    t0 = time.monotonic()
    while time.monotonic() - t0 < STOP_SECONDS:
        if not is_server(pid):
            break
        time.sleep(0.25)
    else:
        # Didn't stop within STOP_SECONDS. The whole process group of the server is killed: the server was started
        # from here in its own group (start_new_session), and its cutting ffmpeg runs in the same group. Otherwise
        # ffmpeg would go on writing the clip after the server's SIGKILL and hold the film file on the drive.
        # The next start removes the partial files.
        try:
            if os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        time.sleep(0.5)
    pid_file(data).unlink(missing_ok=True)
    out("The service stopped.")
    return 0


def status(out=print) -> int:
    port, data = settings_for("status")
    h, ok = answer(port, data)
    if ok:
        if h.get("films_online"):
            out(f"The service is running: {url(port)}, {h.get('shots')} shots, films drive connected.")
        else:
            problem = films_problem() or ("the films folder isn't available", f"Check films_dir in {LOCAL_SETTINGS}")
            out(f"The service is running: {url(port)}, {h.get('shots')} shots, but {problem[0]}, so shots can't be "
                f"downloaded. {problem[1]}.")
        # The index is behind the library, or there is none yet: the service sees this at startup and reports it
        # in /api/health.
        if isinstance(h.get("index_behind"), str) and h["index_behind"]:
            out(f"Note: {h['index_behind']}")
        if isinstance(h.get("no_index"), str) and h["no_index"]:
            out(f"Note: {h['no_index']}")
        return 0
    if port_open(port):
        found = listening_pid(port)
        if found is not None and is_server(found):
            if h is not None:             # answers, but not with its own signature: not a startup
                out(unverified(port, data, ok))
                return 1
            out(f"The service is starting: {url(port)} (it reads the index first).")
            return 0
        out(f"The service isn't running. {busy_port(port)}")
        return 1
    out("The service isn't running.")
    return 1


# --- the program ------------------------------------------------------------------------

def _q(s: str) -> str:
    """An AppleScript string in quotes."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def applescript(project: Path) -> str:
    """AppleScript of the Shot Library program of the copy in project. It stays open (osacompile -s): on reopen is a
    click on its Dock icon, on idle looks for the mark of Turn off, on quit is Cmd+Q, the Dock menu, or macOS shutting
    down. A dialog waits for an answer only 2 minutes by default and then fails with error -1712, so the windows wait a
    day."""
    cmd = f"cd {_sh(project)} && {_sh(project / '.venv' / 'bin' / 'python')} -m tools.launcher "
    return f'''-- Built by: uv run python -m tools.launcher install. Make changes in tools/launcher.py.
property launcher : {_q(cmd)}
property offMark : {_q(str(off_mark(project)))}
property serviceOn : false

on run
  openPage()
end run

on reopen
  openPage()
end reopen

on openPage()
  try
    if not serviceOn then display notification "Starting the service…" with title {_q(TITLE)}
    set out to do shell script launcher & "start --app " & quoted form of POSIX path of (path to me)
    set serviceOn to true
    set page to last paragraph of out
    if page starts with "http" then open location page
  on error errMsg
    set serviceOn to false
    showProblem(errMsg)
    quit
  end try
end openPage

on idle
  try
    (POSIX file offMark) as alias
    quit
  end try
  return {OFF_SECONDS}
end idle

on quit
  try
    if serviceOn then do shell script launcher & "stop"
  on error errMsg
    showProblem(errMsg)
  end try
  continue quit
end quit

on showProblem(message)
  with timeout of 86400 seconds
    display dialog message buttons {{"OK"}} default button 1 with title {_q(TITLE)} with icon stop
  end timeout
end showProblem
'''


def _sh(p: Path | str) -> str:
    return "'" + str(p).replace("'", "'\\''") + "'"


LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/"
              "lsregister")


def set_icon(app: Path, icns: Path, run=subprocess.run) -> None:
    """Puts our own icon into an osacompile applet. Recent macOS versions take the applet icon from Assets.car by
    CFBundleIconName, so the catalog and the key are removed and the icon goes to applet.icns (CFBundleIconFile).
    After the change the bundle is signed again (ad hoc): with the old signature macOS would treat it as damaged."""
    import plistlib
    import shutil

    contents = app / "Contents"
    with open(contents / "Info.plist", "rb") as f:
        info = plistlib.load(f)
    info.pop("CFBundleIconName", None)
    info["CFBundleIconFile"] = "applet"
    shutil.copyfile(icns, contents / "Resources" / "applet.icns")
    (contents / "Resources" / "Assets.car").unlink(missing_ok=True)
    with open(contents / "Info.plist", "wb") as f:
        plistlib.dump(info, f)
    r = run(["/usr/bin/codesign", "--force", "--deep", "--sign", "-", str(app)], capture_output=True, text=True)
    if r.returncode != 0:
        raise Stop(f"Couldn't sign {app.name} after changing its icon: {r.stderr.strip()}. Delete {app.name} "
                   f"from the {app.parent.name} folder, then run the same command again.")
    os.utime(app)                  # Finder and the Dock reload the icon when they see a new bundle time


def build_app(app: Path, script: str) -> None:
    """Makes a stay-open program from AppleScript text with osacompile, which comes with macOS. An old program is
    removed first: written over it, osacompile keeps its Info.plist, and a program that wasn't stay-open would quit
    right after it starts the service and stop it on quit."""
    import shutil
    import tempfile

    if app.exists():
        shutil.rmtree(app)
    with tempfile.NamedTemporaryFile("w", suffix=".applescript", delete=False, encoding="utf-8") as f:
        f.write(script)
    try:
        r = subprocess.run(["/usr/bin/osacompile", "-s", "-o", str(app), f.name], capture_output=True, text=True)
    finally:
        os.unlink(f.name)
    if r.returncode != 0:
        raise Stop(f"Couldn't build {app.name}: {r.stderr.strip()}")


def app_built(app: Path) -> bool:
    return (app / "Contents" / "Info.plist").is_file()


def install(project: Path = PROJECT, out=print, run=subprocess.run, force: bool = False) -> int:
    """Builds the Shot Library program if it is missing; force builds it again. A rebuild changes the app's signature,
    and macOS forgets its access to the external drive (cutting then fails with "Operation not permitted"), so a
    program already in place is left alone without --force."""
    if not (project / ".venv" / "bin" / "python").exists():
        raise Stop(f"{project} has no .venv. Run uv sync --locked first, then run this command again.")
    d = project / APPS_DIR
    d.mkdir(exist_ok=True)
    app = d / APP
    if app_built(app) and not force:
        out(f"Already in place, not rebuilt: {app}. To rebuild it (after moving the project folder): "
            "uv run python -m tools.launcher install --force")
        return 0
    build_app(app, applescript(project))
    if ICON.is_file():
        set_icon(app, ICON, run)
        run([LSREGISTER, "-f", str(app)], capture_output=True, check=False)    # and a fresh LaunchServices record
    else:
        out(f"Note: {ICON} not found, so {TITLE} keeps the standard icon.")
    out(f"Built {app}. You can drag it to the Dock.")
    out(f"macOS will ask whether {TITLE} may read the films drive. Press Allow, or turn on Removable Volumes for it in "
        "System Settings → Privacy & Security → Files & Folders.")
    return 0


# --- update after changes -------------------------------------------------------------

def homebrew_first(path: str) -> str:
    """PATH with the Homebrew folders first, as the program and server_env have it. In Terminal another node may
    come before Homebrew (a version manager, a program with its own node): the bridge installer would then write that
    one into Claude, and the check would report other programs than the ones the service uses."""
    parts = [p for p in path.split(":") if p]
    return ":".join([*EXTRA_PATH, *(p for p in parts if p not in EXTRA_PATH)])


def update_env() -> dict:
    """Environment of the bridge installer: Homebrew first (homebrew_first) and ~/.local/bin at the end, where
    Claude Code's own installer puts claude."""
    env = server_env()
    env["PATH"] = homebrew_first(env["PATH"])
    local = Path.home() / ".local" / "bin"
    if local.is_dir() and str(local) not in env["PATH"].split(":"):
        env["PATH"] += f":{local}"
    return env


ITEM_ICONS = ("✓", "→", "✗", "!", "·")   # line starts of the installer steps (mcp/installer/lib.mjs, ICONS)


def first_problem(text: str) -> str | None:
    """The first error in the bridge installer output: the step with ✗ and the "Fix:" line of the same step (it
    comes after the detail lines, however many there are), or the last output line."""
    raw = text.splitlines()
    for i, line in enumerate(raw):
        if line.strip().startswith("✗"):
            fix = ""
            for nxt in raw[i + 1:]:
                if not nxt.strip() or not nxt[:1].isspace() or nxt.strip().startswith(ITEM_ICONS):
                    break                  # the next step or the end of the list
                if nxt.strip().startswith("Fix:"):
                    fix = nxt.strip()
                    break
            return (line.strip().lstrip("✗ ").rstrip(".") + (f". {fix}" if fix else "")).strip()
    lines = [x.strip() for x in raw if x.strip()]
    return lines[-1] if lines else None


def bridge_log(data: Path) -> Path | None:
    """A new installer log in data/logs; old ones beyond KEEP_LOGS are deleted. On failure None: the log is no
    reason to leave the service stopped."""
    try:
        logs = data / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        for old in sorted(logs.glob("update-bridge-*.log"))[:-(KEEP_LOGS - 1)]:
            old.unlink(missing_ok=True)
        return logs / f"update-bridge-{datetime.now():%Y-%m-%d-%H%M%S}.log"
    except OSError:
        return None


def write_quietly(path: Path | None, text: str) -> Path | None:
    if path is None:
        return None
    try:
        path.write_text(text, encoding="utf-8")
        return path
    except OSError:
        return None


def update_bridge(project: Path, data: Path, port: int, run) -> tuple[bool, str]:
    """Runs the bridge installer (mcp/setup.sh), which asks no questions. --url gives it the service's port from the
    settings: the installer doesn't read the port itself and otherwise keeps the address of its earlier install, so
    after a change of port the bridge would talk to the old one. --no-service-check: the service is stopped now and
    the update starts it next, so the installer's "start the service" advice would be wrong. Output goes to
    data/logs/update-bridge-<time>.log (the last KEEP_LOGS stay) and is read as UTF-8 with bad bytes replaced: a
    decoding error must not cut the update short while the service is stopped."""
    setup = project / "mcp" / "setup.sh"
    if not setup.is_file():
        return False, f"The Claude bridge wasn't updated: {setup} not found."
    log = bridge_log(data)
    cmd = ["/bin/sh", str(setup), "--url", f"http://127.0.0.1:{port}", "--no-service-check"]
    shown = shlex.join(["sh", *cmd[1:]])
    try:
        r = run(cmd, cwd=str(setup.parent), env=update_env(), stdin=subprocess.DEVNULL,
                capture_output=True, encoding="utf-8", errors="replace", timeout=INSTALLER_SECONDS)
    except subprocess.TimeoutExpired:
        write_quietly(log, f"$ {shown}\n\nthe installer didn't finish in {INSTALLER_SECONDS} s\n")
        return False, (f"The Claude bridge wasn't updated: its installer didn't finish in {INSTALLER_SECONDS // 60} "
                       f"min. Run it by hand to see where it stops: cd {shlex.quote(str(project))} && sh mcp/setup.sh")
    except OSError as e:
        return False, f"The Claude bridge wasn't updated: the installer didn't start ({e.strerror or e})."
    log = write_quietly(log, f"$ {shown}\n\n{r.stdout or ''}\n{r.stderr or ''}")
    if r.returncode != 0:
        why = first_problem(f"{r.stdout or ''}\n{r.stderr or ''}") or f"exit code {r.returncode}"
        # The installer's own lines end with a full stop; one is added here for the ✗ steps, which have none.
        return False, f"The Claude bridge wasn't updated: {why.rstrip('.')}." + (f" Details: {log}" if log else "")
    return True, str(log or "")


def start_with_app(project: Path, port: int, data: Path, run, out) -> bool:
    """Starts through the Shot Library program: macOS grants access to the films drive to the app that started the
    server, and Shot Library already has it. A program that is open gets a reopen event and starts the service again;
    a closed one opens. -g leaves the browser in front. Without the program, a normal start, with a line saying so."""
    app = program_app(project)
    if app:
        asked = time.time()
        try:
            r = run(["/usr/bin/open", "-g", str(app)], capture_output=True, encoding="utf-8", errors="replace",
                    timeout=60)
        except (OSError, subprocess.TimeoutExpired) as e:
            why = "macOS didn't answer" if isinstance(e, subprocess.TimeoutExpired) else e.strerror or e
            out(f"The service didn't start again: couldn't open {app.name} ({why}). Open Shot Library yourself.")
            return False
        if r.returncode != 0:
            said = (r.stderr or r.stdout or "").strip().splitlines()
            why = said[-1] if said else f"exit code {r.returncode}"
            out(f"The service didn't start again: macOS couldn't open {app.name} ({why}). Open Shot Library "
                "yourself. If it won't open, rebuild it with uv run python -m tools.launcher install --force. macOS will "
                "then ask again about the films drive.")
            return False
        t0 = time.monotonic()
        while time.monotonic() - t0 < WAIT_SECONDS + 60:
            if health(port, data):
                out(f"The service is running again: {url(port)}")
                return True
            went = read_json(start_record(data))
            if went.get("ok") is False and (went.get("at") or 0) >= asked:
                out(f"The service didn't start again. {went.get('text')}")
                return False
            time.sleep(0.5)
        out(f"The service didn't answer within {(WAIT_SECONDS + 60) // 60} min after Shot Library was opened. If Shot "
            "Library shows a window with the reason, fix it and open Shot Library again. The service output is in "
            f"{data / 'logs'}/launcher-*.log.")
        return False
    out(f"The {TITLE} program isn't there, so the service was started directly. macOS may ask again whether it may "
        "read the films drive: press Allow. To get the program back, run uv run python -m tools.launcher install")
    try:
        start(out=lambda s: None)
    except Stop as e:
        out(f"The service didn't start again: {e}")
        return False
    out(f"The service is running again: {url(port)}")
    return True


# The update writes how it goes for the Settings tab, which can't follow it any other way: the service is stopped.
def update_record(data: Path) -> Path:
    return data / "update.json"


def update_running(data: Path) -> bool:
    """Whether an update started from Settings is at work: its process is alive, or it was started just now and hasn't
    written its number yet."""
    d = read_json(update_record(data))
    if d.get("state") != "running":
        return False
    pid = d.get("pid")
    if not isinstance(pid, int):
        return time.time() - (d.get("at") or 0) < RECORD_SECONDS
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


DEFAULT_PORTS = {"http": "80", "https": "443", "ssh": "22"}


def repo_of(address: str) -> str:
    """host/account/name of a git address, written one way for every way git writes the same repository: https or
    http, ssh:// with or without port 22, or user@host:path; a user name or token, www., case, a trailing / and .git
    don't count. '' for anything else."""
    a = address.strip().lower()
    if m := re.fullmatch(r"(https?|ssh)://([^/?#]*)([^?#]*)(?:[?#].*)?", a):
        host, _, port = m.group(2).rpartition("@")[2].partition(":")
        if port and port != DEFAULT_PORTS[m.group(1)]:
            return ""
        path = m.group(3)
    elif m := re.fullmatch(r"(?:[^@/:]+@)?([^@/:]+):(.*)", a):
        host, path = m.groups()
    else:
        return ""
    host = host.removeprefix("www.")
    path = path.strip("/").removesuffix(".git").rstrip("/")
    return f"{host}/{path}" if host and path else ""


def is_public_copy(origin: str) -> bool:
    """Whether git's address of this copy is the public repository, however git writes it."""
    return bool(origin) and repo_of(origin) == repo_of(PUBLIC_REPO)


def git(project: Path, run, *args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    env = {**update_env(), "GIT_TERMINAL_PROMPT": "0"}       # a sign-in question would hang here: nobody sees it
    return run(["git", *args], cwd=str(project), env=env, stdin=subprocess.DEVNULL, capture_output=True,
               encoding="utf-8", errors="replace", timeout=timeout)


def from_public_repo(project: Path = PROJECT, run=subprocess.run) -> bool:
    """Whether new versions of this copy come from the public repository: a clone of it or its ZIP. Goes nowhere online."""
    if not (project / ".git").exists():
        return True
    try:
        r = git(project, run, "config", "--get", "remote.origin.url")
    except (subprocess.TimeoutExpired, OSError):
        return False
    return r.returncode == 0 and is_public_copy(r.stdout or "")


ZIP_COPY = ("This copy was downloaded as a ZIP, so it can't get new versions by itself. Ask Claude to replace this "
            f"folder with a clone of {PUBLIC_REPO}, and Update will get new versions from then on. To do it yourself, "
            "download the new ZIP and unpack it next to this folder. Move settings.local.toml, films.csv and the "
            "Launchers folder into the new folder, and the data and films folders too if they are in this one. Quit "
            "Shot Library, delete this folder, give the new one its name and run uv sync --locked in it.")
# A fork, another repository of one's own or a clone without a remote: nothing is pulled into it.
OTHER_REPO = (f"No new version was looked for: new versions come from {PUBLIC_REPO}, and this folder isn't linked to "
              "it. Shot Library was restarted.")
NOT_DOWNLOADED = "The new version didn't download: "
# After git checkout HEAD@{1} (GUIDE.md, If something breaks) the folder is on no branch, and git pull refuses.
DETACHED = (f"{NOT_DOWNLOADED}this folder is set to an older version. To return to the newest, run in this folder: "
            "git switch main. Then update again. Nothing was changed.")


def get_new_version(project: Path, run) -> tuple[bool, bool, str]:
    """Fetches the newest version of this copy: (went well, whether files changed, a line for the report). Only in a
    clone of the public repository; any other folder is left as it is, with a line that says so. The service still
    runs: a failure here changes nothing."""
    if not (project / ".git").exists():
        return False, False, ZIP_COPY
    try:
        r = git(project, run, "config", "--get", "remote.origin.url")
        if r.returncode != 0 or not is_public_copy(r.stdout or ""):
            return True, False, OTHER_REPO
        if git(project, run, "symbolic-ref", "-q", "HEAD").returncode == 1:
            return False, False, DETACHED
        before = git(project, run, "rev-parse", "HEAD").stdout
        r = git(project, run, "pull", "--ff-only", timeout=PULL_SECONDS)
        if r.returncode != 0:
            return False, False, pull_refused(r.stderr or r.stdout or "")
        after = git(project, run, "rev-parse", "HEAD").stdout
    except subprocess.TimeoutExpired:
        return False, False, "The new version didn't download: GitHub took too long to answer. Try again later."
    except OSError as e:
        return False, False, f"The new version didn't download: git didn't start ({e.strerror or e})."
    if before == after:
        return True, False, "This is already the newest version. Shot Library was restarted."
    return True, True, ""


def pull_refused(said: str) -> str:
    """The line for a git pull that refused: plain words for the cases with a known way out, git's own error line for
    the rest, with any user name or token taken out of the addresses in it."""
    if edited := overwritten(said):
        return edited
    if "Not possible to fast-forward" in said:
        return (f"{NOT_DOWNLOADED}this folder has changes of its own saved in git, so the new version can't go on top "
                "of them. Ask Claude to help with it. Nothing was changed.")
    # GitHub answers "Repository not found" to a private repository when the sign-in is missing or no longer valid.
    if "could not read Username" in said or "Authentication failed" in said or "Repository not found" in said:
        return (f"{NOT_DOWNLOADED}GitHub asked for a sign-in, and nobody can answer it here. In Terminal, run git pull "
                "in this folder once and sign in, then update again. Nothing was changed.")
    if "Could not resolve host" in said or ("unable to access" in said and "returned error" not in said):
        return (f"{NOT_DOWNLOADED}no connection to GitHub. Check the internet connection and update again. "
                "Nothing was changed.")
    lines = [x.strip() for x in said.splitlines() if x.strip()]
    why = next((x for x in lines if x.startswith(("error:", "fatal:"))), lines[-1] if lines else "no reason given")
    why = re.sub(r"(\w+://)[^/\s'\"@]+@", r"\1", why)
    return f"{NOT_DOWNLOADED}{why.rstrip('.')}. Nothing was changed."


def overwritten(said: str) -> str:
    """What to do when git pull stops because files of the program were changed on this Mac; '' for another reason.
    git lists them after its message, one a line, with a tab in front."""
    if "would be overwritten by merge" not in said:
        return ""
    files = [x.strip() for x in said.splitlines() if x.startswith("\t")]
    new = "untracked working tree files" in said
    names = ", ".join(files[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")
    if new:
        return (f"The new version didn't download: it brings files that are already in the Shot Library folder: {names}. Move "
                "yours somewhere else, then update again. Nothing was changed.")
    return (f"The new version didn't download, because these files of Shot Library were changed on this Mac: {names}. Your own "
            "settings belong in settings.local.toml. Copy there what you need, then undo the changes in this folder: "
            f"git checkout -- {' '.join(shlex.quote(f) for f in files[:5])}. After that, update again. Nothing was changed.")


# uv's own words when the project's required-version asks for a newer uv than the one installed.
UV_TOO_OLD = "Required uv version"


def sync_packages(project: Path, run) -> str | None:
    """uv sync --locked: the packages this version lists. With all of them in place it changes nothing and goes nowhere
    online. Returns what went wrong, or None."""
    try:
        r = run(["uv", "sync", "--locked"], cwd=str(project), env=update_env(), stdin=subprocess.DEVNULL,
                capture_output=True, encoding="utf-8", errors="replace", timeout=SYNC_SECONDS)
    except subprocess.TimeoutExpired:
        return f"uv sync didn't finish in {SYNC_SECONDS // 60} min"
    except OSError as e:
        return f"uv didn't start ({e.strerror or e})"
    if r.returncode != 0:
        said = [x.strip() for x in (r.stderr or r.stdout or "").splitlines() if x.strip()]
        return said[-1] if said else f"exit code {r.returncode}"
    return None


def version_of(project: Path) -> str:
    import tomllib

    try:
        return str(tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"])
    except (OSError, KeyError, ValueError):
        return "?"


def unexpected(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"


def update(project: Path = PROJECT, out=print, run=subprocess.run, progress=None, check=None, fetched: bool = False,
           again=None, page: bool = False) -> int:
    """One click: get the newest version (get_new_version), stop the service (by pid, as stop does), install the
    packages this version lists, update the Claude bridge with the installer if it is installed (its install.json is
    in place, as tools.doctor checks it), install this version of the After Effects and Premiere Pro extension where
    it is installed (tools.hosts, data/hosts.json), start the service through Shot Library, run the check
    (tools.doctor). The service starts again even if an update step failed. If nothing changed, say that Claude needs
    no restart; if the bridge or the skill changed, ask to restart Claude.
    fetched: the new version is already here. again: continues the update with the code of the new version.
    page: the text is for the Settings tab, which leaves out the steps that went as usual."""
    port, data = settings_for("update")
    from . import jobs

    if jobs.running(data):
        raise Stop("The update didn't start: a job started in Settings is still running, and an update would cut it "
                   "short. Wait until it finishes or stop it in Settings, then update again. Nothing was changed.")
    say = progress or (lambda s: None)
    lines: list[str] = []
    failed = False
    done = "Shot Library is updated."

    def usual(line: str) -> None:
        if not page:
            lines.append(line)

    if fetched:
        done = f"Shot Library is updated to version {version_of(project)}."
    else:
        say("Looking for a new version…")
        ok, new, text = get_new_version(project, run)
        if new and again:
            return again()
        if not ok and text != ZIP_COPY:
            # Nothing came, so the service runs on untouched, with any download in progress. A ZIP copy goes on: the
            # person may have just put a new ZIP in place, and its bridge and extension still need updating.
            raise Stop(f"The update didn't finish.\n{text}")
        failed = not ok
        if not ok:
            lines.append(text)
        elif text:
            done = text

    say("Stopping the service…")
    try:
        stop(out=usual)
    except Stop as e:
        raise Stop(f"The update didn't start: {e}") from None
    except PermissionError:
        raise Stop(f"The update didn't start: the service on port {port} belongs to another user of this Mac, so "
                   "it can't be stopped from here. Nothing was changed.") from None
    except OSError as e:
        raise Stop(f"The update didn't start: couldn't stop the service on port {port} ({e.strerror or e}). "
                   "Nothing was changed.") from None

    # From this line the service is stopped: whatever happens below, it is started again.
    # Every time: the packages of a version that came earlier may be missing, after an update whose uv sync failed.
    say("Installing the packages…")
    why = sync_packages(project, run)
    if why and UV_TOO_OLD in why:
        failed = True
        lines.append(f"The packages weren't installed: this version needs a newer uv ({why.rstrip('.')}). In Terminal, "
                     "run: brew upgrade uv. Then update again.")
    elif why:
        failed = True
        lines.append(f"The packages weren't installed: {why.rstrip('.')}. Check the internet connection and update again, "
                     "or run in this folder: uv sync --locked")
    # After the packages: these modules are the new version's too.
    from . import doctor
    from . import hosts as host_ext

    before = changed = None
    version, man = "?", {}
    installed = True
    try:
        home, claude = Path.home(), doctor.claude_dir()
        installed = doctor.manifest_path(home).exists()
        if installed:
            say("Updating the Claude bridge…")
            before = doctor.bridge_snapshot(home, claude)
            ok, text = update_bridge(project, data, port, run)
        else:
            ok, text = True, ""
    except Exception as e:
        ok, text = False, (f"The Claude bridge wasn't updated: something went wrong ({unexpected(e)}). To see what, "
                           f"run its installer by hand: cd {shlex.quote(str(project))} && sh mcp/setup.sh")
    try:
        if before is not None:
            changed = doctor.bridge_snapshot(home, claude) != before   # on an error too: the copy may have changed
            man = doctor.read_manifest(home) or {}
            version = man.get("version") or "?"
    except Exception:
        changed = True                 # couldn't compare: safer to ask for a Claude restart
    if not ok:
        failed = True
        lines.append(text)
    elif not installed:
        usual("Claude bridge: not installed, so not updated. To install it: "
              f"cd {shlex.quote(str(project))} && sh mcp/setup.sh")
    elif changed and version == "?":
        lines.append("Claude bridge: updated.")
    elif changed:
        lines.append(f"Claude bridge: updated to {version}" + (f" (commit {man['commit']})." if man.get("commit") else "."))
    else:
        usual(f"Claude bridge: already up to date ({version}).")

    # The extension in After Effects and Premiere Pro: only where it was installed before.
    if host_ext.installed(data):
        say("Updating the After Effects and Premiere Pro extension…")
        try:
            ok_ext, ext = host_ext.update(project, data, port, run)
        except Exception as e:
            ok_ext, ext = False, [f"The After Effects and Premiere Pro extension wasn't updated ({unexpected(e)}). "
                                  "Run in Terminal: uv run python -m tools.hosts install"]
        failed = failed or not ok_ext
        lines += ext

    say("Starting the service…")
    try:
        said: list[str] = []
        if start_with_app(project, port, data, run, said.append):
            said[-1:] = [] if page else said[-1:]          # the last line says the service is running again
        else:
            failed = True
        lines += said
    except Exception as e:
        failed = True
        lines.append(f"The service didn't start again: {unexpected(e)}. Open Shot Library yourself.")

    say("Checking…")
    # The check reads the films folder only through the service: reading it from here would bring a new macOS prompt
    # about drive access for the program that runs the update.
    try:
        report = check() if check else doctor.run(doctor.Probe(shell_films=False))
    except Exception as e:             # the service is already running: a failed check must not hide the update result
        report = doctor.Report([], None, f"The check didn't run ({type(e).__name__}: {e}). Run it in Terminal: "
                                         "uv run python -m tools.doctor")
    if not page:
        lines.append(report.summary)
    elif warnings := sum(r.level == doctor.WARN for r in report.results):
        lines.append(f"The check found {doctor.plural(warnings, 'warning')}. Press Check to see "
                     f"{'it' if warnings == 1 else 'them'}.")
    lines += [f"Problem: {r.text}" for r in report.fails]
    # No films processed yet is a warning, not a problem: its one line says what to do next.
    lines += [f"Note: {r.text}" for r in report.results if r.name == "Search index" and r.level == doctor.WARN]

    if changed:
        which = f"bridge {version}" if version != "?" else "the new bridge"
        lines += ["", f"Quit Claude with Cmd+Q and open it again to load {which}. In the Code tab you can go on "
                      "in the same session. In Claude Code in Terminal, start a new session."]
    head = "The update didn't finish." if failed else done + (" The check found problems." if report.fails else "")
    text = "\n".join([head, *lines]).strip()
    if failed:
        raise Stop(text)
    out(text)
    return 0


# --- start at login -------------------------------------------------------------------

def agent_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{AGENT_LABEL}.plist"


def agent_plist(project: Path = PROJECT) -> bytes:
    import plistlib

    return plistlib.dumps({
        "Label": AGENT_LABEL,
        "ProgramArguments": [str(project / ".venv" / "bin" / "python"), "-m", "tools.launcher", "start"],
        "WorkingDirectory": str(project),
        "RunAtLoad": True,
        "AbandonProcessGroup": True,   # the server lives on after the starting command exits
        "StandardOutPath": "/dev/null",
        "StandardErrorPath": "/dev/null",
    })


def update_for_settings(fetched: bool = False) -> int:
    """update started from the Settings tab: the steps and the result go to update.json. A new version goes on in a
    process of its own code, in place of this one, so the number in the record stays right."""
    _, data = settings_for("update")
    record = update_record(data)

    def note(**k) -> None:
        write_json(record, {"at": time.time(), "pid": os.getpid(), **k})

    def again() -> int:
        os.execv(sys.executable, [sys.executable, "-m", "tools.launcher", "update", "--record", "--fetched"])

    lines: list[str] = []
    try:
        update(out=lines.append, progress=lambda s: note(state="running", step=s), fetched=fetched, again=again,
               page=True)
    except Stop as e:
        note(state="failed", text=str(e))
        return 1
    except Exception as e:
        note(state="failed", text=f"The update didn't finish: {unexpected(e)}. Open Shot Library yourself.")
        raise
    note(state="done", text="\n".join(lines))
    return 0


def restart(project: Path = PROJECT, run=subprocess.run) -> int:
    """Stops the service and starts it through Shot Library again, for the Settings tab: new settings and a new search
    index are read only at the start. While it works there is a record of a running update, so the program doesn't open
    a second page; a restart that went well leaves no record."""
    port, data = settings_for("stop")
    record = update_record(data)

    def note(**k) -> None:
        write_json(record, {"at": time.time(), "pid": os.getpid(), **k})

    note(state="running", step="Restarting Shot Library…")
    said: list[str] = []
    try:
        stop(out=lambda s: None)
        ok = start_with_app(project, port, data, run, said.append)
    except Stop as e:
        ok = False
        said = [str(e)]
    except Exception as e:
        note(state="failed", text=f"The service didn't start again: {unexpected(e)}. Open Shot Library yourself.")
        raise
    if not ok:
        note(state="failed", text="\n".join(said))
        return 1
    record.unlink(missing_ok=True)
    return 0


def autostart(action: str, out=print, run=subprocess.run) -> int:
    """Start at login through launchd. Off until the user turns it on."""
    p = agent_path()
    domain = f"gui/{os.getuid()}"
    if action == "status":
        out("Start at login is on." if p.exists() else "Start at login is off.")
        return 0
    if action == "on":
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(agent_plist())
        r = run(["/bin/launchctl", "bootstrap", domain, str(p)], check=False, capture_output=True, encoding="utf-8",
                errors="replace")
        # launchctl refuses an agent that is loaded already, with the same code as other errors: then it is in place.
        loaded = r.returncode == 0 or run(["/bin/launchctl", "print", f"{domain}/{AGENT_LABEL}"], check=False,
                                          capture_output=True).returncode == 0
        if loaded:
            head = "Start at login is on: the service will start by itself, without opening the browser."
        else:
            said = [x.strip() for x in (r.stderr or r.stdout or "").splitlines() if x.strip()]
            why = said[-1] if said else f"exit code {r.returncode}"
            head = (f"Start at login is saved, but macOS didn't load it now ({why.rstrip('.')}). The service will "
                    "start by itself at the next login, without opening the browser.")
        out(f"{head} To turn it off: uv run python -m tools.launcher autostart off\n"
            "macOS shows a \"Background Items Added\" notice for it: that is this setting. If you switch it off in "
            "System Settings → General → Login Items, the service doesn't start at login.\n"
            "It starts without Shot Library, so macOS may not let it read a films folder on an external drive: "
            "downloading a shot then fails with \"Operation not permitted\". If that happens, turn start at login off "
            f"and add {APPS_DIR}/{APP} to System Settings → General → Login Items instead. It has the access, "
            "and it opens the browser too.")
        return 0
    if p.exists():
        run(["/bin/launchctl", "bootout", domain, str(p)], check=False, capture_output=True)
        p.unlink()
    out("Start at login is off.")
    return 0


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m tools.launcher", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    st = sub.add_parser("start")
    # The Shot Library program, with the place where it lies; --app with no value: the program does not name its place.
    st.add_argument("--app", nargs="?", const="", default=None, help=argparse.SUPPRESS)
    sub.add_parser("stop")
    sub.add_parser("status")
    i = sub.add_parser("install")
    i.add_argument("--force", action="store_true", help="build the program again even if it is in place")
    u = sub.add_parser("update")
    u.add_argument("--record", action="store_true", help=argparse.SUPPRESS)      # the Settings tab
    u.add_argument("--fetched", action="store_true", help=argparse.SUPPRESS)     # the new version goes on
    sub.add_parser("restart")                                                    # the Settings tab
    a = sub.add_parser("autostart")
    a.add_argument("action", choices=["on", "off", "status"])
    args = p.parse_args(argv)
    try:
        if args.command == "start":
            code = start() if args.app is None else start_from_app(app=args.app)
        elif args.command == "stop":
            code = stop()
        elif args.command == "restart":
            code = restart()
        elif args.command == "status":
            code = status()
        elif args.command == "install":
            code = install(force=args.force)
        elif args.command == "update":
            if args.record:
                code = update_for_settings(args.fetched)
            else:
                def again() -> int:
                    os.execv(sys.executable, [sys.executable, "-m", "tools.launcher", "update", "--fetched"])

                code = update(progress=lambda s: print(s, file=sys.stderr, flush=True), fetched=args.fetched, again=again)
        else:
            code = autostart(args.action)
    except Stop as e:
        print(str(e), file=sys.stderr)
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    main()
