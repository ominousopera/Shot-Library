"""Speech in the films: the phrases said and when. Command: uv run python -m pipeline speech

Optional. It needs whisper.cpp (brew install whisper-cpp) and its pinned model, which
uv run python -m tools.models speech downloads into data/models/whisper/. Without them this command says what to
install; the rest of the pipeline and the service work without them.

For each film of films.csv that prepare has checked:
1. ffmpeg reads the sound of the original film (the films folder is only read) into a 16 kHz mono WAV in
   data/tmp/speech/. Sample 0 is the start of the container, the zero of the shots' times; a gap before the
   first sound is filled with silence (aresample first_pts), so a phrase's time is the film's time. A WAV clearly
   shorter than the film's sound track (a read error ffmpeg didn't report) is an error, not a finished film.
2. The language: whisper-cli --detect-language on a 30 s window at each of LANG_SHARES of the film; the language
   with the highest total probability is the film's, and the whole film is recognized in it. Each window is cut out
   of the WAV into a WAV of its own: --detect-language hears only the start of a file and ignores --offset-t. A
   film whose mean probability stays under LANG_UNSURE says so in its line.
3. whisper-cli recognizes the WAV and prints each phrase with its start and end as soon as a 30 s window is done.
   The phrases are appended to data/speech/<hash>.part as they come: a stopped film continues from the end of
   its last saved phrase (--offset-t) on the next run, after the .part is rewritten with its whole lines only.
4. The finished film goes to data/speech/<hash>.json.gz in one replace; the .part and the WAV are deleted.
   A film done with the same VERSION and model is skipped.

whisper-cli runs with --max-context 0: the text of one 30 s window is not carried into the next. With the carried
context whisper tends to repeat one phrase over a whole passage of music or noise. Marks of sound that is not
speech ("[Music]", "(laughs)", "♪") are left out, and so are the subtitle credits whisper makes up over music
(CREDITS_RE).

Two runs on one data folder would delete each other's WAV and write into one .part, so a run holds
data/logs/speech.lock (flock, released however the run ends) and a second one stops with a line saying so.

Nothing leaves the Mac: ffmpeg and whisper-cli run here and the model is a file on disk. If the step stops (an
error, Ctrl+C, SIGTERM from pipeline.guard), ffmpeg and whisper-cli are stopped with it and the WAV is deleted;
a WAV left behind by a killed run is deleted when the step starts again. library.db is only read.
"""

from __future__ import annotations

import fcntl
import gzip
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
import wave
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import disk_full, hold_memory_lock
from .films import FilmEntry, locate, missing_reason
from .probe import INPUT_GUARD

log = logging.getLogger("pipeline")


@dataclass(frozen=True)
class SpeechModel:
    """The whisper.cpp model: one file from its publisher's repository on huggingface.co at a pinned revision."""
    name: str
    repo: str
    revision: str
    sha256: str


MODEL = SpeechModel(name="ggml-large-v3-turbo.bin", repo="ggerganov/whisper.cpp",
                    revision="98aa99a0a9db05ae2342309f5096248665f7cba3",
                    sha256="1fc70f774d38eb169993ac391eea357ef47c88757ef72ee5943879b7e8e2bc69")
