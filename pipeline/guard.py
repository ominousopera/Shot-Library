"""Memory guard for long pipeline runs: process memory, swap and free disk space.

  caffeinate -i uv run python -m pipeline.guard -- uv run python -m pipeline all

The guard runs the command as its own process group and writes its output to the log
(--log, by default logs/guard.log in data_dir); the Terminal gets the start, a stop and the result.
data_dir comes from the settings the command uses: its own --settings if it has one, otherwise
SHOTS_SETTINGS or settings.toml with settings.local.toml, as for the pipeline.
Every 2 seconds it checks the memory of every process of the command (as top reports it,
including GPU memory on a Mac), swap and free space on the disk with data/, and writes a line
to the log once a minute. The peak in the result is the one macOS keeps for each process, so a
spike between two checks counts too. It stops the whole run if:
  * one process uses more than --proc-mb (default 14000 MB);
  * swap grew by more than --swap-gb since the start (default 4 GB);
  * less than --min-free-gb is free on the disk (default 30 GB).
Ctrl+C, a closed Terminal window or a stop request (SIGINT, SIGHUP, SIGTERM) stops the whole run too,
so the command never goes on unwatched. With --with-parent the run also stops when the program that started
the guard is gone (the service watching a video was killed or crashed): nothing is left running for hours.
Exit code: the command's own, or 3 if the guard stopped it.

Normal steps fit under 14000 MB: frame vectors take about 5 GB with the Base model and up to about 11.8 GB
with So400m (the peak differs between identical runs), the other steps less. A step gives its
model's memory back to the system before the next model loads.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

# Text recognition on macOS can leak memory and bring the whole Mac down, so long runs go under this guard.
# The 14000 MB limit leaves room for a normal embed run (see the module docstring).
# Checks run every 2 s: with sparser checks a short memory spike, such as during a quick index build,
# falls between them. One top call costs about 0.25 s of CPU.
CHECK_SECONDS = 2
LOG_SECONDS = 60
STOPPED = 3
PROC_MB = 14000     # default memory limit for one process, MB (see above)
STOP_SIGNALS = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)
LOG_LIMIT = 50 * 2**20   # the default log above this size is moved to guard.log.1 at the start, replacing the older one
SWAP_HINT = ("The Mac ran short of memory. Close other programs and run the same command again: finished work is "
             "skipped. If it stops again, switch to the smaller Base model: add [model] with "
             'name = "siglip2-base-256" to settings.local.toml (GUIDE.md, Search model).')
PROC_HINT = ("Run the same command again: finished work is skipped. If it stops at the same step again and this Mac "
             "has 32 GB of memory or more, raise the limit by putting --proc-mb 16000 right after pipeline.guard. "
             'With less memory, switch to the smaller Base model: add [model] with name = "siglip2-base-256" to '
             "settings.local.toml (GUIDE.md, Search model).")


def swap_used_mb() -> float:
    out = subprocess.run(["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True).stdout
    m = re.search(r"used = ([\d.]+)([MG])", out)
    if not m:
        return 0.0
    return float(m.group(1)) * (1024 if m.group(2) == "G" else 1)


def _mb(text: str) -> float:
    m = re.match(r"([\d.]+)([BKMGT])?", text.strip())
    if not m:
        return 0.0
    k = {"B": 1 / 2**20, "K": 1 / 1024, "M": 1, "G": 1024, "T": 2**20}[m.group(2) or "B"]
    return float(m.group(1)) * k


def tree_memory(root: int) -> dict[int, tuple[str, float]]:
    """Processes under root (root included): pid -> (name, memory in MB). The memory is the process footprint
    macOS keeps (footprint_mb), the count top's MEM column shows; top's own figure is used only when the footprint
    can't be read, since top rounds 10 GB and more to whole gigabytes."""
    out = subprocess.run(["top", "-l", "1", "-stats", "pid,ppid,mem,command"],
                         capture_output=True, text=True).stdout
    rows = {}
    started = False
    for line in out.splitlines():
        if line.startswith("PID"):
            started = True
            continue
        parts = line.split(None, 3)
        if not started or len(parts) < 4 or not parts[0].isdigit():
            continue
        rows[int(parts[0])] = (int(parts[1]), _mb(parts[2]), parts[3].strip())
    keep, todo = {}, [root]
    while todo:
        p = todo.pop()
        if p in rows and p not in keep:
            keep[p] = (rows[p][2], footprint_mb(p)[0] or rows[p][1])
            todo += [c for c, r in rows.items() if r[0] == p]
    return keep


_libproc = None
RUSAGE_INFO_V4 = 4
# struct rusage_info_v4 (<sys/resource.h>): 16 bytes of ri_uuid, then uint64_t fields; ri_phys_footprint is the
# 8th of them and ri_lifetime_max_phys_footprint the 29th. The whole struct is 296 bytes; the buffer is larger.
_NOW_FIELD = 2 + 7
_PEAK_FIELD = 2 + 28


