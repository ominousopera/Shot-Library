"""Server from Terminal.

  serve                               web server and interface: http://127.0.0.1:8700
                                      (port in [server] of settings.toml; listens on this computer only)
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import stat
import sys
from pathlib import Path

from .config import data_dir
from .search import IndexUnavailable


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m server", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["serve"])
    p.add_argument("--port", type=int, default=None, help="server port, default: [server] port")
    a = p.parse_args()
    if a.port is not None and not 0 < a.port < 65536:
        p.error(f"--port {a.port} won't work, use a number from 1 to 65535")
    serve(a.port)


def close_data_dir(data: Path) -> None:
    """Makes the data folder private to the user running the server: it holds collections, download history,
    shots and database copies, and on a Mac the staff group includes every account. Group and other permissions
    are removed, none are added; the films folder and other folders are left alone. On failure: one line, and
    the server keeps running."""
    try:
        mode = stat.S_IMODE(data.stat().st_mode)
        if mode & 0o077:
            os.chmod(data, mode & 0o700)
    except OSError as e:
        print(f"Note: other users of this Mac can still open the data folder {data} ({e.strerror or e}). "
              "Check that the folder belongs to you.", flush=True)


def open_library(text_encoder=None):
    """Library for serve. Any startup problem gives one plain line instead of a Python traceback: what happened
    and what to do. text_encoder: an encoder to use instead of the model's own (None: the model's)."""
    import tomllib

    from .config import data_folder_problem, films_dir, films_folder_problem
    from .encoders import ModelFileError
    from .library import Library
    from .userdb import UserDBBusyError, UserDBError

    try:
        data = data_dir()
        fd = films_dir()
    except (ValueError, TypeError, OSError, tomllib.TOMLDecodeError) as e:
        sys.exit(f"The service didn't start, there is an error in the settings: {e}")
    problem = data_folder_problem(data)
    if problem:
        sys.exit(f"The service didn't start: {problem}")
    try:
        lib = Library(data, text_encoder=text_encoder)
    except IndexUnavailable as e:
        sys.exit(f"The service didn't start: {e}")
    except ModelFileError as e:
        sys.exit(f"The service didn't start, the model isn't ready: {e}")
    except UserDBError as e:
        sys.exit(f"The service didn't start: {e}")
    except UserDBBusyError:
        sys.exit(f"The service didn't start: another program has {data / 'user.db'} open. Close that program "
                 "and open Shot Library again.")
    except OSError as e:
        sys.exit(f"The service didn't start: can't access {e.filename or data}: {e.strerror or e}. "
                 "Check that the data folder is in place and writable.")
    except (ValueError, TypeError) as e:
        sys.exit(f"The service didn't start, there is an error in the settings: {e}")
    close_data_dir(data)
    problem = films_folder_problem(fd)
    if problem and lib.no_index:   # no films processed yet: only where the folder should be
        print(f"Note: {problem[0]}. {problem[1]}.", flush=True)
    elif problem:
        print(f"Note: {problem[0]}. Search works, but shots can't be downloaded until the folder is there. "
              f"{problem[1]}.", flush=True)
    if lib.no_index:
        print(f"Note: {lib.no_index}", flush=True)
    else:
        lib.behind = lib.index_behind()
        if lib.behind:
            print(f"Note: {lib.behind}", flush=True)
    return lib


def bind_port(host: str, port: int) -> socket.socket:
    """Listening socket, opened before the library loads: a busy port gives one line saying what to do, before
    the ready line. The same socket is then handed to uvicorn.
    It listens at once, so while the library loads the port is seen as taken by a Shot Library server that is
    starting (tools.launcher status, tools.doctor, a second start), not as free. Connections made meanwhile wait
    in the queue and are answered once uvicorn takes the socket."""
    import errno
    import urllib.request

    from .config import settings_file

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)   # host is always 127.0.0.1 (ServerSettings)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
        sock.listen()
    except OSError as e:
        sock.close()
        if e.errno != errno.EADDRINUSE:
            sys.exit(f"The service didn't start: it can't listen on {host}:{port} ({e.strerror or e}). "
                     f"Check [server] port in {settings_file()}.")
        url = f"http://{host}:{port}"
        try:
            with urllib.request.urlopen(f"{url}/api/health", timeout=2) as r:
                ours = json.loads(r.read()).get("service") == "shot-library"
        except (OSError, ValueError, AttributeError):
            ours = False
        if ours:
            sys.exit(f"The service didn't start: Shot Library is already running at {url}. Open that address "
                     "in the browser.")
        if starting(port):
            sys.exit(f"The service didn't start: Shot Library is already starting at {url} (it reads the index "
                     "first). Open that address in the browser in a minute.")
        sys.exit(f"The service didn't start: port {port} is in use by another program. Close that program "
                 f"or change [server] port in {settings_file()}.")
    sock.set_inheritable(True)
    return sock


def starting(port: int) -> bool:
    """A Shot Library server listens on the port but doesn't answer yet: it is still loading the library. The
    listening process is found with lsof and recognized by its command line, as tools.launcher does."""
    from tools.common import is_server, listener

    found = listener(port)
    return found is not None and is_server(found[0])


def serve(port: int | None) -> None:
    import logging

    import uvicorn

    from .app import create_app
    from .config import check, server_settings

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s")
    try:
        # All sections at once, before the index: an error in any gives one line with the key and file (config.check).
        check()
        st = server_settings()
    except (ValueError, TypeError, OSError) as e:
        sys.exit(f"The service didn't start, there is an error in the settings: {e}")
    port = st.port if port is None else port
    sock = bind_port(st.host, port)
    lib = open_library()
    lib.exporter.sources.check_all(lib.index.films)  # in the background: where each film's file is
    # The app first: making it may log (a recreated service.key), and the ready line comes last.
    app = create_app(lib)
    print(f"Shot Library: http://{st.host}:{port}, {len(lib.index)} shots in the index. "
          "Stop: Ctrl+C", flush=True)

    class Server(uvicorn.Server):
        def handle_exit(self, sig, frame):
            try:
                stop_all(service_stops(app, lib))
            finally:
                super().handle_exit(sig, frame)

    config = uvicorn.Config(app, host=st.host, port=port, log_level="warning", access_log=False,
                            proxy_headers=False, server_header=False, timeout_graceful_shutdown=3)
    server = Server(config)
    on_hangup(server)
    server.run(sockets=[sock])


def service_stops(app, lib) -> list[tuple[str, object]]:
    """What stops with the service, in order. Ctrl+C and SIGTERM stop running cuts at once: otherwise shutdown
    would wait for ffmpeg to finish, which takes minutes; the next start removes unfinished files. The programs of
    downloads, still frames and YouTube searches run in sessions of their own, so the server's own signal never
    reaches them: each is stopped here."""
    steps = [("cuts", lib.exporter.stop),
             ("downloads", app.state.downloader.stop),     # yt-dlp and ffmpeg of the Download tab
             ("watch", app.state.watcher.stop),            # a video being watched: its download and pipeline
             ("archive", app.state.archive.stop)]          # a shot file of Moving Image Archive
    for name, part in (("still frames", getattr(app.state, "frames", None)),
                       ("YouTube", getattr(app.state, "youtube", None))):
        stop = getattr(getattr(part, "runner", None), "stop", None)
        if stop is not None:
            steps.append((name, stop))
    return steps


def stop_all(steps) -> None:
    """Runs every stop even when one before it fails: one failure must not leave the rest running."""
    import logging

    for name, stop in steps:
        try:
            stop()
        except Exception:     # noqa: BLE001 - logged, and the next stop still runs
            logging.getLogger("server").exception("stopping %s failed", name)


def on_hangup(server) -> None:
    """SIGHUP (the Terminal window the service runs in was closed) stops the service as SIGTERM does: uvicorn
    handles only SIGINT and SIGTERM, and the default SIGHUP would end it without stopping its programs."""
    import signal

    signal.signal(signal.SIGHUP, lambda sig, frame: server.handle_exit(signal.SIGTERM, frame))


if __name__ == "__main__":
    main()
