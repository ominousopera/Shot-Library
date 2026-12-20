"""Your Vimeo cookie, for Vimeo videos that yt-dlp gets only after a sign-in.

  uv run python -m tools.vimeo_cookie set      paste the value of your vimeo cookie (it isn't shown)
  uv run python -m tools.vimeo_cookie status   say whether it is set and since when (never the value)
  uv run python -m tools.vimeo_cookie remove   delete it, with any copy a crash left in the service's run folders

The cookie is optional. Without it such a video gives no frames and can't be downloaded; Claude picks it by
title, author and cover. With it the service tries such a video once more, signed in to Vimeo as you, so Vimeo
sees those requests as yours. It goes only to Vimeo, only in yt-dlp runs for such videos. The file is
vimeo-cookie.txt in the data folder, readable by you only. The service picks up a new cookie with the next video;
no restart is needed.
"""

from __future__ import annotations

import argparse
import getpass
import sys
from datetime import datetime
from pathlib import Path

from server import vimeocookie as vc

from .common import Stop, load_settings

HOW = """To copy your Vimeo cookie: in Chrome, signed in to Vimeo, open vimeo.com, then
View → Developer → Developer Tools → Application → Cookies → https://vimeo.com.
Click the row named vimeo and copy its Value. Paste it here and press Return; it isn't shown.
"""


def data_dir() -> Path:
    d = load_settings().data_dir
    if not d.is_dir():
        raise Stop(f"The data folder {d} doesn't exist. Check data_dir in settings.local.toml.")
    return d


def cmd_set(d: Path, ask=None, out=sys.stdout) -> int:
    """ask: reads the value; None means the user pastes it into their own Terminal (hidden input). Without a
    terminal getpass would read whatever another program pipes in, so then nothing is read and nothing saved."""
    if ask is None:
        if not sys.stdin.isatty():
            raise Stop("The command isn't running in Terminal, so it can't ask for the cookie. Run "
                       "uv run python -m tools.vimeo_cookie set in your own Terminal window and paste the value "
                       "there. Nothing was saved.")
        ask = getpass.getpass
    out.write(HOW)
    out.flush()
    try:
        value = ask("Value: ").strip()
    except (EOFError, KeyboardInterrupt):
        raise Stop("Nothing was saved.") from None
    if not value:
        raise Stop("Nothing was pasted, so nothing was saved.")
    if not vc.valid(value):
        raise Stop("That doesn't look like the value of the vimeo cookie: it is one piece of text without spaces, "
                   "quotes, commas or semicolons. Nothing was saved. Copy the Value again and run the same command.")
    p = vc.write(d, value)
    print(f"Vimeo cookie saved to {p}; only you can read the file.")
    return 0


def cmd_status(d: Path) -> int:
    at = vc.set_at(d)
    print(f"Vimeo cookie: set on {datetime.fromtimestamp(at):%Y-%m-%d}." if at is not None else "Vimeo cookie: not set.")
    return 0


def cmd_remove(d: Path) -> int:
    print("Vimeo cookie removed." if vc.remove(d) else "There was no Vimeo cookie to remove.")
    return 0


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m tools.vimeo_cookie", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("set", help="paste the value of your vimeo cookie (it isn't shown)")
    sub.add_parser("status", help="say whether the cookie is set and since when")
    sub.add_parser("remove", help="delete the cookie")
    a = p.parse_args(argv)
    try:
        d = data_dir()
        code = {"set": cmd_set, "status": cmd_status, "remove": cmd_remove}[a.command](d)
    except Stop as e:
        sys.exit(str(e))
    except OSError as e:
        sys.exit(f"The Vimeo cookie file can't be written or read: {e.strerror or e}. Check the data folder.")
    sys.exit(code)


if __name__ == "__main__":
    main()