MODEL_DIR = Path("models") / "whisper"
VERSION = 3                  # the result format and the recognition settings; another version is done again
SAMPLE_RATE = 16000          # what whisper takes
LANG_SHARES = (0.1, 0.3, 0.5, 0.7, 0.9)
WINDOW = 30.0                # s, what whisper hears at once (and what --detect-language listens to)
LANG_UNSURE = 0.5            # mean language probability under which the film's line says the language is unsure
# A WAV shorter than the sound track by more than this (s, or this share of it) means ffmpeg stopped early.
SHORT_SECONDS, SHORT_SHARE = 5.0, 0.005
LOCK_NAME = "speech.lock"
THREADS = 8
INSTALL_HINT = "brew install whisper-cpp, then uv run python -m tools.models speech"
CLI_PLACES = (Path("/opt/homebrew/bin/whisper-cli"), Path("/usr/local/bin/whisper-cli"))
LINE_RE = re.compile(r"^\[(\d+):(\d\d):(\d\d)[.,](\d\d\d) --> (\d+):(\d\d):(\d\d)[.,](\d\d\d)\]\s*(.*)$")
LANG_RE = re.compile(r"auto-detected language: ([a-z]{2,3}) \(p = ([0-9.]+)\)")
# A phrase that is only a mark of sound that is not speech: [Music], (applause), *laughs*, ♪ ♪. A mark in round
# brackets or stars is a few words without a sentence's end: "(I can't hear you.)" is speech and stays.
MARK = r"[^.?!()*\n]{1,40}"
NOT_SPEECH_RE = re.compile(rf"^(?:\[[^\]]*\]|\({MARK}\)|\*{MARK}\*|[♪♫\s.…-])+$")
TEXT_MAX = 1000              # characters of one phrase; whisper gives far less
# Credit lines whisper makes up over music and silence, learned from the subtitle files it was trained on: a
# subtitle editor, corrector or author with a name or nickname ("Subtitles by ..." in English). Only a phrase that is
# nothing but such credits is dropped, so speech that mentions a corrector stays. whisper's own no-speech threshold
# (--no-speech-thold) doesn't catch them: it drops a window only when the text is unsure too, and these come out sure.
CREDIT_HEADS_RU = (r"(?:редактор\s+субтитров|корректор|автор\s+субтитров|субтитры\s+(?:делал|сделал|сделала|создавал|"
                   r"создал|создала|подготовил|подготовила|подогнал|подогнала))")
# A name as credits give it, letter case as written: initials and a surname, a nickname in Latin letters that starts
# with a capital, or a name in quotes.
CREDIT_NAME = r"(?:(?:[A-ZА-ЯЁ]\.\s?){1,2}[A-ZА-ЯЁ][a-zа-яё]+|[A-Z][A-Za-z0-9_.]*[A-Za-z0-9]|«[^»]{1,40}»|\"[^\"]{1,40}\")"
# English credit lines: subtitles or captions by someone, and the subtitle services whisper names for a
# transcription or translation (only those: "Translated by a friend." is speech).
CREDIT_EN = (r"(?:(?:subtitles|subtitled|captions|captioned)\s+by\s+(?:the\s+)?[\w.\-]+(?:\s+(?:community|team))?"
             r"|(?:transcription|transcribed|translation|translated|subtitles)\s+by\s+(?:the\s+)?"
             r"(?:castingwords|amara\.org(?:\s+community)?|rev\.com))")
CREDITS_RE = re.compile(rf"(?:(?:(?i:{CREDIT_HEADS_RU})\s*:?\s*{CREDIT_NAME}|(?i:{CREDIT_EN}))[\s,.;:!…]*)+")


class SpeechError(RuntimeError):
    """One film can't be recognized: the text says why."""


def speech_dir(data: Path) -> Path:
    return data / "speech"


def result_path(data: Path, file_hash: str) -> Path:
    return speech_dir(data) / f"{file_hash}.json.gz"


def part_path(data: Path, file_hash: str) -> Path:
    return speech_dir(data) / f"{file_hash}.part"


def work_dir(data: Path) -> Path:
    return data / "tmp" / "speech"


def model_path(data: Path) -> Path:
    return data / MODEL_DIR / MODEL.name


def whisper_cli() -> str | None:
    """whisper-cli from PATH or Homebrew's folders (a command run from an app may not have Homebrew in PATH)."""
    found = shutil.which("whisper-cli")
    if found:
        return found
    return next((str(p) for p in CLI_PLACES if os.access(p, os.X_OK)), None)


def missing(data: Path) -> str | None:
    """Why speech recognition can't run on this Mac, or None."""
    if whisper_cli() is None:
        return f"whisper.cpp isn't installed, so the speech in the films can't be recognized. Install it: {INSTALL_HINT}."
    if not model_path(data).is_file():
        return (f"The speech model isn't downloaded yet ({model_path(data)}). Download it with "
                "uv run python -m tools.models speech and run the command again.")
    return None


# --- the result ----------------------------------------------------------------------------------------------

def read_result(path: Path) -> dict:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def is_done(data: Path, file_hash: str) -> bool:
    try:
        meta = read_result(result_path(data, file_hash))
    except (OSError, ValueError, EOFError, zlib.error):     # zlib.error: a file damaged inside, done again
        return False
    return isinstance(meta, dict) and meta.get("version") == VERSION and meta.get("model_sha256") == MODEL.sha256


