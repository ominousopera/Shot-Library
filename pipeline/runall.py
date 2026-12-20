"""Full run with one command: prepare, cut, subs, embed, recut, index.

Run: uv run python -m pipeline all [--only HASH ...] [--until STEP] [--settings file]

--until stops the run after the named step: for example, --until cut does
only prepare and cut and leaves the vectors and the index alone.

Each step skips what is done, so an interrupted run continues with the same
command: an unfinished film starts again from the step where it was
interrupted. Progress is printed to the terminal and written to data/logs/pipeline.log;
the time per step and per film is appended to data/reports/run-all.json, which keeps the last 50 runs.

prepare, cut and embed go one film at a time, so the time of each is visible; embed loads each model once
for all films. recut works on all selected films at once. index always builds the index from all films
in the films.csv catalog, not only from --only: the index is replaced as a whole,
and an index of one film would drop the rest of the library from search. If [model] selects something other
than Base, embed computes the vectors of both models (the cut uses Base), and before index the search model's
vectors are computed for the frames of the new shots that recut added.

While a run works, another one on the same data folder doesn't start, neither all nor a single step: it says so and
exits. The lock is data/logs/pipeline.lock, held with flock, so the system releases it however the run ends, a crash
included. A single step takes it in __main__.py, all takes it here for all its steps.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path

from .config import Config
from .films import FilmEntry, names
from .shots import count

log = logging.getLogger("pipeline")

STEPS = ("prepare", "cut", "subs", "embed", "recut", "index")
LOCK_NAME = "pipeline.lock"
KEEP_RUNS = 50        # runs kept in data/reports/run-all.json


def steps_until(until: str | None) -> tuple[str, ...]:
    """Steps from the start up to until, inclusive."""
    if until is None:
        return STEPS
    if until not in STEPS:
        raise ValueError(f"no step {until}, steps are: {', '.join(STEPS)}")
    return STEPS[:STEPS.index(until) + 1]


def _say(text: str) -> None:
    line = f"[{datetime.now():%H:%M:%S}] {text}"
    print(line, flush=True)
    log.info(text)


def absent_films(cfg: Config, conn, entries: list[FilmEntry]) -> list[FilmEntry]:
    """Films in films.csv that are not in the films folder and were never processed (no finished
    proxy). Their steps are skipped with one line in the summary instead of a "file not found" line per film:
    a films.csv that lists many films missing from the folder would otherwise flood the output. A film with a
    finished proxy stays in the run: its steps after prepare work from the proxy, and prepare will say the
    original is missing."""
    from . import db
    from .films import locate

    out = []
    for e in entries:
        if locate(cfg.films_dir, e.filename) is not None:
            continue
        row = db.get_film(conn, e.file_hash)
        if row and row["proxy_time_check"]:
            continue
        out.append(e)
    return out


def missing_models(cfg: Config, steps: tuple[str, ...]) -> list[Path]:
    """Model files without which the steps won't pass: checked before any work, so the run doesn't make
    proxies and print an error for every film, but says one thing at the end.
    Only that the files exist; checksums are checked on load."""
    from server.models import TOKEN_TABLE, TOKENIZER

    from .detect import params_for
    from .transnet_onnx import MODEL_PATH

    need = []
    if "cut" in steps and params_for(cfg.detector, "").transnet:
        need.append(MODEL_PATH)
    if "embed" in steps or "recut" in steps:
        for spec in cfg.models_needed:
            need += [cfg.data_dir / spec.source_dir / name for name in spec.source_files]
    m = cfg.model
    if "index" in steps and (cfg.attrs or cfg.dialog or m.bw_level is not None):    # what attrs.py and dialog.py encode
        need += [cfg.data_dir / m.onnx_dir / name for name in (TOKENIZER, TOKEN_TABLE, f"text.{m.text_variant}.onnx")]
    return [p for p in dict.fromkeys(need) if not p.is_file()]


def models_message(cfg: Config, missing: list[Path]) -> str:
    """One line about missing model files: what is missing and which command installs it."""
    from server import models

    models_dir = cfg.data_dir / "models"
    groups: dict[str, int] = {}
    so400m = False
    weights = False
    for p in missing:
        if not p.is_relative_to(models_dir):
            weights = True        # transnetv2.onnx is in the repository, in pipeline/weights
            continue
        rel = p.relative_to(models_dir)
        so400m |= rel.parts[0] in (models.SO400M.source_dir.removeprefix("models/"),
                                   models.SO400M.onnx_dir.removeprefix("models/"))
        key = rel.parts[0] + ("/" if len(rel.parts) > 1 else "")
        groups[key] = groups.get(key, 0) + 1
    parts = []
    if groups:
        what = "; ".join(k if not k.endswith("/") else f"{k} ({n} {'file' if n == 1 else 'files'})"
                         for k, n in groups.items())
        install = models.install_command(models.SO400M if so400m else None)
        parts.append(f"model files are missing in {models_dir}: {what}. Install them with: {install}")
    if weights:
        from .transnet_onnx import RESTORE

        parts.append(f"the cutting model pipeline/weights/transnetv2.onnx is missing from the project folder. {RESTORE}")
    return f"Films not processed: {'; '.join(parts)}. Then run the same command again."


def _without_proxy(cfg: Config, entries: list[FilmEntry]) -> set[str]:
    """Hashes of the films that have no finished proxy. A film whose original is missing but whose proxy is
    done keeps going: its later steps work from the proxy."""
    from . import db

    conn = db.connect(cfg.db_path)
    try:
        out = set()
        for e in entries:
            row = db.get_film(conn, e.file_hash)
            if not (row and row["proxy_time_check"]):
                out.add(e.file_hash)
        return out
    finally:
        conn.close()


def _step_prepare(cfg, entry) -> str:
    from .prepare import run

    (res,) = run(cfg, [entry])
    return res.status


def _step_cut(cfg, entry) -> str:
    from .cut import run

    (res,) = run(cfg, [entry])
    return res.status


def _step_subs_all(cfg, entries) -> int:
    from .subs import run
    return run(cfg, entries)


def _step_embed_all(cfg, entries, on_film) -> dict[str, list[str]]:
    from .embed import run

    return run(cfg, entries, on_film)


def _step_recut(cfg, entries) -> int:
    """recut, then the memory of its model goes back to the system before the next step. Returns the number of
    films that failed."""
    from .embed import release_torch
    from .recut import run

    try:
        report = run(cfg, entries, apply=True)
    finally:
        release_torch()
    return len((report or {}).get("errors", []))


def _embed(cfg, entries, left_out, k, total, record, failed, save) -> int:
    """The embed step of all films: each model is loaded once (embed.run), so the run doesn't pile up a model
    load per film. Returns the number of films with an error."""
    todo = [e for e in entries if e.file_hash not in left_out]
    numbers = {e.file_hash: i for i, e in enumerate(entries, 1)}
    n = len(entries)
    clock = {"film": None, "t": time.monotonic()}
    spent: dict[str, float] = {}

    def on_film(i, e):
        now = time.monotonic()
        if clock["film"] is not None:
            spent[clock["film"]] = spent.get(clock["film"], 0.0) + now - clock["t"]
        clock["film"], clock["t"] = e.file_hash, now
        _say(f"step {k}/{total} embed: film {numbers[e.file_hash]}/{n} {e.short_title}")

    t_step = time.monotonic()
    results = _step_embed_all(cfg, todo, on_film) or {}
    if clock["film"] is not None:
        spent[clock["film"]] = spent.get(clock["film"], 0.0) + time.monotonic() - clock["t"]
    errors = 0
    for e in todo:
        statuses = results.get(e.file_hash, [])
        status = "error" if "error" in statuses else ("done" if "done" in statuses else
                                                      (statuses[-1] if statuses else "skipped"))
        record["films"].setdefault(e.file_hash[:8], {"title": e.short_title})["embed"] = {
            "status": status, "seconds": round(spent.get(e.file_hash, 0.0), 1)}
        if status == "error":
            errors += 1
            failed.append(f"{e.short_title} (embed)")
    record["steps"]["embed"] = round(time.monotonic() - t_step, 1)
    save()
    return errors


def hold_lock(cfg: Config):
    """The open lock file, locked for this process. Another run holding it: SystemExit with what to do."""
    cfg.ensure_dirs()
    path = cfg.logs_dir / LOCK_NAME
    f = open(path, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        raise SystemExit(f"Another pipeline run is already working with the data folder {cfg.data_dir}, and two "
                         "runs would get in each other's way. Wait for it to finish, or stop it with Ctrl+C in its "
                         "Terminal window, then run this command again.") from None
    except OSError:                # a file system without locks: the run goes on without one
        pass
    return f


def run(cfg: Config, entries: list[FilmEntry], until: str | None = None,
        catalog: list[FilmEntry] | None = None) -> int:
    """Returns the number of errors. catalog: all films of films.csv, the index is built from them (if not
    given, read from cfg.films_csv)."""
    lock = hold_lock(cfg)
    try:
        return _run(cfg, entries, until, catalog)
    finally:
        lock.close()


def _run(cfg: Config, entries: list[FilmEntry], until: str | None, catalog: list[FilmEntry] | None) -> int:
    from . import db
    from .prepare import setup_logging

    cfg.ensure_dirs()
    setup_logging(cfg)
    started = time.monotonic()
    steps = steps_until(until)
    record = {"started": datetime.now().isoformat(timespec="seconds"), "films": {}, "steps": {},
              "until": steps[-1], "finished": None, "interrupted": False}
    out = cfg.reports_dir / "run-all.json"
    history = []
    if out.is_file():
        try:
            history = json.loads(out.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            history = []
    # Only the last runs are kept: the file is rewritten after every film.
    history = history[-(KEEP_RUNS - 1):] if isinstance(history, list) else []

    def save() -> None:
        part = out.with_suffix(".part.json")        # a full disk must not cut off the records of earlier runs
        part.write_text(json.dumps(history + [record], ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(part, out)

    if catalog is None:
        from .films import read_films_csv

        catalog = read_films_csv(cfg.films_csv)
    conn = db.connect(cfg.db_path)
    try:
        absent = absent_films(cfg, conn, catalog)
    finally:
        conn.close()
    gone = {e.file_hash for e in absent}
    skipped = [e for e in entries if e.file_hash in gone]
    entries = [e for e in entries if e.file_hash not in gone]
    catalog = [e for e in catalog if e.file_hash not in gone]   # they have nothing to give the index
    if skipped:
        log.info("not in the films folder and never processed, skipped: %s",
                 "; ".join(f"{e.file_hash[:8]} {e.filename}" for e in skipped))
        _say(f"{len(skipped)} of {count(len(skipped) + len(entries), 'film')} in {cfg.films_csv.name} aren't in the films "
             f"folder {cfg.films_dir}, skipped (list in {cfg.logs_dir / 'pipeline.log'}). If you renamed files, "
             "uv run python -m pipeline catalog finds them by their hash and puts the new names in films.csv.")
        # A name the pipeline refuses to open (not a path inside the films folder, or a link) needs its own fix.
        from .films import NOT_FOUND, missing_reason

        for e in skipped:
            what, todo = missing_reason(cfg.films_dir, e.filename)
            if what != NOT_FOUND:
                _say(f"{e.short_title}: {what}. {todo}.")
    if not entries:
        raise SystemExit(
            f"Nothing to process: none of the films in {cfg.films_csv.name} is in the films folder {cfg.films_dir}. "
            "Put your films in that folder and add them to the list: uv run python -m pipeline catalog.")
    missing = missing_models(cfg, steps)
    if missing:
        log.info("model files missing: %s", ", ".join(map(str, missing)))
        raise SystemExit(models_message(cfg, missing))

    errors = 0
    failed: list[str] = []
    left_out: set[str] = set()   # films whose prepare failed and that have no finished proxy
    n = len(entries)
    total = len(steps)
    _say(f"run: {count(n, 'film')}, steps {', '.join(steps)}")
    try:
        per_film = (("prepare", _step_prepare), ("cut", _step_cut), ("subs", None), ("embed", None))
        per_film = tuple(x for x in per_film if x[0] in steps)
        for name, fn in per_film:
            k = STEPS.index(name) + 1
            if name == "subs":
                # Text recognition must run before the vectors: the channel mark area is filled in.
                # Recognition runs in several processes at once over all films.
                _say(f"step {k}/{total} subs: all films")
                t0 = time.monotonic()
                n_err = _step_subs_all(cfg, [e for e in entries if e.file_hash not in left_out])
                errors += n_err
                if n_err:
                    failed.append(f"text recognition ({n_err})")
                record["steps"]["subs"] = round(time.monotonic() - t0, 1)
                save()
                continue
            if name == "embed":
                errors += _embed(cfg, entries, left_out, k, total, record, failed, save)
                continue
            t_step = time.monotonic()
            for i, e in enumerate(entries, 1):
                if e.file_hash in left_out:
                    continue
                _say(f"step {k}/{total} {name}: film {i}/{n} {e.short_title}")
                t0 = time.monotonic()
                status = fn(cfg, e)
                sec = round(time.monotonic() - t0, 1)
                record["films"].setdefault(e.file_hash[:8], {"title": e.short_title})[name] = {
                    "status": status, "seconds": sec}
                if status in ("error", "missing"):
                    errors += 1
                    failed.append(f"{e.short_title} ({name})")
                save()
            record["steps"][name] = round(time.monotonic() - t_step, 1)
            save()
            if name == "prepare":
                left_out = _without_proxy(cfg, [e for e in entries
                                                 if record["films"][e.file_hash[:8]]["prepare"]["status"]
                                                 in ("error", "missing")])
                if left_out and len(steps) > 1:
                    # Without a proxy the later steps have nothing to work on, and each would only repeat
                    # "run prepare first" for a film whose prepare has just said what is wrong.
                    _say(f"{len(left_out)} of {count(n, 'film')} left out of the next steps: prepare failed, "
                         "the reason is above")

        if "recut" in steps:
            _say(f"step {STEPS.index('recut') + 1}/{total} recut: all films")
            t0 = time.monotonic()
            n_err = _step_recut(cfg, [e for e in entries if e.file_hash not in left_out])
            errors += n_err
            if n_err:
                failed.append(f"recut ({n_err})")
            record["steps"]["recut"] = round(time.monotonic() - t0, 1)
            save()

        if "index" in steps:
            _say(f"step {STEPS.index('index') + 1}/{total} index: building the search index from all "
                 f"{count(len(catalog), 'film')} in {cfg.films_csv.name}")
            t0 = time.monotonic()
            from .index import run as index
            from server.models import CUT_MODEL

            if cfg.model != CUT_MODEL and "recut" in steps:
                # recut computed Base vectors for the new shots; the search model needs the same frames.
                from .embed import run_model

                res = run_model(cfg, [e for e in entries if e.file_hash not in left_out], cfg.model)
                n_err = sum(1 for v in (res or {}).values() if v == "error")
                errors += n_err
                if n_err:
                    failed.append(f"vectors of new shots ({n_err})")

            broken = index(cfg, catalog) or []
            errors += len(broken)
            failed += [f"{t} (index)" for t in broken]
            record["steps"]["index"] = round(time.monotonic() - t0, 1)
    except KeyboardInterrupt:
        record["interrupted"] = True
        save()
        _say("interrupted. To continue, run the same command: finished work is skipped")
        raise SystemExit(130) from None

    record["finished"] = datetime.now().isoformat(timespec="seconds")
    record["seconds"] = round(time.monotonic() - started, 1)
    save()
    conn = db.connect(cfg.db_path)
    try:
        for e in entries:
            if e.file_hash in left_out:
                continue
            shots = db.get_shots(conn, e.file_hash)
            plain = sum(1 for s in shots if not s["is_black"] and not s["is_transition"])
            black = sum(1 for s in shots if s["is_black"])
            trans = sum(1 for s in shots if s["is_transition"])
            _say(f"{e.short_title}: {count(plain, 'shot')}, {count(black, 'black gap')}, {count(trans, 'dissolve')}")
    finally:
        conn.close()
    m, s = divmod(round(record["seconds"]), 60)
    h, m = divmod(m, 60)
    took = f"{h} h {m} min" if h else f"{m} min {s} s"
    tail = f": {names(failed)}" if failed else ""
    tail += f"; {count(len(skipped), 'film')} from {cfg.films_csv.name} skipped, not in the films folder" if skipped else ""
    _say(f"done in {took}, {count(n, 'film')}, steps up to {steps[-1]}, {count(errors, 'error')}{tail}")
    return errors
