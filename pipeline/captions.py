"""Short descriptions of the shots: one plain English line a shot, made on this Mac by a vision-language model.
Command: uv run python -m pipeline captions

Optional, not part of all. It needs the caption model that uv run python -m tools.models captions downloads from its
publisher and converts on this Mac (mlx-vlm, Apple GPU) into data/models/<MODEL.dir>/. Without it this command says
what to run; the rest of the pipeline and the service work without it.

For each film of films.csv that is in the search index of the selected model:
1. The shots come from the index (index.db), so black stretches and dissolves get no caption.
2. Up to FRAMES thumbnails of a shot (data/thumbs, made by cut near its start, middle and end) go to the model in
   one prompt, in time order, so the action is visible. The frames never leave the Mac.
3. The answer is cleaned (one line, no "The image shows", no quotes, no words past MAX_WORDS) and appended to
   data/captions/<hash>.part, one JSON line a shot, as soon as it is made: a stopped film continues with its next
   shot on the next run.
4. The finished film goes to data/captions/<hash>.json.gz in one replace, and the .part is deleted.

A film done with the same VERSION and model is skipped. After a new cut, only the shots whose start or end frame
changed are described again; the others keep their caption. Another VERSION or model describes the whole film again.

The step loads only files that tools.models checked: it compares their SHA-256 before loading and refuses a model
folder with Python or pickle files in it; code from the model's repository is never run (trust_remote_code stays
off), and huggingface_hub works offline (pipeline/__init__.py). Two runs on one data folder would write into one
.part, so a run holds data/logs/captions.lock (flock, released however the run ends). library.db and the index are
only read.
"""

from __future__ import annotations

import fcntl
import gzip
import json
import logging
import os
import re
import signal
import sqlite3
import threading
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .config import disk_full, hold_memory_lock
from .films import FilmEntry

log = logging.getLogger("pipeline")


@dataclass(frozen=True)
class CaptionModel:
    """The caption model: the publisher's weights on huggingface.co at a pinned revision, converted on this Mac by
    mlx-vlm into a model with BITS-bit weights (the vision part stays in 16 bits)."""
    repo: str
    revision: str
    source: dict[str, str]        # the publisher's files tools.models downloads: name -> SHA-256
    bits: int
    group_size: int
    dir: str                      # folder in data/models with the converted model the step loads
    # The converted files: name -> SHA-256. The converter gives the same bytes for the same source files and the
    # pinned mlx-vlm, so tools.models checks its result against these, as it does with the ONNX for the server.
    converted: dict[str, str] = field(default_factory=dict)

    @property
    def id(self) -> str:
        """What a result records: another repository, revision or quantization describes the films again."""
        return f"{self.repo}@{self.revision[:12]}/mlx-{self.bits}bit-g{self.group_size}"

    @property
    def source_dir(self) -> str:
        return f"{self.dir}-source"