def footprint_mb(pid: int) -> tuple[float, float]:
    """Memory of the process now and its peak over its whole life, MB, as macOS itself tracks them
    (proc_pid_rusage: ri_phys_footprint and ri_lifetime_max_phys_footprint). It is the count top's MEM column
    shows, GPU memory included, to the megabyte. (0, 0) if it can't be read (the process has already exited,
    not macOS)."""
    global _libproc
    try:
        if _libproc is None:
            _libproc = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib")
        buf = (ctypes.c_uint64 * 64)()
        if _libproc.proc_pid_rusage(ctypes.c_int(pid), ctypes.c_int(RUSAGE_INFO_V4), ctypes.byref(buf)) != 0:
            return 0.0, 0.0
        return buf[_NOW_FIELD] / 2**20, buf[_PEAK_FIELD] / 2**20
    except (OSError, AttributeError):
        return 0.0, 0.0


def peak_mb(pid: int) -> float:
    """Peak memory of the process over its whole life, MB (footprint_mb): no gaps between checks. 0 if it can't
    be read: then the peak comes from the checks."""
    return footprint_mb(pid)[1]


def command_settings(cmd: list[str]) -> Path | None:
    """The settings file the command gives with --settings (both "--settings FILE" and "--settings=FILE"), or None.
    A relative path is taken from the current folder, which the command shares with the guard."""
    for i, arg in enumerate(cmd):
        if arg == "--settings" and i + 1 < len(cmd):
            return Path(cmd[i + 1])
        if arg.startswith("--settings="):
            return Path(arg.removeprefix("--settings="))
    return None


def settings_data_dir(settings: Path | None = None) -> Path:
    """data_dir from the settings the command uses (load_config: settings, else SHOTS_SETTINGS or settings.toml with
    settings.local.toml), not the data folder in the current folder: otherwise a custom data_dir would make the
    guard fail with FileNotFoundError, and a command with its own --settings would get its log and free-space
    check in another library's folder."""
    from .config import load_config

    return load_config(settings).data_dir


def data_problem(data: Path, settings: Path | None = None) -> str | None:
    """Why the data folder from the settings can't take the guard's log, or None. The guard doesn't create the
    folder: a typo in data_dir would otherwise start a new library elsewhere. settings: the command's --settings."""
    from server.config import data_folder_problem

    return data_folder_problem(data, "the memory guard", settings)


class Interrupted(Exception):
    """The guard got one of STOP_SIGNALS; the signal name is the message."""


def on_signal(signum, frame) -> None:
    for s in STOP_SIGNALS:      # a second Ctrl+C doesn't cut the stop of the group short
        signal.signal(s, signal.SIG_IGN)
    raise Interrupted(signal.Signals(signum).name)


def show(line: str) -> None:
    """A line to the terminal. After the Terminal window is closed there is nowhere to print, and the guard
    still has to stop the command and finish its log."""
    try:
        print(line, flush=True)
    except OSError:
        pass


def existing(path: Path) -> Path:
    """Nearest existing folder of a --disk path that isn't there yet."""
    p = path.absolute()
    while not p.exists() and p != p.parent:
        p = p.parent
    return p


def stop_group(child: subprocess.Popen, wait: float = 30) -> None:
    """Stops the command's process group: SIGTERM, then SIGKILL after wait seconds. A group that exited on its
    own between the check and the stop is not an error: otherwise the guard would end with a traceback instead
    of its summary line. macOS says so with PermissionError while the ended command waits to be collected."""
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    try:
        child.wait(wait)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def last_output_line(log: Path, start: int) -> str:
    """Last line of the command's output (not the guard's) in the log after position start."""
    try:
        with open(log, "rb") as f:
            f.seek(start)
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    lines = [x.strip() for x in text.splitlines() if x.strip() and not x.startswith("[guard]")]
    return lines[-1] if lines else ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m pipeline.guard", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--log", type=Path, default=None,
                    help="log for the command's output (default: logs/guard.log in data_dir of the settings the "
                         "command uses)")
    ap.add_argument("--proc-mb", type=float, default=PROC_MB, metavar="MB",
                    help=f"stop when one process uses more memory than this, in MB (default {PROC_MB})")
    ap.add_argument("--swap-gb", type=float, default=4.0, metavar="GB",
                    help="stop when swap grows by more than this since the start, in GB (default 4)")
    ap.add_argument("--min-free-gb", type=float, default=30.0, metavar="GB",
                    help="stop when less than this is free on the disk, in GB (default 30)")
    ap.add_argument("--disk", type=Path, default=None,
                    help="where to check free space (default: data_dir from the settings)")
    ap.add_argument("--with-parent", action="store_true",
                    help="stop the command when the program that started the guard exits")
    ap.add_argument("cmd", nargs=argparse.REMAINDER, help="the command to run, after --")
    a = ap.parse_args(argv)
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
    if not cmd:
        ap.error("no command after --")
    if a.log is None or a.disk is None:
        from .config import SETTINGS_ERRORS, settings_message

        settings = command_settings(cmd)
        try:
            data = settings_data_dir(settings)
        except SETTINGS_ERRORS as e:    # no log is written: without the settings there is no data folder for it
            print(f"[guard] Not started. {settings_message(e, settings)}", file=sys.stderr, flush=True)
            return 2
        problem = data_problem(data, settings)
        if problem:
            print(f"[guard] Not started: {problem}", file=sys.stderr, flush=True)
            return 2
        a.disk = a.disk or data
        if a.log is None:
            a.log = data / "logs" / "guard.log"
            try:
                if a.log.stat().st_size > LOG_LIMIT:
                    os.replace(a.log, a.log.with_name(a.log.name + ".1"))
            except OSError:            # no log yet
                pass
    a.disk = existing(a.disk)
    a.log.parent.mkdir(parents=True, exist_ok=True)
    log = open(a.log, "a", buffering=1, encoding="utf-8")
    old_handlers = {s: signal.signal(s, on_signal) for s in STOP_SIGNALS}
    try:
        return _run(a, cmd, log)
    except Interrupted as e:    # before the command started or after it ended: there is nothing to stop
        show(f"[guard] Stopped by {e} while no command was running.")
        return STOPPED
    finally:
        for s, h in old_handlers.items():
            signal.signal(s, h)
        log.close()


