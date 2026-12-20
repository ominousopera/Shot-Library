"""Track tempo and accents for the Claude bridge.

A brief can come with a track: the bridge passes the file path, the server measures the tempo, beat grid,
bar start, accents, parts of the track and gaps, and Claude uses these numbers to advise on shot length and
the number of cuts. The audio goes nowhere and nothing is written to disk: the response holds only numbers.

The file is read only from allowed folders ([music] folders in settings.toml; by default only
~/Music): its real path (realpath) is inside one of them, with no "..", no hidden files or folders
below the allowed one, not in the data folder or the films folder, and it is a regular file (not a
folder, fifo or device) with an audio or video extension, up to 2 GB. Folders are compared by (device,
inode), not by string: on APFS "DATA" and "data" are one folder. The server opens the file itself
(O_NOFOLLOW), checks the open file's path from the system once more and gives ffmpeg the descriptor,
not the path. ffmpeg decodes with an argument list, only the file protocol and only audio and video
demuxers, to mono 22,050 Hz straight into memory (up to 15 minutes, 80 MB, 60 s); one measurement runs
at a time. ffmpeg's error isn't passed on or logged, since it would contain the path. The log gets
only the audio length and the time the measurement took.

Analysis in numpy, no extra dependencies:
  1. short spectra (window 1024 = 46 ms, hop 128 = 5.8 ms), log magnitude, spectral flux in
     three bands: low 30–150 Hz (kick; rise of the band's total power), mid, and high (cymbals),
     minus a moving average;
  2. tempo: autocorrelation of the band sum over 70–180 BPM, a period's weight includes the
     neighbouring levels (half and double the period) and a light preference for about 120; if the
     kick and snare halfway between beats are at least half as strong as on the beats, the tempo is doubled;
  3. refinement: tempo ±2% and grid offset by the sum of hits on beats (folding by period over the
     whole track), then a line through the found hits with a narrowing tolerance;
  4. confidence: the share of beats with a hit nearby (±35 ms) and the median error; a tempo drift
     above 1% between the first and last third gives "tempo changes, grid unsure";
  5. 4/4 bar: its start comes from the kick (which of the four beats is strongest in the low band);
  6. accents: beats with a notably strong kick (3 dB above the upper quartile of the kicks around);
  7. parts of 4 bars with a quiet/medium/loud level, boundaries move to jumps in loudness;
  8. gaps: beats below −45 dB (silence) and beats with no hits (no hit);
  9. advice: loud means a shot per beat (per two beats if a beat is shorter than 0.4 s), medium a
     shot per two beats, quiet a shot per bar; the number of shots and cuts in each part.
"""

from __future__ import annotations

import errno
import fcntl
import logging
import math
import os
import shutil
import stat
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

log = logging.getLogger("server")

SR = 22050                  # decoding sample rate, Hz
HOP = 128                   # hop of the short spectra: 5.8 ms
WIN = 1024                  # window: 46 ms
CHUNK = 4096                # spectra at a time: about 16 MB of memory per chunk
# Magnitude compression: log(1 + GAMMA·|X|). At 100 a part 20 dB quieter loses a third of its hits
# (cymbals sink under the floor of the log); at 10,000 hits in a quiet part show as clearly as in a loud one.
GAMMA = 10000.0
BPM_LO, BPM_HI = 70.0, 180.0
PRIOR_BPM, PRIOR_OCTAVES = 120.0, 1.0      # light preference for a tempo around 120
MAX_SECONDS = 900           # at most 15 minutes are decoded
MAX_PCM = 80 * 1024 * 1024  # bytes of audio in memory (900 s · 22,050 · 4 = 79.4 MB)
DECODE_SECONDS = 60.0       # deadline for decoding
MAX_BYTES = 2 * 1024 ** 3   # file size limit
MIN_SECONDS = 5.0           # tempo isn't measured on anything shorter
MAX_PATH = 4096
CACHE_SECONDS = 30 * 60
CACHE_SIZE = 32
MAX_ACCENTS = 40
MAX_PARTS = 24
MAX_GAPS = 12
NEAR = 0.035                # a hit "near a beat": ±35 ms
SILENCE_DB = -45.0
# The spectral flux peak comes before the hit starts: a 46 ms window sees the hit before its middle
# reaches it. Measured on synthetic hits: kick −16.6 ms, cymbal −17.5, snare −17.7; one correction serves all.
ONSET_LAG = -0.017
PEAK_OVER_BASE = 0.5        # a hit: a peak above the background by half of it
PEAK_OF_LOCAL = 0.15        # and no weaker than 15% of the strongest hit within ±1.5 s (sound tails don't count)
HALF_TEMPO_RATIO = 0.5      # kick and snare between beats at least half as strong as on beats: tempo is double
EXTENSIONS = ("wav", "aif", "aiff", "mp3", "m4a", "aac", "flac", "ogg", "opus", "mp4", "mov", "m4v")
# ffmpeg demuxers for these extensions. With this list ffmpeg won't take playlists (hls, concat) or other
# formats that open other files themselves, even if the file is named .mp3.
DEMUXERS = "wav,aiff,mp3,mov,aac,flac,ogg"
FPS = (("23.976", 24000 / 1001), ("24", 24.0), ("25", 25.0), ("30", 30.0))
# By default a track is read only from ~/Music: music lives there, the bridge needs no other part of the disk.
DEFAULT_FOLDERS = ("~/Music",)