MODEL = CaptionModel(
    repo="Qwen/Qwen3.5-4B",
    revision="851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a",
    source={
        "chat_template.jinja": "a4aee8afcf2e0711942cf848899be66016f8d14a889ff9ede07bca099c28f715",
        "config.json": "ddc63e1c717afa86c865bb5e01313d89d72bb53b97ad4a8a03ba8510c0621670",
        "merges.txt": "a9d356d7bdf1ef4949e3e748e95b8e10ad9d4e2e838eddc38a0a7b6b94d1db8d",
        "model.safetensors-00001-of-00002.safetensors": "26a93f066e1916adb13453dae5a0c707c0fbc71299ed98779571a907b8e74c61",
        "model.safetensors-00002-of-00002.safetensors": "cb544bd9bfae93dc59b0f22b292f5933573854a7f9b97835c67060d7d910e188",
        "model.safetensors.index.json": "cf3f798ee02ba45f9622aa8892a47369ab667d0afbf154ee7c2212de42e6302d",
        "preprocessor_config.json": "27225450ac9c6529872ee1924fcb0962ff5634834f817040f444118116f4e516",
        "tokenizer.json": "5f9e4d4901a92b997e463c1f46055088b6cca5ca61a6522d1b9f64c4bb81cb42",
        "tokenizer_config.json": "316230d6a809701f4db5ea8f8fc862bc3a6f3229c937c174e674ff3ca0a64ac8",
        "video_preprocessor_config.json": "7768af27c1fafa9cc9011c1dc20067e03f8915e03b63504550e11d5066986d13",
        "vocab.json": "ce99b4cb2983d118806ce0a8b777a35b093e2000a503ebde25853284c9dfa003",
    },
    bits=4,
    group_size=64,
    dir="qwen3.5-4b-mlx-4bit",
    converted={
        "README.md": "9a272b5949a803ab6eadf0703706dab183229952e2b374501d1069d0f6d16557",
        "chat_template.jinja": "a4aee8afcf2e0711942cf848899be66016f8d14a889ff9ede07bca099c28f715",
        "config.json": "45de26c103cc699e651049091ade007166e5d078f4b546aa1859cc1348a37fce",
        "model.safetensors": "129835c4ec8cdb7befe00e46e255e337b54350b2cc5c56cd6cae0426deaee676",
        "model.safetensors.index.json": "52e534c41f7b97708329c85f762e5882bf48bd5955a422c6ae74eba321e6048a",
        "preprocessor_config.json": "27225450ac9c6529872ee1924fcb0962ff5634834f817040f444118116f4e516",
        "processor_config.json": "45fc17c8dd2474af6b493b52483c26c0584b0082d368c480f9fa611e73070040",
        "tokenizer.json": "64267fb0ff932779d9d86768096cdddd05c24e31c23efc5b5a6feb2bd21e04e4",
        "tokenizer_config.json": "2984c03425a28d242744e234a5003786fd289b3713db79fe0958c65eb59d85b2",
        "video_preprocessor_config.json": "7768af27c1fafa9cc9011c1dc20067e03f8915e03b63504550e11d5066986d13",
        "vocab.json": "ce99b4cb2983d118806ce0a8b777a35b093e2000a503ebde25853284c9dfa003",
    },
)
VERSION = 1                   # the prompt, the cleaning and the result format; another version is done again
FRAMES = 3                    # thumbnails a shot at most: cut makes up to three
MAX_TOKENS = 48               # a caption is about 15 words, about 20 tokens
MAX_WORDS = 24                # words kept of a longer answer
LOCK_NAME = "captions.lock"
INSTALL_HINT = "uv run python -m tools.models captions"
PROMPT = ("{frames} In one plain English sentence of at most 15 words, say what happens in the shot: the subject, the "
          "action, the setting, and era cues when they are clear. Name the camera when it is evident: aerial, "
          "close-up, wide, tracking, panning, timelapse, slow motion. Do not guess names of people or exact places. "
          "Do not mention {what}, images or the film. Start with the subject.")
MANY_FRAMES = "These are {n} frames from one shot of a film, in time order."
ONE_FRAME = "This is a frame from one shot of a film."
ENGLISH_ONLY = " Answer in English only."
# The model's openers that say nothing about the shot: "The image shows", "In this shot,", "Here is", "We see".
OPENER_RE = re.compile(r"^(?:(?:in\s+)?(?:the|this|these)\s+(?:image|images|frame|frames|shot|scene|clip|footage|"
                       r"picture|video|still|sequence)s?\s*(?:,\s*|(?:shows?|depicts?|features?|captures?|presents?)"
                       r"\s+)|here\s+(?:is|we\s+see)\s+|we\s+see\s+)", re.I)
LATIN_END = 0x24F             # letters past Latin Extended-B: Greek, Cyrillic, CJK and the rest
QUOTES = "\"'“”‘’«»`"


def captions_dir(data: Path) -> Path:
    return data / "captions"


def result_path(data: Path, file_hash: str) -> Path:
    return captions_dir(data) / f"{file_hash}.json.gz"


def part_path(data: Path, file_hash: str) -> Path:
    return captions_dir(data) / f"{file_hash}.part"


def model_dir(data: Path) -> Path:
    return data / "models" / MODEL.dir


def missing(data: Path) -> str | None:
    """Why captions can't be made on this Mac, or None."""
    folder = model_dir(data)
    if not MODEL.converted or not all((folder / n).is_file() for n in MODEL.converted):
        return (f"The model for shot descriptions isn't installed yet ({folder}). Install it with {INSTALL_HINT} and "
                "run the command again.")
    return None