def _run(a, cmd: list[str], log) -> int:
    def say(text: str, terminal: bool = False) -> None:
        line = f"[guard] {datetime.now():%H:%M:%S} {text}"
        log.write(line + "\n")
        if terminal:            # to the terminal: start, stop and result; the rest goes only to the log
            show(line)

    swap0 = swap_used_mb()
    free = shutil.disk_usage(a.disk).free / 2**30
    say(f"start, swap {swap0:.0f} MB, free {free:.1f} GB, limit per process {a.proc_mb:.0f} MB: "
        + " ".join(cmd))
    show(f"[guard] The output goes to {a.log}. To watch it: tail -f {shlex.quote(str(a.log))}")
    if free < a.min_free_gb:
        say(f"not starting: only {free:.1f} GB free on the disk with {a.disk}, and the guard needs {a.min_free_gb:g} GB. "
            f"Free up {math.ceil(a.min_free_gb - free)} GB or more there and run the same command again.", True)
        return STOPPED
    log.flush()
    start_pos = a.log.stat().st_size
    t0 = time.monotonic()
    peaks: dict[str, float] = {}
    reason = None
    child = None
    parent = os.getppid()       # with --with-parent: another parent (launchd) means the one that started us is gone
    try:
        child = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        last_log = time.monotonic()
        while child.poll() is None:
            time.sleep(CHECK_SECONDS)
            if child.poll() is not None:
                break
            mem = tree_memory(child.pid)
            for pid, (name, mb) in mem.items():  # peak: what is seen now or the process peak as the system counts it
                peaks[name] = max(peaks.get(name, 0.0), mb, peak_mb(pid))
            swap = swap_used_mb()
            free = shutil.disk_usage(a.disk).free / 2**30
            big = max(mem.values(), key=lambda x: x[1], default=("", 0.0))
            now = time.monotonic()
            hint = ""
            if a.with_parent and (os.getppid() != parent or parent == 1):
                reason = "the program that started the guard is gone"
            elif big[1] > a.proc_mb:
                reason = f"process {big[0]} uses {big[1]:.0f} MB, limit {a.proc_mb:.0f}"
                hint = PROC_HINT
            elif swap - swap0 > a.swap_gb * 1024:
                reason = f"swap grew by {swap - swap0:.0f} MB, limit {a.swap_gb * 1024:.0f}"
                hint = SWAP_HINT
            elif free < a.min_free_gb:
                reason = f"{free:.1f} GB free on the disk with {a.disk}, less than {a.min_free_gb:g} GB"
                hint = "Free up space on that disk and run the same command again: finished work is skipped."
            if reason or now - last_log >= LOG_SECONDS:
                last_log = now
                say(f"{now - t0:6.0f} s memory {sum(m for _, m in mem.values()):.0f} MB "
                    f"(top {big[0][:20]} {big[1]:.0f}), swap {swap:.0f} MB ({swap - swap0:+.0f}), "
                    f"free {free:.1f} GB")
            if reason:
                say(f"STOPPED: {reason}", True)
                if hint:
                    say(hint, True)
                stop_group(child)
                break
    except Interrupted as e:
        reason = f"the guard got {e}"
        say(f"STOPPED: {reason}. The command is stopped too. Run the same command again to continue: finished "
            "work is skipped.", True)
        if child is not None:
            stop_group(child)
    code = child.wait() if child is not None else STOPPED
    tops = ", ".join(f"{k[:24]} {v:.0f}" for k, v in sorted(peaks.items(), key=lambda x: -x[1])[:4])
    say(f"finished in {time.monotonic() - t0:.0f} s, exit code {code}, peak memory by process, MB: {tops}; "
        f"swap {swap_used_mb():.0f} MB", True)
    log.flush()
    last = last_output_line(a.log, start_pos)
    if last:                    # the command's own result or stop reason, repeated where it is easy to find
        line = f"[guard] The command's last line: {last}"
        log.write(line + "\n")
        show(line)
    return STOPPED if reason else code


if __name__ == "__main__":
    sys.exit(main())