class MusicError(Exception):
    """Measurement refused: HTTP status, text code (server/messages.py) and its parameters."""

    def __init__(self, status: int, code: str, **params):
        super().__init__(code)
        self.status, self.code, self.params = status, code, params


@dataclass(frozen=True)
class Settings:
    """The [music] section: on/off switch and allowed folders. A relative folder is counted from the
    project folder, "~" is the home folder."""
    enabled: bool = True
    folders: tuple[str, ...] = DEFAULT_FOLDERS

    @classmethod
    def from_toml(cls, raw: dict) -> "Settings":
        enabled = raw.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"[music] enabled: needs true or false, got {enabled!r}")
        folders = raw.get("folders", list(DEFAULT_FOLDERS))
        if not isinstance(folders, list) or not all(isinstance(f, str) and f.strip() for f in folders):
            raise ValueError('[music] folders: needs a list of folder paths, for example ["~/Music"]')
        for f in folders:
            if "\0" in f or os.path.abspath(os.path.expanduser(f.strip())) == "/":
                raise ValueError(f"[music] folders: {f!r} won't work, name a folder, not the whole disk")
        return cls(enabled=enabled, folders=tuple(f.strip() for f in folders))


def _ffmpeg() -> str | None:
    for p in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if os.access(p, os.X_OK):
            return p
    return shutil.which("ffmpeg")


def _short(p: Path) -> str:
    """Folder for the refusal text: the home folder as "~"."""
    home = os.path.expanduser("~")
    s = str(p)
    return "~" + s[len(home):] if s == home or s.startswith(home + os.sep) else s


def _inside(p: str, root: str) -> bool:
    return p == root or p.startswith(root.rstrip(os.sep) + os.sep)


def _ident(path) -> tuple[int, int] | None:
    """(device, inode) of a folder or file, links resolved; None if it doesn't exist or can't be read."""
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None
    return st.st_dev, st.st_ino


def _chain(path: str) -> list[tuple[str, tuple[int, int]]]:
    """Folders above the path, from the nearest up to the root, with (device, inode). Folders are compared
    by these, not by string: APFS ignores case and Unicode normalization form, so "…/DATA" or a name in NFD
    is the same folder as "…/data", though the strings differ."""
    out = []
    p = path
    while True:
        parent = os.path.dirname(p)
        if parent == p:
            return out
        p = parent
        ident = _ident(p)
        if ident is not None:
            out.append((p, ident))


def _canonical(fd: int) -> str | None:
    """Path of the open file as the system knows it (macOS, F_GETPATH): links resolved, name case
    as on disk. None where F_GETPATH isn't available."""
    try:
        raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
    except (AttributeError, OSError):
        return None
    path = os.fsdecode(raw.split(b"\0", 1)[0])
    return path or None


def _os_error(e: OSError) -> MusicError:
    """A system error while reading the path -> a clear refusal."""
    if e.errno == errno.ENOENT:
        return MusicError(404, "music_not_found")
    if e.errno == errno.ENOTDIR:
        return MusicError(404, "music_not_found", case="notdir")
    if e.errno in (errno.EACCES, errno.EPERM):
        return MusicError(403, "music_no_access")
    if e.errno == errno.ELOOP:
        return MusicError(400, "music_bad_path", case="loop")
    if e.errno == errno.ENAMETOOLONG:
        return MusicError(400, "music_bad_path", case="long")
    return MusicError(503, "music_unreadable")


def _kind(st: os.stat_result) -> None:
    """A regular file, not empty, no larger than MAX_BYTES."""
    if not stat.S_ISREG(st.st_mode):
        raise MusicError(400, "music_not_file")
    if st.st_size > MAX_BYTES:
        raise MusicError(413, "music_too_big")
    if st.st_size == 0:
        raise MusicError(422, "music_not_audio")