def write_result(data: Path, file_hash: str, result: dict) -> None:
    path = result_path(data, file_hash)
    tmp = path.with_name(path.name + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def clean_text(text: str) -> str | None:
    """A phrase as said, or None for one that is only a mark of sound that is not speech or made-up credits."""
    text = " ".join(text.split())[:TEXT_MAX]
    if not text or NOT_SPEECH_RE.fullmatch(text) or CREDITS_RE.fullmatch(text):
        return None
    return text


def parse_line(line: str) -> tuple[float, float, str] | None:
    """One phrase of whisper-cli's output: "[00:01:02.340 --> 00:01:05.120]  text"."""
    m = LINE_RE.match(line.strip("\r\n"))
    if not m:
        return None
    g = m.groups()
    t0 = int(g[0]) * 3600 + int(g[1]) * 60 + int(g[2]) + int(g[3]) / 1000
    t1 = int(g[4]) * 3600 + int(g[5]) * 60 + int(g[6]) + int(g[7]) / 1000
    text = clean_text(g[8])
    if text is None or t1 < t0:
        return None
    return round(t0, 3), round(t1, 3), text


def read_part(path: Path) -> tuple[dict | None, list[list]]:
    """The header and the phrases saved so far. A last line cut off by a killed run is left out."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return None, []
    try:
        head = json.loads(lines[0])
    except ValueError:
        return None, []
    phrases = []
    for line in lines[1:]:
        try:
            p = json.loads(line)
        except ValueError:
            continue
        if (isinstance(p, list) and len(p) == 3 and all(isinstance(x, (int, float)) for x in p[:2])
                and isinstance(p[2], str)):
            phrases.append(p)
    return (head if isinstance(head, dict) else None), phrases


def write_part(path: Path, head: dict, phrases: list[list]) -> None:
    """The .part anew with whole lines only: a line cut off by a killed run would glue to the next phrase."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in [head, *phrases]), encoding="utf-8")
    os.replace(tmp, path)


# --- the work on one film --------------------------------------------------------------------------------------

@dataclass
class FilmResult:
    title: str
    status: str   # done, skipped, error
    line: str
    phrases: int = 0
    seconds: float = 0.0
    film_seconds: float = 0.0


def _stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
        proc.wait()


def extract_audio(src: Path, wav: Path) -> None:
    """The film's first sound track as a 16 kHz mono WAV whose sample 0 is the start of the container."""
    tmp = wav.with_name(wav.name + ".part")
    args = ["ffmpeg", "-nostdin", "-v", "error", *INPUT_GUARD, "-i", str(src), "-map", "0:a:0", "-vn", "-sn", "-dn",
            "-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le",
            "-f", "wav", "-y", str(tmp)]
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        _, err = proc.communicate()
    finally:
        _stop(proc)
    if proc.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise SpeechError(f"ffmpeg couldn't read the sound: {err.decode('utf-8', 'replace').strip()[-300:]}")
    os.replace(tmp, wav)


def wav_seconds(wav: Path) -> float:
    try:
        with wave.open(str(wav), "rb") as w:
            return w.getnframes() / w.getframerate()
    except (wave.Error, EOFError, OSError) as e:
        raise SpeechError(f"the sound file ffmpeg made can't be read: {e}") from None


def sound_seconds(row, duration: float) -> float | None:
    """How long the WAV should be: to the end of the film's first sound track as ffprobe saw it, at most the film's
    length. None when ffprobe gave no length for the track."""
    try:
        probe = json.loads(row["probe_json"] or "{}")
    except ValueError:
        return None
    streams = probe.get("streams") if isinstance(probe, dict) else None
    track = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"), None) \
        if isinstance(streams, list) else None
    if track is None:
        return None
    length = _number(track.get("duration"))
    if length is None:                      # Matroska keeps a track's length in its tags
        tags = track.get("tags") if isinstance(track.get("tags"), dict) else {}
        m = re.fullmatch(r"(\d+):(\d\d):(\d\d(?:\.\d+)?)", str(tags.get("DURATION") or tags.get("duration") or ""))
        length = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None
    if length is None:
        return None
    fmt = probe.get("format") if isinstance(probe.get("format"), dict) else {}
    end = max(0.0, (_number(track.get("start_time")) or 0.0) - (_number(fmt.get("start_time")) or 0.0)) + length
    return min(end, duration) if duration > 0 else end


def _number(v) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and x not in (float("inf"), float("-inf")) else None


def check_length(wav: Path, row, duration: float) -> float:
    """The WAV's length; SpeechError when it is clearly shorter than the film's sound track."""
    got = wav_seconds(wav)
    want = sound_seconds(row, duration)
    if want is not None and want - got > max(SHORT_SECONDS, SHORT_SHARE * want):
        raise SpeechError(f"ffmpeg read only {got / 60:.1f} min of the {want / 60:.1f} min sound track; the film "
                          "isn't marked done. Check that the drive reads the file (copy it, for example) and run "
                          "the command again")
    return got


def cut_window(wav: Path, at: float, out: Path) -> None:
    """WINDOW s of wav from at (s) into a WAV of its own."""
    with wave.open(str(wav), "rb") as src:
        rate = src.getframerate()
        src.setpos(min(src.getnframes(), int(at * rate)))
        frames = src.readframes(int(WINDOW * rate))
        with wave.open(str(out), "wb") as dst:
            dst.setnchannels(src.getnchannels())
            dst.setsampwidth(src.getsampwidth())
            dst.setframerate(rate)
            dst.writeframes(frames)


def detect_language(cli: str, model: Path, wav: Path, seconds: float) -> tuple[str, float]:
    """The film's language: the highest total probability over windows at LANG_SHARES of the sound, each cut out
    of the WAV (--detect-language hears only the start of a file, whatever --offset-t says)."""
    totals: dict[str, float] = {}
    window = wav.with_name(wav.stem + ".lang.wav")
    try:
        for share in LANG_SHARES:
            cut_window(wav, max(0.0, min(seconds - WINDOW, share * seconds - WINDOW / 2)), window)
            args = [cli, "-m", str(model), "-f", str(window), "-l", "auto", "-dl", "-t", str(THREADS)]
            out = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
            m = LANG_RE.search(out.stderr.decode("utf-8", "replace") + out.stdout.decode("utf-8", "replace"))
            if m:
                totals[m.group(1)] = totals.get(m.group(1), 0.0) + float(m.group(2))
    finally:
        window.unlink(missing_ok=True)
    if not totals:
        raise SpeechError("whisper-cli didn't name the language of the film")
    lang = max(totals, key=totals.get)
    return lang, round(totals[lang] / len(LANG_SHARES), 3)


def recognize(cli: str, model: Path, wav: Path, lang: str, offset: float, part, err_log: Path) -> int:
    """Phrases from offset (s) to the end, appended to the open .part file as they come. Returns their count."""
    args = [cli, "-m", str(model), "-f", str(wav), "-l", lang, "-ot", str(int(offset * 1000)), "-mc", "0",
            "-np", "-t", str(THREADS)]
    count = 0
    with open(err_log, "ab") as err:
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err)
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                p = parse_line(raw.decode("utf-8", "replace"))
                if p is None or p[0] < offset - 0.5:
                    continue
                part.write(json.dumps(list(p), ensure_ascii=False) + "\n")
                part.flush()
                count += 1
            code = proc.wait()
        finally:
            _stop(proc)
    if code != 0:
        raise SpeechError(f"whisper-cli stopped with code {code}, details in {err_log}")
    return count