def check_model(data: Path) -> str | None:
    """Why the model folder can't be loaded, or None. The checksums are read once a run (a few seconds)."""
    from server.encoders import sha256

    folder = model_dir(data)
    risky = sorted(p.name for p in folder.rglob("*")
                   if p.suffix.lower() in (".py", ".pyc", ".bin", ".pt", ".pth", ".pkl", ".pickle", ".ckpt"))
    if risky:
        return (f"The folder of the model for shot descriptions {folder} holds files the step never loads "
                f"({', '.join(risky[:3])}): "
                f"Python code or pickle files. Delete the folder, install the model again with {INSTALL_HINT} and run "
                "the command again.")
    for name, want in MODEL.converted.items():
        if sha256(folder / name) != want:
            return (f"The file {folder / name} of the model for shot descriptions doesn't match its checksum. "
                    f"Install the model again with {INSTALL_HINT} and run the command again.")
    return None


# --- the model ------------------------------------------------------------------------------------------------

def prompt_for(frames: int, strict: bool = False) -> str:
    """The question for a shot with this many frames; strict asks for English only (the second try)."""
    text = PROMPT.format(frames=MANY_FRAMES.format(n=frames) if frames > 1 else ONE_FRAME,
                         what="the frames" if frames > 1 else "the frame")
    return text + (ENGLISH_ONLY if strict else "")


class Captioner:
    """The converted model on the GPU: frames in, raw answer out."""

    def __init__(self, folder: Path):
        from mlx_vlm import load

        self.model, self.processor = load(str(folder), trust_remote_code=False)
        self.config = self.model.config

    def describe(self, frames: list[Path], strict: bool = False) -> str:
        from mlx_vlm import apply_chat_template, generate

        # enable_thinking=False: a model that reasons before answering by default answers at once; templates
        # without the switch ignore it.
        prompt = apply_chat_template(self.processor, self.config, prompt_for(len(frames), strict),
                                     num_images=len(frames), enable_thinking=False)
        return generate(self.model, self.processor, prompt, image=[str(p) for p in frames], max_tokens=MAX_TOKENS,
                        temperature=0.0, verbose=False).text

    def release(self) -> None:
        """Gives the GPU cache back to the system between films: the run is hours long."""
        import mlx.core as mx

        mx.clear_cache()


def clean(text: str) -> str | None:
    """The caption as shown, or None for an answer that isn't one plain English line. A heading before the sentence
    ("A summary of the shot:") is passed over; a list after it is the model thinking aloud, not a caption."""
    lines = [s.strip() for s in text.replace("\r", "\n").split("\n") if s.strip()]
    line = next((s for s in lines if not s.rstrip("*").endswith(":")), "")
    if lines and line != lines[0] and re.match(r"(?:\d+[.)]|[-*•])\s", line):
        return None
    line = line.lstrip("-*•# ").strip().strip(QUOTES).strip()
    for _ in range(2):                       # "In this shot, the image shows ..."
        line = OPENER_RE.sub("", line).strip()
    if not line or any(ch.isalpha() and ord(ch) > LATIN_END for ch in line) or not re.search(r"[A-Za-z]{2}", line):
        return None
    words = line.split()
    if len(words) > MAX_WORDS:
        line = " ".join(words[:MAX_WORDS]).rstrip(",;:—-") + "."
    line = line[0].upper() + line[1:]
    if line[-1] not in ".!?":
        line += "."
    return line


def caption_shot(captioner, frames: list[Path]) -> str | None:
    """The cleaned caption of one shot; a second try asks for English only when the first answer wasn't English."""
    text = clean(captioner.describe(frames))
    if text is None:
        text = clean(captioner.describe(frames, strict=True))
    return text


# --- the shots ------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Shot:
    shot_no: int
    start_frame: int
    end_frame: int
    thumbs: tuple[str, ...]       # paths relative to the data folder, in time order


def index_shots(index_db: Path) -> dict[str, list[Shot]]:
    """The shots of the index by film hash, in film order."""
    # As a URI with the path encoded: a "#" or "?" in a folder name would otherwise end the path there.
    conn = sqlite3.connect(f"{Path(index_db).absolute().as_uri()}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT f.file_hash, s.shot_no, s.start_frame, s.end_frame, s.thumb_paths FROM shots s "
                            "JOIN films f ON f.id = s.film_id ORDER BY f.file_hash, s.start_frame").fetchall()
    finally:
        conn.close()
    out: dict[str, list[Shot]] = {}
    for file_hash, shot_no, start, end, thumbs in rows:
        out.setdefault(file_hash, []).append(Shot(int(shot_no), int(start), int(end),
                                                  tuple(json.loads(thumbs or "[]"))[:FRAMES]))
    return out


# --- the result -----------------------------------------------------------------------------------------------

def head() -> dict:
    return {"version": VERSION, "model": MODEL.id}