@dataclass
class Opened:
    """A track open for reading: descriptor, path from the system and fstat. ffmpeg reads exactly this
    descriptor, so a file swapped after the check never reaches it."""
    fd: int
    path: str
    st: os.stat_result

    def close(self) -> None:
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1

    def __enter__(self) -> "Opened":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class Music:
    def __init__(self, settings: Settings, data_dir: Path, films_dir: Path | None = None, *,
                 project_root: Path | None = None, ffmpeg: Callable[[], str | None] = _ffmpeg,
                 decode: Callable[[str, int], np.ndarray] | None = None,
                 clock: Callable[[], float] = time.monotonic):
        from .config import PROJECT_ROOT

        self.s = settings
        self.root = Path(project_root or PROJECT_ROOT)
        self.service_dirs = tuple(Path(p) for p in (data_dir, films_dir) if p is not None)
        self.forbidden = tuple(os.path.realpath(p) for p in self.service_dirs)
        self.find_ffmpeg = ffmpeg
        self.decode = decode or self._decode
        self.clock = clock
        self.busy = threading.Lock()
        self.cache_lock = threading.Lock()
        self.cache: dict[tuple, tuple[float, dict]] = {}

    @classmethod
    def from_settings(cls, data_dir: Path, films_dir: Path | None = None) -> "Music":
        from .config import music_settings

        return cls(music_settings(), data_dir, films_dir)

    # --- folders and path ------------------------------------------------------------------

    def folders(self) -> list[Path]:
        """Allowed folders as written, with "~" expanded and relative ones counted from the project."""
        out = []
        for f in self.s.folders:
            p = Path(os.path.expanduser(f))
            out.append(p if p.is_absolute() else self.root / p)
        return out

    def folders_text(self) -> str:
        return ", ".join(_short(p) for p in self.folders())

    def place(self, path: str) -> None:
        """Checks where the file is by its path: inside an allowed folder, not in the data or films folder,
        no hidden parts, an audio or video extension. Folders are compared by (device, inode)
        (_chain), so case, Unicode form and links to folders can't get around the check."""
        allowed = {}
        for f in self.folders():
            ident = _ident(f)
            if ident is not None:
                allowed.setdefault(ident, f)
        chain = _chain(path)
        root = next((p for p, ident in chain if ident in allowed), None)
        if root is None:
            raise MusicError(403, "music_not_allowed", folders=self.folders_text())
        service = {ident for ident in (_ident(p) for p in self.service_dirs) if ident is not None}
        own = _ident(path)
        if (own is not None and own in service) or any(ident in service for _, ident in chain) \
                or any(_inside(path, f) for f in self.forbidden):
            raise MusicError(403, "music_not_allowed", case="service", folders=self.folders_text())
        below = Path(path[len(root):].lstrip(os.sep))
        if any(part.startswith(".") for part in below.parts):
            raise MusicError(403, "music_not_allowed", case="hidden")
        if Path(path).suffix.lower().lstrip(".") not in EXTENSIONS:
            raise MusicError(415, "music_bad_type", types=", ".join(EXTENSIONS))

    def check(self, raw: str) -> Opened:
        """A track open for reading, or MusicError. Order: path form; real path (realpath) and its
        place (place); stat without opening (a folder, fifo or device isn't opened); open with
        O_NOFOLLOW and O_NONBLOCK; fstat; the open file's path from the system (F_GETPATH) and the same
        place check on it. For a file outside the allowed folders the refusal says nothing, not even whether
        it exists. Spaces at the ends of the path aren't trimmed: they are part of the file name."""
        if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_PATH or "\0" in raw:
            raise MusicError(400, "music_bad_path")
        given = os.path.expanduser(raw)
        if not os.path.isabs(given) or ".." in Path(given).parts:
            raise MusicError(400, "music_bad_path")
        try:
            real = os.path.realpath(given)
        except OSError as e:
            raise _os_error(e) from None
        self.place(real)
        try:
            _kind(os.stat(real))
            fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as e:
            raise _os_error(e) from None
        try:
            st = os.fstat(fd)
            _kind(st)
            path = _canonical(fd) or real
            if path != real:
                self.place(path)
            flags = fcntl.fcntl(fd, fcntl.F_GETFL)
            fcntl.fcntl(fd, fcntl.F_SETFL, flags & ~os.O_NONBLOCK)
        except BaseException:
            os.close(fd)
            raise
        return Opened(fd, path, st)

    # --- measurement -----------------------------------------------------------------------

    def measure(self, raw: str) -> dict:
        if not self.s.enabled:
            raise MusicError(404, "music_off")
        with self.check(raw) as track:
            st = track.st
            key = (track.path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
            now = self.clock()
            with self.cache_lock:
                for k in [k for k, (t, _) in self.cache.items() if now - t > CACHE_SECONDS]:
                    del self.cache[k]
                hit = self.cache.get(key)
            if hit is not None:
                return dict(hit[1], cached=True)
            if not self.busy.acquire(blocking=False):
                raise MusicError(503, "music_busy")
            try:
                exe = self.find_ffmpeg()
                if not exe:
                    raise MusicError(503, "music_no_ffmpeg")
                t0 = time.monotonic()
                x = self.decode(exe, track.fd)
                seconds = len(x) / SR
                if seconds >= MAX_SECONDS - 0.5:
                    raise MusicError(413, "music_too_long", max=MAX_SECONDS // 60)
                if seconds < MIN_SECONDS:
                    raise MusicError(422, "music_too_short", min=int(MIN_SECONDS))
                result = analyze(x, SR)
                took = time.monotonic() - t0
                result["took"] = round(took, 2)
                log.info("music: measured %.0f s of audio in %.1f s", seconds, took)
            finally:
                self.busy.release()
        with self.cache_lock:
            self.cache[key] = (now, result)
            while len(self.cache) > CACHE_SIZE:
                del self.cache[min(self.cache, key=lambda k: self.cache[k][0])]
        return dict(result, cached=False)

    @staticmethod
    def _decode(exe: str, fd: int) -> np.ndarray:
        """ffmpeg -> mono float32 22,050 Hz into memory. At most MAX_PCM bytes and DECODE_SECONDS.
        ffmpeg gets the open, checked descriptor (file:/dev/fd/N, pass_fds), not a path, so a file
        swapped after the check won't reach it. stderr isn't read: it would contain the path, and the
        path goes neither out nor into the log."""
        args = [exe, "-nostdin", "-v", "error", "-protocol_whitelist", "file", "-format_whitelist", DEMUXERS,
                "-t", str(MAX_SECONDS), "-i", f"file:/dev/fd/{fd}",
                "-vn", "-ac", "1", "-ar", str(SR), "-f", "f32le", "pipe:1"]
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                pass_fds=(fd,))
        buf = bytearray()
        state = {"over": False}

        def pump() -> None:
            while True:
                chunk = proc.stdout.read(1 << 20)
                if not chunk:
                    return
                if len(buf) + len(chunk) > MAX_PCM:
                    state["over"] = True
                    proc.kill()
                    return
                buf.extend(chunk)

        def stop() -> None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass

        try:
            reader = threading.Thread(target=pump, name="music-decode", daemon=True)
            reader.start()
            reader.join(DECODE_SECONDS)
            if reader.is_alive():
                stop()
                reader.join(5)
                raise MusicError(504, "music_slow", seconds=int(DECODE_SECONDS))
            try:
                code = proc.wait(timeout=5)       # output closed but the process didn't exit: it is killed
            except subprocess.TimeoutExpired:
                stop()
                raise MusicError(504, "music_slow", seconds=int(DECODE_SECONDS)) from None
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass
        if state["over"]:
            raise MusicError(413, "music_too_long", max=MAX_SECONDS // 60)
        if code != 0 or len(buf) < 4:
            raise MusicError(422, "music_not_audio")
        # No copies: the array looks straight into the buffer (15 minutes is 80 MB). NaN and infinities in
        # the audio (a broken file) are replaced with zero, or one NaN would zero out the whole measurement.
        x = np.frombuffer(buf, dtype="<f4", count=len(buf) // 4)
        np.nan_to_num(x, copy=False, nan=0.0, posinf=0.0, neginf=0.0)
        return x


# --- analysis ----------------------------------------------------------------------------------

FRAME = HOP / SR            # seconds per short spectrum


def _movavg(x: np.ndarray, width: int) -> np.ndarray:
    """Moving average with window width (odd); at the edges, over what there is."""
    width = max(1, int(width) | 1)
    c = np.concatenate([[0.0], np.cumsum(x, dtype=np.float64)])
    n = len(x)
    i = np.arange(n)
    lo = np.clip(i - width // 2, 0, n)
    hi = np.clip(i + width // 2 + 1, 0, n)
    return (c[hi] - c[lo]) / np.maximum(hi - lo, 1)


def _movmax(x: np.ndarray, half: int) -> np.ndarray:
    if half <= 0:
        return x.copy()
    p = np.pad(x, half, mode="edge")
    return np.lib.stride_tricks.sliding_window_view(p, 2 * half + 1).max(axis=1)


def spectra(x: np.ndarray, sr: int = SR) -> dict:
    """Spectral flux in three bands, low-band power and loudness per HOP step."""
    n = 1 + len(x) // HOP
    window = np.hanning(WIN).astype(np.float32)
    freqs = np.fft.rfftfreq(WIN, 1 / sr)
    bands = [(freqs >= 30) & (freqs < 150), (freqs >= 150) & (freqs < 2500), freqs >= 2500]
    flux = np.zeros((3, n), np.float32)
    low = np.zeros(n, np.float64)
    prev = None
    for s in range(0, n, CHUNK):
        e = min(n, s + CHUNK)
        # Windows centred on the steps: the piece of audio under these windows, edges padded with zeros.
        # The whole audio isn't copied: 15 minutes is 80 MB.
        a = s * HOP - WIN // 2
        seg = np.zeros((e - s - 1) * HOP + WIN, np.float32)
        lo, hi = max(0, a), min(len(x), a + len(seg))
        if hi > lo:
            seg[lo - a:hi - a] = x[lo:hi]
        frames = np.lib.stride_tricks.sliding_window_view(seg, WIN)[::HOP]
        mag = np.abs(np.fft.rfft(frames * window, axis=1)).astype(np.float32)
        low[s:e] = (mag[:, bands[0]] ** 2).sum(axis=1)
        lg = np.log1p(GAMMA * mag)
        d = np.diff(lg, axis=0, prepend=lg[:1] if prev is None else prev)
        np.maximum(d, 0, out=d)
        for b, m in enumerate(bands):
            flux[b, s:e] = d[:, m].sum(axis=1)
        prev = lg[-1:]
    # Low band (kick): rise of the band's total power in dB over two steps, not the rise of each frequency.
    # The band holds only five frequencies, and their rise jitters with bass and voice; the sum is steadier.
    # The floor is 60 dB below the loudest point, so quiet noise doesn't give hits.
    floor = max(float(low.max()), 1e-12) * 1e-6
    low_db = 10 * np.log10(low + floor)
    flux[0] = np.maximum(low_db - np.concatenate([low_db[:2], low_db[:-2]]), 0)
    # File edges: audio cut off at the first and last window gives a click, not a hit.
    edge = WIN // HOP
    flux[:, :edge] = 0
    flux[:, max(0, n - edge):] = 0
    # Loudness per step: the mean square of the samples in each step.
    m = len(x) // HOP
    power = np.zeros(n, np.float64)
    if m:
        xr = x[:m * HOP].reshape(m, HOP)
        power[:m] = np.einsum("ij,ij->i", xr, xr, dtype=np.float64) / HOP
    return {"flux": flux, "low": low, "power": power}


def envelope(flux: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Hit envelope: each band minus its moving average (0.4 s), rises only, brought to one
    scale; the sum of the bands. Returns (sum, bands, background): background is the sum of the moving
    averages at the same scale, and it tells a hit from steady noise."""
    width = int(round(0.4 / FRAME))
    out = np.zeros_like(flux, dtype=np.float64)
    base = np.zeros(flux.shape[1], np.float64)
    for b in range(flux.shape[0]):
        f = flux[b].astype(np.float64)
        mean = _movavg(f, width)
        e = np.maximum(f - mean, 0.0)
        scale = np.percentile(e, 99) if e.size else 0.0
        scale = scale if scale > 1e-9 else 1.0
        out[b] = e / scale
        base += mean / scale
    return out.sum(axis=0), out, base


def peaks(env: np.ndarray, base: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Notable hits: local peaks (±50 ms) that rise above the background by at least half of it.
    Steady noise has a nearly constant spectral flux (peaks 10–30% above the background), while a hit
    is several times higher. Time is refined with a parabola through three points. Returns (times, strengths)."""
    if env.size < 3:
        return np.zeros(0), np.zeros(0)
    half = int(round(0.05 / FRAME))
    strong = _movmax(env, int(round(1.5 / FRAME)))
    is_max = (env == _movmax(env, half)) & (env > PEAK_OVER_BASE * base) & (env >= PEAK_OF_LOCAL * strong) \
        & (env > 1e-6)
    idx = np.flatnonzero(is_max[1:-1]) + 1
    # A plateau of equal values gives several points: the first one is taken.
    if idx.size:
        keep = np.concatenate([[True], np.diff(idx) > half])
        idx = idx[keep]
    a, b, c = env[idx - 1], env[idx], env[idx + 1]
    den = a - 2 * b + c
    off = np.where(np.abs(den) > 1e-12, 0.5 * (a - c) / np.where(den == 0, 1, den), 0.0)
    off = np.clip(off, -0.5, 0.5)
    return (idx + off) * FRAME - ONSET_LAG, b


def _prior(bpm):
    return np.exp(-0.5 * (np.log2(np.asarray(bpm) / PRIOR_BPM) / PRIOR_OCTAVES) ** 2)


def autocorr(env: np.ndarray) -> np.ndarray:
    """Autocorrelation of the envelope minus its mean, scaled to one at zero lag (empty if there is no signal)."""
    e = env - env.mean()
    n = len(e)
    size = 1 << int(math.ceil(math.log2(2 * max(n, 2))))
    spec = np.fft.rfft(e, size)
    ac = np.fft.irfft(spec * np.conj(spec), size)[:n]
    return ac / ac[0] if n and ac[0] > 0 else np.zeros(0)


def metric(ac: np.ndarray, period: float) -> float:
    """Period weight: the autocorrelation at it, plus half of it at half and at double the period, with a
    preference for about 120. The neighbouring levels rule out a false 3:2 tempo: for a "beat" 1.5 times
    the real one, half of the beats fall between hits."""
    def at(p: float) -> float:
        k = int(round(p))
        if k < 1 or k + 1 >= len(ac):
            return 0.0
        return max(0.0, float(ac[k - 1:k + 2].max()))
    bpm = 60 / (period * FRAME)
    return (at(period) + 0.5 * at(period / 2) + 0.5 * at(period * 2)) * float(_prior(bpm))


def tempo_candidates(env: np.ndarray) -> list[tuple[float, float]]:
    """Periods of 70–180 BPM: [(period in steps, weight)] by descending weight (metric)."""
    ac = autocorr(env)
    n = len(ac)
    if n < 4:
        return []
    lo = int(math.floor(60 / (BPM_HI * FRAME)))
    hi = int(math.ceil(60 / (BPM_LO * FRAME)))
    out = []
    for lag in range(max(lo, 2), min(hi, n - 2) + 1):
        if ac[lag] >= ac[lag - 1] and ac[lag] > ac[lag + 1] and ac[lag] > 0:
            a, b, c = ac[lag - 1], ac[lag], ac[lag + 1]
            den = a - 2 * b + c
            d = 0.5 * (a - c) / den if abs(den) > 1e-12 else 0.0
            p = lag + max(-0.5, min(0.5, d))
            if BPM_LO <= 60 / (p * FRAME) <= BPM_HI:
                out.append((p, metric(ac, p)))
    out.sort(key=lambda x: -x[1])
    return out


def fold(env: np.ndarray, period: float, lo: int, hi: int) -> np.ndarray:
    """Sum of the envelope by phase within the period (in steps; one-step bins) over the piece [lo, hi)."""
    nb = max(4, int(round(period)))
    t = np.arange(lo, hi, dtype=np.float64)
    bins = np.floor((t % period) / period * nb).astype(np.int64) % nb
    return np.bincount(bins, weights=env[lo:hi], minlength=nb)


def comb(env: np.ndarray, period: float, span: tuple[int, int]) -> tuple[float, float]:
    """Tempo ±2% and grid offset by the sum of hits on beats: folding by period over the piece span, first
    in 0.05% steps, then 0.002% around the best. Returns (period, phase in steps)."""
    lo, hi = span
    sm = _movmax(env, 1)

    def search(grid):
        best = (-1.0, period, 0.0)
        for p in grid:
            h = fold(sm, p, lo, hi)
            k = int(np.argmax(h))
            # Sum in a ±1 bin window: a sharp peak beats a smeared one.
            s = h[k] + 0.5 * (h[k - 1] + h[(k + 1) % len(h)])
            if s > best[0]:
                best = (s, p, (k + 0.5) * p / len(h))
        return best

    _, p1, _ = search(period * np.linspace(0.98, 1.02, 81))
    _, p2, ph = search(p1 * np.linspace(0.9994, 1.0006, 61))
    return p2, ph


def offbeat_ratio(env: np.ndarray, period: float, phase: float, span: tuple[int, int]) -> float:
    """Strength of the middle between beats relative to the beats themselves. Near 1 the "beats" are really
    half-bars, and the real beat is half as long."""
    lo, hi = span
    sm = _movmax(env, 2)
    k0 = int(math.ceil((lo - phase) / period))
    k1 = int(math.floor((hi - 1 - phase - period / 2) / period))
    if k1 <= k0:
        return 0.0
    k = np.arange(k0, k1 + 1)
    on = sm[np.clip(np.round(phase + k * period).astype(int), 0, len(sm) - 1)].mean()
    off = sm[np.clip(np.round(phase + (k + 0.5) * period).astype(int), 0, len(sm) - 1)].mean()
    return float(off / on) if on > 1e-9 else 0.0


def line_fit(times: np.ndarray, weights: np.ndarray, period: float, phase: float,
             lo: float, hi: float) -> tuple[float, float, int]:
    """Line t = phase + k·period through the hits in [lo, hi) s. It takes hits within 12% of a beat from the
    grid (no further than 60 ms), then refines the line twice more with hits within 8% and 5%, so voice and
    noise between beats don't pull it. Returns (period, phase, how many hits fit) in seconds."""
    m = (times >= lo) & (times < hi)
    t_all, w_all = times[m], np.minimum(weights[m], np.percentile(weights, 95) if weights.size else 1.0)
    used = 0
    for share in (0.12, 0.08, 0.05):
        if t_all.size < 8:
            return period, phase, int(t_all.size)
        k = np.round((t_all - phase) / period)
        err = t_all - (phase + k * period)
        ok = np.abs(err) <= min(share * period, 0.06)
        if ok.sum() < 8:
            return period, phase, used
        kk, t, w = k[ok], t_all[ok], w_all[ok]
        a = np.vstack([np.ones_like(kk), kk]).T * np.sqrt(w)[:, None]
        sol, *_ = np.linalg.lstsq(a, t * np.sqrt(w), rcond=None)
        period, phase, used = float(sol[1]), float(sol[0]), int(ok.sum())
    return period, phase, used


def _local_period(env: np.ndarray, times: np.ndarray, strength: np.ndarray, period_s: float,
                  t0: float, t1: float) -> tuple[float, int]:
    """Period over the piece [t0, t1) s, found anew: folding ±2% around the overall period, then a line.
    Returns (period in seconds, how many hits fit)."""
    lo, hi = max(0, int(t0 / FRAME)), min(len(env), int(t1 / FRAME) + 1)
    if hi - lo < 4 * period_s / FRAME:
        return period_s, 0
    p, ph = comb(env, period_s / FRAME, (lo, hi))
    p_s, _, n = line_fit(times, strength, p * FRAME, ph * FRAME, t0, t1)
    return p_s, n


def _bar_label(k: int, down: int) -> str:
    """Beat number from the grid start -> "bar.beat"; bars count from 1 at the first downbeat, a pickup is bar 0."""
    rel = k - down
    bar = rel // 4 + 1
    return f"{bar}.{rel % 4 + 1}"


def _db(p) -> np.ndarray:
    return 10 * np.log10(np.maximum(np.asarray(p, dtype=np.float64), 1e-12))


def analyze(x: np.ndarray, sr: int = SR) -> dict:
    """Numbers for editing from mono float32 audio at sample rate SR."""
    if sr != SR:
        raise ValueError(f"analyze expects {SR} Hz audio")
    duration = len(x) / sr
    sp = spectra(x, sr)
    env, bands, back = envelope(sp["flux"])
    times, strength = peaks(env, back)
    notes: list[str] = []
    base = {"duration": round(duration, 2)}
    cands = tempo_candidates(env)
    if times.size < 8 or not cands:
        return base | _no_beat()

    first, last = float(times[0]), float(times[-1])
    span = (max(0, int(first / FRAME) - 4), min(len(env), int(last / FRAME) + 5))

    period0 = cands[0][0]
    period, phase = comb(env, period0, span)
    # Half tempo by mistake: halfway between the "beats" the kick and snare are at least half as strong
    # as on the beats themselves (cymbals on eighths don't count: they are almost always there).
    alt = None
    drums = bands[0] + bands[1]
    ratio = offbeat_ratio(drums, period, phase, span)
    if 60 / (period / 2 * FRAME) <= BPM_HI and ratio >= HALF_TEMPO_RATIO:
        alt = 60 / (period * FRAME)
        period, phase = comb(env, period / 2, span)
    else:
        ac = autocorr(env)
        for other in (period / 2, period * 2):
            bpm_o = 60 / (other * FRAME)
            if BPM_LO <= bpm_o <= BPM_HI and metric(ac, other) >= 0.85 * metric(ac, period):
                alt = bpm_o
                break

    # A line through the hits of the whole track: tempo to hundredths, grid offset to milliseconds.
    p_s, ph_s, _ = line_fit(times, strength, period * FRAME, phase * FRAME, first - 0.1, last + 0.1)

    # Grid from the first hit to the last.
    k0 = int(math.ceil((first - NEAR - ph_s) / p_s))
    k1 = int(math.floor((last + NEAR - ph_s) / p_s))
    if k1 - k0 < 8:
        return base | _no_beat()
    ks = np.arange(k0, k1 + 1)
    beats = ph_s + ks * p_s

    # The hit nearest each beat. The grid runs from the first beat with a hit to the last, so a stray
    # click at the start or end of the file doesn't stretch it.
    j = np.searchsorted(times, beats)
    jl, jr = np.clip(j - 1, 0, len(times) - 1), np.clip(j, 0, len(times) - 1)
    dist = np.minimum(np.abs(times[jl] - beats), np.abs(times[jr] - beats))
    hit = dist <= NEAR
    on = np.flatnonzero(hit)
    if on.size < 8:
        return base | _no_beat()
    keep = slice(int(on[0]), int(on[-1]) + 1)
    ks, beats, dist, hit = ks[keep], beats[keep], dist[keep], hit[keep]
    nb = len(beats)

    # Loudness of each beat: silence.
    power = sp["power"]
    edges = np.clip(np.round((np.append(beats, beats[-1] + p_s)) / FRAME).astype(int), 0, len(power))
    beat_db = np.array([_db(power[a:b].mean()) if b > a else -120.0 for a, b in zip(edges[:-1], edges[1:])])
    silent = beat_db < SILENCE_DB
    counted = ~silent
    fit = float(hit[counted].mean()) if counted.any() else 0.0
    err_ms = float(np.median(dist[hit & counted]) * 1000) if (hit & counted).any() else 99.0

    # Tempo drift: the first and last thirds are each measured on their own (folding ±2% and a line).
    third = (beats[-1] - beats[0]) / 3
    pa, na = _local_period(env, times, strength, p_s, beats[0] - NEAR, beats[0] + third)
    pb, nb_ = _local_period(env, times, strength, p_s, beats[-1] - third, beats[-1] + NEAR)
    drift = abs(pb - pa) / p_s if na >= 8 and nb_ >= 8 else 0.0
    if drift > 0.01:
        notes.append("tempo changes, grid unsure")

    # Hit strength on the beat and kick strength (low-band peak right after the beat), dB.
    sm = _movmax(env, int(round(NEAR / FRAME)))
    bidx = np.clip(np.round(beats / FRAME).astype(int), 0, len(env) - 1)
    beat_on = sm[bidx]
    low_db = _db(sp["low"])
    a_off, b_off = int(round(0.01 / FRAME)), int(round(0.08 / FRAME))
    kick = np.array([low_db[max(0, i - a_off):i + b_off + 1].max() for i in bidx])
    kick_on = _movmax(bands[0], int(round(NEAR / FRAME)))[bidx]

    # Bar start: which of the four beats has the strongest kick.
    ref = np.percentile(kick, 90)
    amp = np.where(kick_on > 0.05, 10 ** ((kick - ref) / 20), 0.0)
    votes = np.array([amp[(ks - ks[0]) % 4 == r].sum() for r in range(4)])
    order = np.argsort(-votes)
    down = int(order[0])          # first downbeat: index in beats
    if votes[order[0]] < 1.25 * votes[order[1]] or votes[order[0]] <= 0:
        notes.append("bar start unsure")

    labels = [_bar_label(i, down) for i in range(nb)]

    # Accents: a kick 3 dB stronger than the usual kicks around it (±4 bars) and 1 dB stronger than those
    # across the track. "Usual" is the upper quartile by strength: beats with bass but no kick don't pull it
    # down (a median would make every kick an accent).
    has_kick = (kick >= ref - 12) & (kick_on > 0.05)
    accents = []
    if has_kick.sum() >= 4:
        typical = np.percentile(kick[has_kick], 75)
        for i in np.flatnonzero(has_kick):
            near = has_kick & (np.abs(np.arange(nb) - i) <= 16)
            near[i] = False
            if near.sum() < 2:
                continue
            local = np.percentile(kick[near], 75)
            if kick[i] >= local + 3.0 and kick[i] >= typical + 1.0:
                accents.append((float(kick[i] - local), i))
    accents.sort(reverse=True)
    accents_more = max(0, len(accents) - MAX_ACCENTS)
    accents = sorted(i for _, i in accents[:MAX_ACCENTS])

    # Gaps: silence and beats with no hits (strength below 20% of the neighbouring beats).
    local_on = np.array([np.median(beat_on[max(0, i - 8):i + 9]) for i in range(nb)])
    nohit = ~silent & ~hit & (beat_on < 0.2 * np.maximum(local_on, 1e-9))
    gaps = _runs(silent, nohit, beats, labels, p_s)

    parts, total = _parts(power, beats, down, p_s, nb)

    confidence = "high" if fit >= 0.75 and err_ms <= 12 and drift <= 0.01 else \
        "medium" if fit >= 0.5 and err_ms <= 20 else "low"
    if confidence == "low":
        notes.append("no steady beat, grid unsure")
    bpm = 60 / p_s
    bar_s = 4 * p_s
    return base | {
        "bpm": round(bpm, 2),
        "confidence": confidence,
        "fit": round(fit, 2),
        "error_ms": round(err_ms, 1),
        "alt_bpm": round(alt, 2) if alt else None,
        "notes": notes,
        "beat": {"s": round(p_s, 4), "frames": {k: round(p_s * f, 2) for k, f in FPS}},
        "bar": {"s": round(bar_s, 4), "frames": {k: round(bar_s * f, 2) for k, f in FPS}},
        "first_beat": round(float(beats[0]), 3),
        "first_downbeat": round(float(beats[down]), 3),
        "beats": nb,
        "bars": int(math.ceil((nb - down) / 4)),
        "accents": [{"t": round(float(beats[i]), 3), "at": labels[i]} for i in accents],
        "accents_more": accents_more,
        "parts": parts[:MAX_PARTS],
        "parts_more": max(0, len(parts) - MAX_PARTS),
        "gaps": gaps[:MAX_GAPS],
        "gaps_more": max(0, len(gaps) - MAX_GAPS),
        "total": total,
    }


def _no_beat() -> dict:
    return {"bpm": None, "confidence": "low", "fit": 0.0, "error_ms": None, "alt_bpm": None,
            "notes": ["no steady beat found"], "beat": None, "bar": None, "first_beat": None,
            "first_downbeat": None, "beats": 0, "bars": 0, "accents": [], "accents_more": 0,
            "parts": [], "parts_more": 0, "gaps": [], "gaps_more": 0, "total": {"shots": 0, "cuts": 0}}


def _runs(silent: np.ndarray, nohit: np.ndarray, beats: np.ndarray, labels: list[str], p: float) -> list[dict]:
    """Consecutive gaps of one kind as one piece."""
    out = []
    i, n = 0, len(beats)
    while i < n:
        kind = "silence" if silent[i] else "no hit" if nohit[i] else None
        if kind is None:
            i += 1
            continue
        j = i
        while j + 1 < n and (silent[j + 1] if kind == "silence" else nohit[j + 1]):
            j += 1
        out.append({"t": round(float(beats[i]), 3), "end": round(float(beats[j] + p), 3), "at": labels[i],
                    "beats": j - i + 1, "kind": kind})
        i = j + 1
    return out


ADVICE = {1: "a shot every beat", 2: "a shot every 2 beats", 4: "a shot every bar"}


def _parts(power: np.ndarray, beats: np.ndarray, down: int, p: float, nb: int) -> tuple[list[dict], dict]:
    """Parts of 4 bars with a level; a boundary moves to a jump in loudness (5 dB or more)."""
    bar_k = list(range(down, nb, 4))           # beats where bars start
    if not bar_k:
        return [], {"shots": 0, "cuts": 0}
    ends = bar_k[1:] + [nb]
    db = []
    for a, b in zip(bar_k, ends):
        lo, hi = int(round(beats[a] / FRAME)), int(round((beats[b - 1] + p) / FRAME))
        seg = power[lo:max(hi, lo + 1)]
        db.append(float(_db(seg.mean())) if seg.size else -120.0)
    db = np.array(db)
    nbars = len(db)
    # Jumps: average loudness of the two bars after against the two bars before.
    jumps = []
    for b in range(1, nbars):
        after, before = db[b:b + 2].mean(), db[max(0, b - 2):b].mean()
        if abs(after - before) >= 5.0:
            jumps.append((abs(after - before), b))
    chosen: list[int] = []
    for _, b in sorted(jumps, reverse=True):
        if all(abs(b - c) >= 2 for c in chosen):
            chosen.append(b)
    grid = [b for b in range(4, nbars, 4) if all(abs(b - c) >= 2 for c in chosen)]
    bounds = sorted(set([0, nbars] + chosen + grid))
    # The track's loud level is taken over bars above the silence threshold: otherwise, in a track more
    # than a tenth silent, the 90th percentile would land in the silence and the silence would come out loud.
    sounding = db[db > SILENCE_DB]
    ref = float(np.percentile(sounding, 90)) if sounding.size else SILENCE_DB
    segs = []
    for a, b in zip(bounds[:-1], bounds[1:]):
        level_db = float(_db(np.mean(10 ** (db[a:b] / 10))))
        level = "quiet" if level_db <= SILENCE_DB or level_db <= ref - 10 else \
            "loud" if level_db >= ref - 3 else "medium"
        if segs and segs[-1][2] == level:
            segs[-1] = (segs[-1][0], b, level)
        else:
            segs.append((a, b, level))
    per = {"loud": 1 if p >= 0.4 else 2, "medium": 2, "quiet": 4}
    parts, shots_total = [], 0
    for n, (a, b, level) in enumerate(segs):
        k_start = 0 if n == 0 else bar_k[a]            # the pickup goes into the first part
        k_end = bar_k[b] if b < nbars else nb
        count = k_end - k_start
        step = per[level]
        shots = max(1, math.ceil(count / step))
        cuts = shots - 1 if n == 0 else shots
        shots_total += shots
        parts.append({"start": round(float(beats[k_start]), 3), "end": round(float(beats[k_end - 1] + p), 3),
                      "bars": f"{a + 1}-{b}", "level": level, "advice": ADVICE[step], "beats_per_shot": step,
                      "beats": count, "shots": shots, "cuts": cuts})
    return parts, {"shots": shots_total, "cuts": max(0, shots_total - 1)}