def has_audio(row) -> bool:
    try:
        probe = json.loads(row["probe_json"] or "{}")
    except ValueError:
        return True          # unknown: let ffmpeg say
    streams = probe.get("streams") if isinstance(probe, dict) else None
    if not isinstance(streams, list):
        return True
    return any(isinstance(s, dict) and s.get("codec_type") == "audio" for s in streams)


def source(cfg, row, entry: FilmEntry) -> tuple[Path | None, str]:
    """The original film, checked by prepare and unchanged since, or why it can't be read."""
    if row is None or not row["hash_checked_at"]:
        return None, "not prepared yet. Run uv run python -m pipeline all first"
    path = locate(cfg.films_dir, entry.filename)
    if path is None:
        return None, missing_reason(cfg.films_dir, entry.filename)[0]
    st = path.stat()
    if (st.st_size, st.st_mtime_ns) != (row["file_size"], row["file_mtime_ns"]):
        return None, "the file has changed since prepare checked it. Run uv run python -m pipeline all first"
    return path, ""


def process_film(cfg, cli: str, model: Path, row, entry: FilmEntry) -> FilmResult:
    title, h, data = entry.short_title, entry.file_hash, cfg.data_dir
    if is_done(data, h):
        return FilmResult(title, "skipped", f"{title}: already done, skipped.")
    src, why = source(cfg, row, entry)
    if src is None:
        return FilmResult(title, "skipped", f"{title}: skipped, {why}.")
    duration = float(row["duration"] or 0.0)
    started = time.monotonic()
    head = {"version": VERSION, "model": MODEL.name, "model_sha256": MODEL.sha256}
    if not has_audio(row):
        write_result(data, h, {**head, "language": None, "audio": False, "duration": duration, "phrases": []})
        return FilmResult(title, "done", f"{title}: no sound track, nothing to recognize", film_seconds=duration)

    part_file = part_path(data, h)
    saved_head, phrases = read_part(part_file)
    if saved_head is None or any(saved_head.get(k) != v for k, v in head.items()) or not saved_head.get("language"):
        saved_head, phrases = None, []
    wav = work_dir(data) / f"{h}.wav"
    timing: dict[str, float] = {}       # s of this run: sound, language, recognition
    try:
        t = time.monotonic()
        extract_audio(src, wav)
        seconds = check_length(wav, row, duration)
        timing["audio"] = round(time.monotonic() - t, 1)
        if saved_head is None:
            t = time.monotonic()
            lang, p = detect_language(cli, model, wav, seconds)
            timing["language"] = round(time.monotonic() - t, 1)
            saved_head = {**head, "language": lang, "language_p": p}
        write_part(part_file, saved_head, phrases)
        offset = max((ph[1] for ph in phrases), default=0.0)
        resumed = f", continued from {offset / 60:.0f} min" if offset else ""
        t = time.monotonic()
        with open(part_file, "a", encoding="utf-8") as part:
            recognize(cli, model, wav, saved_head["language"], offset, part, cfg.logs_dir / "whisper.log")
        timing["recognize"] = round(time.monotonic() - t, 1)
        _, phrases = read_part(part_file)
        phrases.sort(key=lambda ph: (ph[0], ph[1]))
        write_result(data, h, {**saved_head, "audio": True, "duration": duration, "seconds": timing,
                               "whisper": whisper_version(cli), "made_at": now(), "phrases": phrases})
        part_file.unlink(missing_ok=True)
    finally:
        wav.unlink(missing_ok=True)
        wav.with_name(wav.name + ".part").unlink(missing_ok=True)
    took = time.monotonic() - started
    p = saved_head.get("language_p", 0)
    unsure = ", language unsure: check a few phrases" if p < LANG_UNSURE else ""
    said = f"{len(phrases)} phrase{'' if len(phrases) == 1 else 's'}"
    return FilmResult(title, "done", f"{title}: {said} in {saved_head['language']} "
                                     f"(p {p:.2f}{unsure}), {took / 60:.1f} min for "
                                     f"{duration / 60:.0f} min of film{resumed}",
                      phrases=len(phrases), seconds=took, film_seconds=duration)