def read_result(path: Path) -> dict | None:
    """A finished film's result made with this VERSION and model, or None (missing, damaged, older)."""
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            res = json.load(f)
    except (OSError, ValueError, EOFError, zlib.error):     # zlib.error: a file damaged inside, done again
        return None
    if not isinstance(res, dict) or res.get("version") != VERSION or res.get("model") != MODEL.id:
        return None
    if not isinstance(res.get("shots"), list):
        return None
    return res


def known(rows) -> dict[tuple[int, int], str | None]:
    """Captions by the shot's start and end frame, from result or .part rows [shot_no, start, end, text]."""
    out = {}
    for r in rows:
        if (isinstance(r, list) and len(r) == 4 and all(isinstance(x, int) for x in r[:3])
                and (r[3] is None or isinstance(r[3], str))):
            out[(r[1], r[2])] = r[3]
    return out


def read_part(path: Path) -> dict[tuple[int, int], str | None]:
    """Captions saved so far by a stopped run with this VERSION and model. A last line cut off by a killed run, or a
    .part of another version or model, gives nothing."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return {}
    try:
        if json.loads(lines[0]) != head():
            return {}
    except ValueError:
        return {}
    rows = []
    for line in lines[1:]:
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return known(rows)


def write_result(path: Path, result: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def is_done(data: Path, file_hash: str, shots: list[Shot]) -> bool:
    res = read_result(result_path(data, file_hash))
    return res is not None and [r[:3] for r in res["shots"] if isinstance(r, list)] == \
        [[s.shot_no, s.start_frame, s.end_frame] for s in shots]


# --- the work on one film -------------------------------------------------------------------------------------

@dataclass
class FilmResult:
    title: str
    status: str   # done, skipped, error
    line: str
    made: int = 0                 # shots described in this run
    seconds: float = 0.0          # time spent describing them


def frames_of(data: Path, shot: Shot) -> list[Path]:
    return [data / t for t in shot.thumbs if (data / t).is_file()]


def process_film(data: Path, captioner, entry: FilmEntry, shots: list[Shot]) -> FilmResult:
    title = entry.short_title
    if is_done(data, entry.file_hash, shots):
        return FilmResult(title, "skipped", f"{title}: already described, skipped")
    old = read_result(result_path(data, entry.file_hash))
    have = known(old["shots"]) if old else {}
    part = part_path(data, entry.file_hash)
    saved = read_part(part)
    have.update(saved)
    # The .part is written anew with the captions that still fit this cut, whole lines only: a line cut off by a
    # killed run would glue to the next one.
    keep = [[s.shot_no, s.start_frame, s.end_frame, saved[(s.start_frame, s.end_frame)]]
            for s in shots if (s.start_frame, s.end_frame) in saved]
    tmp = part.with_name(part.name + ".tmp")
    tmp.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in [head(), *keep]), encoding="utf-8")
    os.replace(tmp, part)
    made = empty = no_frames = 0
    started = time.monotonic()
    rows = []
    with open(part, "a", encoding="utf-8") as out:
        for s in shots:
            key = (s.start_frame, s.end_frame)
            if key not in have:
                frames = frames_of(data, s)
                if frames:
                    text = caption_shot(captioner, frames)
                    made += 1
                    empty += text is None
                else:
                    text = None
                    no_frames += 1
                    log.warning("%s shot %d: no thumbnails, no caption", entry.file_hash[:8], s.shot_no)
                have[key] = text
                if key not in saved:
                    out.write(json.dumps([s.shot_no, s.start_frame, s.end_frame, text], ensure_ascii=False) + "\n")
                    out.flush()
            rows.append([s.shot_no, s.start_frame, s.end_frame, have[key]])
    seconds = time.monotonic() - started
    write_result(result_path(data, entry.file_hash),
                 {**head(), "made_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "shots": rows})
    part.unlink(missing_ok=True)
    rate = f", {seconds / made:.2f} s a shot" if made else ""
    notes = "".join([f", {empty} without a usable answer" if empty else "",
                     f", {no_frames} without thumbnails" if no_frames else ""])
    return FilmResult(title, "done", f"{title}: {len(shots)} shot{'' if len(shots) == 1 else 's'}, {made} described"
                                     f"{rate}{notes}", made, seconds)


# --- the command ----------------------------------------------------------------------------------------------

def hold_lock(cfg):
    """The open lock file, locked for this run. Another captions run holding it: SystemExit with what to do."""
    f = open(cfg.logs_dir / LOCK_NAME, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        raise SystemExit(f"Another captions run is already working with the data folder {cfg.data_dir}, and two runs "
                         "would write into the same files. Wait for it to finish, or stop it, then run this command "
                         "again.") from None
    except OSError:                # a file system without locks: the run goes on without one
        pass
    return f


def _raise_interrupt(signum, frame):
    raise KeyboardInterrupt


def load_captioner(data: Path):
    return Captioner(model_dir(data))


def run(cfg, entries: list[FilmEntry]) -> int:
    """Describes the shots of the films; returns the number of films that failed. Raises SystemExit when the step
    can't run at all (no model, no index, another captions run working) and SystemExit(130) when it is stopped."""
    problem = missing(cfg.data_dir)
    if problem:
        raise SystemExit(problem)
    index_db = cfg.index_dir / "index.db"
    if not index_db.is_file():
        raise SystemExit(f"There is no search index in {cfg.index_dir} yet, and shot descriptions are made for the "
                         "shots of the index. Build it with uv run python -m pipeline all and run this command again.")
    cfg.ensure_dirs()
    lock = hold_lock(cfg)
    try:
        with hold_memory_lock(cfg, "speech"):
            return _run(cfg, entries, index_db)
    finally:
        lock.close()


