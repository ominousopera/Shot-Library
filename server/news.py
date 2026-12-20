"""Whether a newer Shot Library is out, for the dot on the Settings tab and the list of changes inside it.

Once a day, while a page of the service is open, one request for CHANGELOG.md of the public repository on GitHub: its
first version heading is the newest version, the lines under it say what changed. Nothing about the person or the
library goes out. Only copies that get their versions from that repository ask: a clone of it or its ZIP. A fork and a
working copy have nothing to compare with. Update (tools/launcher.py) gets the new version, this module only tells.

[updates] check = false in settings.toml turns the question off.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from tools import launcher
from tools.common import PROJECT, read_json, write_json

from .archive import USER_AGENT, allowed, urllib_transport
from .downloader import newer
from .text import clean

log = logging.getLogger("uvicorn.error")

HOST = "raw.githubusercontent.com"
NEWS_URL = f"https://{HOST}/{launcher.PUBLIC_REPO.removeprefix('https://github.com/')}/main/CHANGELOG.md"
EVERY = 24 * 3600          # seconds between two questions, after an answer or none
TIMEOUT = 20.0
MAX_BYTES = 500_000
MAX_LINES = 12             # changes shown, the newest version first
MAX_CHARS = 400            # of one change
HEADING = re.compile(r"##\s+v?(\d{1,4}\.\d{1,4}\.\d{1,4})\s*$")   # the whole line: ## 1.0.1-beta is not 1.0.1
LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")


@dataclass
class Settings:
    """The [updates] section of settings.toml. check = false: the service never asks GitHub for a new version."""
    check: bool = True

    @classmethod
    def from_toml(cls, t: dict) -> "Settings":
        unknown = set(t) - {"check"}
        if unknown:
            raise ValueError(f"[updates]: unknown keys {', '.join(sorted(unknown))}; the only key is check")
        check = t.get("check", True)
        if not isinstance(check, bool):
            raise ValueError(f"[updates] check: needs true or false, got {check!r}")
        return cls(check=check)


def versions(text: str) -> list[tuple[str, list[str]]]:
    """[(version, its changes)] of a changelog, in the order of the file. Changes are the list items, as plain text."""
    found: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        if line.startswith("#"):
            m = HEADING.match(line)
            if m:
                found.append((m[1], []))
        elif found and line.startswith(("- ", "* ")):
            found[-1][1].append(line[2:])
        elif found and found[-1][1] and line.startswith("  ") and line.strip():
            found[-1][1][-1] += f" {line.strip()}"          # an item that goes on in the next line
    return [(v, [x for x in (plain(i) for i in items) if x]) for v, items in found]


def plain(item: str) -> str:
    s = LINK.sub(r"\1", item).replace("`", "").replace("**", "")
    s = " ".join(clean(s).split())
    return s if len(s) <= MAX_CHARS else s[:MAX_CHARS - 1].rstrip() + "…"


def since(found: list[tuple[str, list[str]]], current: str) -> dict | None:
    """The newest version and the changes since the current one; None when the current one is the newest."""
    new = [(v, items) for v, items in found if newer(v, current)]
    if not new:
        return None
    latest = max(new, key=lambda x: tuple(map(int, x[0].split("."))))[0]
    return {"version": latest, "changes": [i for _, items in new for i in items][:MAX_LINES]}


class News:
    """data: the data folder; what GitHub said last is in news.json there."""

    def __init__(self, data: Path, settings: Settings | None = None, project: Path = PROJECT,
                 transport=urllib_transport, spawn=None):
        self.record, self.settings, self.project = data / "news.json", settings or Settings(), project
        self.transport = transport
        self.spawn = spawn or (lambda f: threading.Thread(target=f, name="news", daemon=True).start())
        self.lock = threading.Lock()
        self._ours: bool | None = None
        self._not_before = 0.0            # when news.json can't be written, the next question waits here

    @classmethod
    def from_settings(cls, data: Path) -> "News":
        from .config import load

        return cls(data, Settings.from_toml(load().get("updates", {})))

    def ours(self) -> bool:
        """Whether new versions of this copy come from the public repository."""
        if self._ours is None:
            self._ours = launcher.from_public_repo(self.project)
        return self._ours

    def maybe_ask(self) -> None:
        """Asks GitHub in the background if the last question was over a day ago."""
        if not self.settings.check or not self.due() or not self.lock.acquire(blocking=False):
            return
        try:
            self.spawn(self._ask)
        except RuntimeError:                  # no thread to spare: the next page asks again
            self.lock.release()

    def due(self) -> bool:
        if time.time() < self._not_before:
            return False
        next_at = read_json(self.record).get("next_at")
        # A time too far ahead was written under a wrong clock: without the check the service would stay silent.
        return not isinstance(next_at, (int, float)) or not time.time() < next_at <= time.time() + EVERY

    def _ask(self) -> None:
        """Runs with the lock held and releases it."""
        try:
            if not self.ours():
                write_json(self.record, {"next_at": time.time() + EVERY})
                return
            d = read_json(self.record)
            try:
                found = self.fetch()
            except (ConnectionError, TimeoutError, OverflowError, ValueError) as e:
                log.info("news: the list of versions didn't come: %s", str(e)[:200])
                write_json(self.record, {**d, "next_at": time.time() + EVERY})
                return
            write_json(self.record, {"next_at": time.time() + EVERY, "versions": found})
        except OSError as e:
            self._not_before = time.time() + EVERY
            log.info("news: news.json wasn't written: %s", e)
        finally:
            self.lock.release()

    def fetch(self) -> list[tuple[str, list[str]]]:
        if not allowed(NEWS_URL, (HOST,)):
            raise ValueError("the address isn't GitHub's")
        # The transport follows no redirects, so a 200 comes from HOST itself.
        r = self.transport("GET", NEWS_URL, None, {"User-Agent": USER_AGENT, "Accept": "text/plain"}, TIMEOUT, MAX_BYTES)
        if r.status != 200:
            raise ConnectionError(f"HTTP {r.status}")
        found = versions(r.body.decode("utf-8", "replace"))
        if not found:
            raise ValueError("no version in the answer")
        return found

    def latest(self, current: str) -> dict | None:
        """{version, changes} when a newer version than current is out."""
        if not self.settings.check:
            return None
        found = read_json(self.record).get("versions")
        if not isinstance(found, list):
            return None
        try:
            return since([(str(v), [str(i) for i in items]) for v, items in found], current)
        except (TypeError, ValueError):
            return None