def whisper_version(cli: str) -> str:
    try:
        out = subprocess.run([cli, "--version"], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    m = re.search(r"version:?\s*([0-9][0-9.]*)", (out.stdout + out.stderr).decode("utf-8", "replace"))
    return m.group(1) if m else ""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- the command ------------------------------------------------------------------------------------------------

def check_model(data: Path) -> str | None:
    """Why the model file can't be used, or None. The checksum is read once a run (about a second)."""
    from server.encoders import sha256

    path = model_path(data)
    if sha256(path) != MODEL.sha256:
        return (f"The speech model {path} doesn't match its checksum. Download it again with "
                "uv run python -m tools.models speech and run the command again.")
    return None


def hold_lock(cfg):
    """The open lock file, locked for this run. Another speech run holding it: SystemExit with what to do."""
    f = open(cfg.logs_dir / LOCK_NAME, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        raise SystemExit(f"Another speech run is already working with the data folder {cfg.data_dir}, and two runs "
                         "would delete each other's sound files. Wait for it to finish, or stop it, then run this "
                         "command again.") from None
    except OSError:                # a file system without locks: the run goes on without one
        pass
    return f


def clear_work(data: Path) -> None:
    """WAV files left by a run that was killed before it could delete them."""
    folder = work_dir(data)
    if folder.is_dir():
        for p in folder.iterdir():
            if p.is_file() and p.name.endswith((".wav", ".wav.part")):
                p.unlink(missing_ok=True)


def _raise_interrupt(signum, frame):
    raise KeyboardInterrupt


def run(cfg, entries: list[FilmEntry]) -> int:
    """Recognizes the films; returns the number of films that failed. Raises SystemExit when the step can't run
    at all (nothing installed, the films folder gone, another speech run working) and SystemExit(130) when it is
    stopped."""
    problem = missing(cfg.data_dir)
    if problem:
        raise SystemExit(problem)
    cfg.ensure_dirs()
    lock = hold_lock(cfg)
    try:
        with hold_memory_lock(cfg, "captions"):
            return _run(cfg, entries)
    finally:
        lock.close()


def _run(cfg, entries: list[FilmEntry]) -> int:
    from .prepare import folder_gone, setup_logging

    data = cfg.data_dir
    speech_dir(data).mkdir(parents=True, exist_ok=True)
    work_dir(data).mkdir(parents=True, exist_ok=True)
    log_path = setup_logging(cfg)
    problem = check_model(data)
    if problem:
        raise SystemExit(problem)
    clear_work(data)
    cli, model = whisper_cli(), model_path(data)
    assert cli is not None
    log.info("speech started: %d films, %s, %s", len(entries), cli, MODEL.name)
    # SIGTERM and SIGHUP stop the run the way Ctrl+C does, so ffmpeg and whisper-cli are stopped with it.
    handlers = {}
    if threading.current_thread() is threading.main_thread():
        handlers = {s: signal.signal(s, _raise_interrupt) for s in (signal.SIGTERM, signal.SIGHUP)}
    # As a URI with the path encoded: a "#" or "?" in a folder name would otherwise end the path there.
    conn = (sqlite3.connect(f"{cfg.db_path.absolute().as_uri()}?mode=ro", uri=True) if cfg.db_path.is_file()
            else None)
    done = skipped = failed = phrases = 0
    seconds = film_seconds = 0.0
    try:
        for entry in entries:
            if stop := folder_gone(cfg.films_dir):
                log.error(stop)
                raise SystemExit(stop)
            row = None
            if conn is not None:
                conn.row_factory = sqlite3.Row
                row = conn.execute("SELECT * FROM films WHERE file_hash = ?", (entry.file_hash,)).fetchone()
            try:
                res = process_film(cfg, cli, model, row, entry)
            except SpeechError as e:
                if disk_full(e):
                    raise
                log.error("%s: %s", entry.file_hash[:8], e)
                res = FilmResult(entry.short_title, "error", f"{entry.short_title}: {e}")
            except Exception as e:
                if disk_full(e):        # every next film would fail the same way: __main__ says it once
                    raise
                log.exception("%s: unexpected error", entry.file_hash[:8])
                if stop := folder_gone(cfg.films_dir):
                    log.error(stop)
                    raise SystemExit(stop) from None
                res = FilmResult(entry.short_title, "error",
                                 f"{entry.short_title}: unexpected error, details in {log_path}.")
            log.info(res.line)
            print(res.line, flush=True)
            done += res.status == "done"
            skipped += res.status == "skipped"
            failed += res.status == "error"
            phrases += res.phrases
            seconds += res.seconds
            film_seconds += res.film_seconds
    except KeyboardInterrupt:
        log.info("speech stopped")
        print("Stopped. Run the same command again: finished films are skipped, and the stopped film continues "
              "from its last saved phrase.", flush=True)
        raise SystemExit(130) from None
    finally:
        if conn is not None:
            conn.close()
        for s, h in handlers.items():
            signal.signal(s, h)
    rate = f", {seconds / 60:.0f} min for {film_seconds / 3600:.1f} h of film" if done else ""
    line = (f"speech: {done} film{'' if done == 1 else 's'} done, {phrases} phrase{'' if phrases == 1 else 's'}{rate}; "
            f"{skipped} skipped"
            f"{f'; {failed} failed, details in {log_path}' if failed else ''}."
            f"{' Quit Shot Library and open it again to use them.' if done else ''}")
    log.info(line)
    print(line, flush=True)
    return failed