def _run(cfg, entries: list[FilmEntry], index_db: Path) -> int:
    from .prepare import setup_logging

    data = cfg.data_dir
    captions_dir(data).mkdir(parents=True, exist_ok=True)
    log_path = setup_logging(cfg)
    problem = check_model(data)
    if problem:
        raise SystemExit(problem)
    by_film = index_shots(index_db)
    todo = [e for e in entries if e.file_hash in by_film]
    outside = len(entries) - len(todo)
    log.info("captions started: %d films, %s", len(todo), MODEL.id)
    # SIGTERM and SIGHUP (pipeline.guard, a closed Terminal) stop the run the way Ctrl+C does.
    handlers = {}
    if threading.current_thread() is threading.main_thread():
        handlers = {s: signal.signal(s, _raise_interrupt) for s in (signal.SIGTERM, signal.SIGHUP)}
    captioner = None
    done = skipped = failed = made = 0
    seconds = 0.0
    try:
        for entry in todo:
            shots = by_film[entry.file_hash]
            if captioner is None and not is_done(data, entry.file_hash, shots):
                try:
                    captioner = load_captioner(data)
                except Exception as e:  # noqa: BLE001 — a model that doesn't load would fail every film the same way
                    log.exception("captions: the model didn't load")
                    raise SystemExit(f"The model for shot descriptions didn't load: {str(e).rstrip('.')}. Details in "
                                     f"{log_path}. Quit other programs that use a lot of memory, or install the model "
                                     f"again with {INSTALL_HINT}, then run the command again.") from None
            try:
                res = process_film(data, captioner, entry, shots)
            except OSError as e:
                if disk_full(e):        # every next film would fail the same way: __main__ says it once
                    raise
                log.error("%s: %s", entry.file_hash[:8], e)
                res = FilmResult(entry.short_title, "error", f"{entry.short_title}: {e}")
            except Exception:
                log.exception("%s: unexpected error", entry.file_hash[:8])
                res = FilmResult(entry.short_title, "error",
                                 f"{entry.short_title}: unexpected error, details in {log_path}.")
            if captioner is not None:
                captioner.release()
            log.info(res.line)
            print(res.line, flush=True)
            done += res.status == "done"
            skipped += res.status == "skipped"
            failed += res.status == "error"
            made += res.made
            seconds += res.seconds
    except KeyboardInterrupt:
        log.info("captions stopped")
        print("Stopped. Run the same command again: finished films are skipped, and the stopped film continues "
              "with its next shot.", flush=True)
        raise SystemExit(130) from None
    finally:
        for s, h in handlers.items():
            signal.signal(s, h)
    rate = f" in {seconds / 60:.0f} min ({seconds / made:.2f} s a shot)" if made else ""
    line = (f"captions: {done} film{'' if done == 1 else 's'} done, {made} shot{'' if made == 1 else 's'} described"
            f"{rate}; {skipped} skipped"
            f"{f'; {outside} not in the index yet' if outside else ''}"
            f"{f'; {failed} failed, details in {log_path}' if failed else ''}."
            f"{' Quit Shot Library and open it again to use them.' if made else ''}")
    log.info(line)
    print(line, flush=True)
    return failed
