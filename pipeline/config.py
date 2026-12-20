"""Pipeline settings from settings.toml.

Read the same way as the server's (server/config.py, read): the same file (settings.toml or the file from
SHOTS_SETTINGS), the personal settings.local.toml goes on top of settings.toml if it exists, and the
extends line works."""

from __future__ import annotations

import errno
import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path

from server import models

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Config:
    films_dir: Path
    data_dir: Path
    films_csv: Path
    # The [detector] table from settings.toml as is; parsed by detect.params_for.
    detector: dict = field(default_factory=dict, hash=False, compare=False)
    # The [recut] table (second check of the cut by vectors); parsed by recheck.params_for.
    recut: dict = field(default_factory=dict, hash=False, compare=False)
    # The [dialog] table (dialogue shots); parsed by dialog.rule_from_settings.
    dialog: dict = field(default_factory=dict, hash=False, compare=False)
    # The [attrs] table (frame attributes for filters); parsed by attrs.attrs_from_settings.
    attrs: dict = field(default_factory=dict, hash=False, compare=False)
    # The [defect] table (the shot defect model); parsed by defect.load_model.
    defect: dict = field(default_factory=dict, hash=False, compare=False)
    # The [repair] table (second cut pass on saved data); parsed by repair.params_for.
    repair: dict = field(default_factory=dict, hash=False, compare=False)
    # Search model from [model] name (server/models.py): its frame vectors, index and text part.
    # The cut always uses the vectors of models.CUT_MODEL.
    model: models.ModelSpec = models.BASE

    @property
    def index_dir(self) -> Path:
        return self.data_dir / self.model.index_dir

    @property
    def models_needed(self) -> tuple[models.ModelSpec, ...]:
        """Whose frame vectors embed computes: the cut model, and the search model if it is a different one."""
        return (models.CUT_MODEL,) if self.model == models.CUT_MODEL else (models.CUT_MODEL, self.model)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "library.db"

    @property
    def proxies_dir(self) -> Path:
        return self.data_dir / "proxies"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def stats_dir(self) -> Path:
        return self.data_dir / "stats"

    @property
    def thumbs_dir(self) -> Path:
        return self.data_dir / "thumbs"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.proxies_dir, self.tmp_dir, self.reports_dir, self.logs_dir,
                  self.stats_dir, self.thumbs_dir):
            d.mkdir(parents=True, exist_ok=True)


def settings_message(e: Exception, path: Path | None = None) -> str:
    """One line about a settings error: what is wrong and where to fix it (the same for all commands:
    tools.* and python -m pipeline)."""
    if isinstance(e, FileNotFoundError) and path is not None:
        return f"Settings file not found: {path}. Check the path after --settings."
    detail = f"there is no {e.args[0]} line" if isinstance(e, KeyError) else str(e).rstrip(".")
    where = path or os.environ.get("SHOTS_SETTINGS") or f"settings.toml or settings.local.toml in {PROJECT_ROOT}"
    return f"There's an error in the settings: {detail}. Fix it in {where} and run the command again."


def check_values(where: str, values: dict, known: type) -> None:
    """The keys of a settings section and the types of their values, against the field defaults of the dataclass
    that reads the section. A count or a length in seconds can't be negative. Raises ValueError naming the section
    and the key. A text value is left to the dataclass, which knows what it accepts."""
    unknown = set(values) - set(known.__dataclass_fields__)
    if unknown:
        raise ValueError(f"[{where}]: unknown keys {', '.join(sorted(unknown))}")
    for key, value in values.items():
        default = known.__dataclass_fields__[key].default
        number = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        if isinstance(default, bool):
            ok, need = isinstance(value, bool), "true or false"
        elif isinstance(default, int):
            ok, need = number and isinstance(value, int) and value >= 0, "a whole number, 0 or more"
        elif isinstance(default, float):
            seconds = key.endswith("_seconds")
            ok, need = number and not (seconds and value < 0), "a number of seconds, 0 or more" if seconds else "a number"
        else:
            continue
        if not ok:
            raise ValueError(f"[{where}]: {key} must be {need}, not "
                             f"{json.dumps(value, ensure_ascii=False, default=str)}")


# pipeline speech and pipeline captions each take gigabytes of memory, too much for both at once: besides a lock of
# its own, each holds this one while it runs.
MEMORY_LOCK = "speech-captions.lock"


def hold_memory_lock(cfg, other: str):
    """The open lock file shared by speech and captions, locked for this run; other names the command that may
    hold it. Held: SystemExit with what to do."""
    import fcntl

    f = open(cfg.logs_dir / MEMORY_LOCK, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        raise SystemExit(f"uv run python -m pipeline {other} is running on the data folder {cfg.data_dir}, and the two "
                         "commands need too much memory to run together. Wait for it to finish, then run this command "
                         "again.") from None
    except OSError:                # a file system without locks: the run goes on without one
        pass
    return f


def disk_full(err: BaseException) -> bool:
    """The error means there is no space left on the disk: from Python, from SQLite, in the text of ffmpeg's error,
    or from np.save, which says only how much of the array was written. Every film after it would fail the same way,
    so the run stops (full_message)."""
    text = str(err)
    return (os.strerror(errno.ENOSPC) in text or "database or disk is full" in text
            or (isinstance(err, OSError) and err.errno is None and " requested and " in text))


def full_message(folder: Path) -> str:
    return (f"The disk is full, so the run stopped. Free up space on the disk with {folder} and run the same command "
            "again: finished work is skipped.")


SETTINGS_ERRORS = (KeyError, ValueError, TypeError, OSError)   # tomllib.TOMLDecodeError is a ValueError


def load_config(path: Path | None = None) -> Config:
    from server.config import read, settings_path

    # Without --settings the file is found as the server finds it, SHOTS_SETTINGS included: otherwise tools.* commands
    # run with trial settings would use the main data folder.
    # A relative --settings path is taken from the current folder, like a full one: paths in Config are always full.
    path = Path(path or settings_path()).absolute()
    raw = read(path)
    base = path.parent

    def resolve(key: str) -> Path:
        value = raw[key]
        if not isinstance(value, str) or not value.strip():      # an empty path would mean the settings file's folder
            what = "the film list file" if key == "films_csv" else "a folder"
            raise ValueError(f"{key} needs the path of {what} in quotes, and it is "
                             f"{json.dumps(value, ensure_ascii=False, default=str) if value != '' else 'empty'}")
        p = Path(value).expanduser()
        return p if p.is_absolute() else (base / p)

    return Config(
        films_dir=resolve("films_dir"),
        data_dir=resolve("data_dir"),
        films_csv=resolve("films_csv"),
        detector=raw.get("detector", {}),
        recut=raw.get("recut", {}),
        dialog=raw.get("dialog", {}),
        attrs=raw.get("attrs", {}),
        defect=raw.get("defect", {}),
        repair=raw.get("repair", {}),
        model=models.get((raw.get("model") or {}).get("name")),
    )
