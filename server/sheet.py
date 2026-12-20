"""Contact sheet for the Claude bridge: previews of several shots in one JPEG image.

The Node bridge has no dependencies and can neither decode nor encode JPEG, so the server builds
the sheet (GET /api/sheet). One image instead of a dozen saves room in the conversation: Claude
counts an image by its area, and the labels around each separate image cost as much as the whole sheet.

A cell holds the shot preview (usually 480×270, scaled down to the cell width), the running number in the
top left corner (the same as the line number in the bridge answer) and the shot id in the bottom left. The
number is large so the model names the shot with confidence; the id is small so the shot can be recognized
without the answer text. The sheet is not written to disk.

With frames=3 a shot takes three cells side by side, its first, middle and last preview (STRIP), so the bridge can
check the best shots of a script line for what changes inside them: a cut, a turn, a person who starts to talk. The
number and the id stand on the first of the three, and a wider gap separates one shot from the next.

The Moving Image Archive shot sheet (GET /api/archive/sheet) is built the same way, from previews the
server has just fetched from the archive storage (bytes in memory, server/archive.py), in 4:3 cells.
Someone else's image is untrusted data: only JPEG, PNG and WebP up to MAX_PIXELS are accepted.
A broken preview, a decompression bomb or a missing preview gives a grey cell, and the sheet is still built.

For an archive sheet the bridge can ask for near-black previews last (near_black): the order of the shots on the
page then follows the previews the server fetched for the sheet anyway, and nothing more is fetched.

The bridge's shot card (GET /api/shots/{shot}/frames) is a sheet of GRID_FRAMES frames spread over one shot,
GRID_COLS a row: the index keeps three previews a shot, and six frames in a grid show movement better.
frame_at takes each frame from the shot's proxy in the data folder with ffmpeg, so only local files are read.
"""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from . import blackshare
from .search import OrderSettings, darkness

MAX_SHOTS = 64                # a page of 48 and the shots the bridge adds to it by their description
STRIP = 3                    # frames of one shot side by side
STRIP_GAP = 8                # extra space between two shots of a strip sheet
GRID_FRAMES = 6
GRID_COLS = 3
GRID_WIDTH = 384             # 3 x 384 px: 1168 px wide, under the 1568 px at which Claude shrinks an image
GRID_TIMEOUT = 10.0          # one frame of a 360p proxy takes a fraction of a second
MAX_PIXELS = 4000 * 4000     # no preview is larger: a larger image is not decoded
FORMATS = ("JPEG", "PNG", "WEBP")
GAP = 4
BG = (20, 20, 20)
EMPTY = object()             # a cell with no frame to show: a short shot has fewer than STRIP previews
BOX = (0, 0, 0)
NUM = (255, 210, 0)
TEXT = (235, 235, 235)
# System fonts, or Geist Mono from the site folder if they are missing (shipped with the project, has Cyrillic).
WEB_FONTS = Path(__file__).resolve().parent.parent / "web" / "fonts"
FONTS = [
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/Library/Fonts/Arial.ttf",
    str(WEB_FONTS / "GeistMono-Medium.ttf"),
]
_fonts: dict[int, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


class EmptySheet(ValueError):
    """A sheet was asked for with no cells: the request named no shots, videos or items. The server answers 400
    sheet_empty instead of sending an empty picture."""


def font(size: int):
    """Bold font of the given size: numbers and labels on frames."""
    if size not in _fonts:
        for p in FONTS:
            if Path(p).is_file():
                _fonts[size] = ImageFont.truetype(p, size)
                break
        else:
            _fonts[size] = ImageFont.load_default(size=size)
    return _fonts[size]


def label(draw: ImageDraw.ImageDraw, xy: tuple[int, int], text: str, size: int, color, anchor: str) -> None:
    """Label on a black box: readable on any frame, light or dark."""
    f = font(size)
    x0, y0, x1, y1 = draw.textbbox(xy, text, font=f, anchor=anchor)
    pad = max(2, size // 6)
    draw.rectangle((x0 - pad, y0 - pad, x1 + pad, y1 + pad), fill=BOX)
    draw.text(xy, text, font=f, fill=color, anchor=anchor)


def paste(sheet: Image.Image, draw: ImageDraw.ImageDraw, src, x: int, y: int, width: int, height: int) -> bool:
    """Puts a preview into a sheet cell. src: a file, image bytes, a decoded image or None.
    False: the preview is missing, broken or a decompression bomb; the cell gets a grey box with a question mark."""
    try:
        if src is None:
            raise OSError("no preview")
        if isinstance(src, Image.Image):
            # An already decoded image: a frame cut from a YouTube storyboard sheet
            # (server/youtube.py). A small frame is scaled up to the cell.
            im = src.convert("RGB")
            scale = min(width / im.width, height / im.height)
            im = im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))),
                           Image.Resampling.LANCZOS)
            sheet.paste(im, (x + (width - im.width) // 2, y + (height - im.height) // 2))
        else:
            data = io.BytesIO(src) if isinstance(src, bytes) else src
            with Image.open(data, formats=FORMATS) as im:
                if im.width * im.height > MAX_PIXELS:
                    raise OSError("preview too large")
                im = im.convert("RGB")
                im.thumbnail((width, height), Image.Resampling.LANCZOS)
                # A narrow frame (pillarboxed or 4:3) is centered in the cell.
                sheet.paste(im, (x + (width - im.width) // 2, y + (height - im.height) // 2))
        return True
    except Exception:      # noqa: BLE001 - someone else's image: any decoding error means a broken file
        # Broken preview file, decompression bomb or no preview: a grey cell with a question mark,
        # and the sheet is still built. DecompressionBombError does not inherit OSError; a broken WebP raises EOFError.
        draw.rectangle((x, y, x + width - 1, y + height - 1), fill=(70, 70, 70))
        draw.text((x + width // 2, y + height // 2), "?", font=font(height // 3), fill=TEXT, anchor="mm")
        return False


def decode(src: bytes | None) -> Image.Image | None:
    """A preview as an RGB image, with the same checks as paste (JPEG, PNG or WebP, at most MAX_PIXELS). None: the
    preview is missing, broken or a decompression bomb."""
    if src is None:
        return None
    try:
        with Image.open(io.BytesIO(src), formats=FORMATS) as im:
            if im.width * im.height > MAX_PIXELS:
                return None
            return im.convert("RGB")
    except Exception:      # noqa: BLE001 - someone else's image: any decoding error means a broken file
        return None


def near_black(src: bytes | None, order: OrderSettings) -> bool:
    """The preview is nearly black by the rule of library shots (server/search.py, darkness): its mean brightness
    is below dark_level, or its black share (server/blackshare.py) is above dark_share. A missing or broken
    preview is not: its shot keeps its place."""
    im = decode(src)
    if im is None:
        return False
    luma = float(np.asarray(im.convert("L"), np.float32).mean())
    black = blackshare.share(im)
    d = darkness(np.array([luma]), None if black is None else np.array([black]), order, 1)
    return bool(d[0] > 0)


def build(cells: list[tuple[Path | bytes | None, str]], cols: int, width: int, ratio: float = 9 / 16,
          first: int = 1, group: int = 1) -> bytes:
    """cells: (preview: a file, image bytes or None; label) in order. width: cell width,
    the height is width * ratio (16:9 for library shots, 4:3 for archive shots). first: number of the first
    cell (the second page of a collection in the bridge starts at 49). group: cells of one shot, side by side;
    cols is a multiple of it."""
    return render(cells, cols, width, ratio, first, group)[0]


def render(cells: list[tuple[Path | bytes | None, str]], cols: int, width: int, ratio: float = 9 / 16,
           first: int = 1, group: int = 1, numbers: list[int] | None = None) -> tuple[bytes, int]:
    """Like build, plus the number of grey cells: preview missing, broken or a decompression bomb. numbers: each
    cell's own number instead of a running one (a sheet of collection cards carries their places). No cells:
    EmptySheet."""
    if not cells:
        raise EmptySheet()
    grey = 0
    height = round(width * ratio)
    cols = max(1, min(cols, len(cells)))
    rows = (len(cells) + cols - 1) // cols
    apart = STRIP_GAP if group > 1 else 0
    sheet = Image.new("RGB", (cols * width + (cols + 1) * GAP + (cols // group - 1) * apart,
                              rows * height + (rows + 1) * GAP), BG)
    draw = ImageDraw.Draw(sheet)
    num_size = max(14, width // 10)
    id_size = max(11, width // 19)
    for i, (path, sid) in enumerate(cells):
        x = GAP + (i % cols) * (width + GAP) + i % cols // group * apart
        y = GAP + (i // cols) * (height + GAP)
        if path is not EMPTY:
            grey += not paste(sheet, draw, path, x, y, width, height)
        if i % group == 0:
            no = numbers[i // group] if numbers else first + i // group
            label(draw, (x + 4, y + 3), str(no), num_size, NUM, "lt")
            if sid:      # a cell without a label (Commons, NASA) gets no empty black box
                label(draw, (x + 4, y + height - 3), sid, id_size, TEXT, "lb")
    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=82, optimize=True)
    return buf.getvalue(), grey


def frame_at(ffmpeg: str, video: Path, t: float) -> bytes | None:
    """One frame of a local video as JPEG bytes: the first frame at or after time t, in the file's own timestamps
    (-seek_timestamp: not counted from the file's start; a proxy's timestamps are film time). None if ffmpeg
    failed, ran out of time or gave no JPEG: the cell turns grey."""
    args = [ffmpeg, "-nostdin", "-hide_banner", "-v", "error", "-protocol_whitelist", "file",
            "-seek_timestamp", "1", "-ss", f"{max(0.0, t):.4f}", "-i", str(video),
            "-map", "0:v:0", "-frames:v", "1", "-q:v", "3", "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"]
    try:
        r = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=GRID_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 and r.stdout.startswith(b"\xff\xd8") else None


def frame_ratio(cells: list[tuple[Path | bytes | None, str]], default: float = 9 / 16) -> float:
    """Height to width of the first frame that opens, so a 4:3 film gets 4:3 cells and no side bars. Only the
    header is read. Kept between 9:21 and 3:4: an odd frame does not make the sheet too tall or too flat."""
    for src, _ in cells:
        if not isinstance(src, bytes):
            continue
        try:
            with Image.open(io.BytesIO(src), formats=FORMATS) as im:
                if im.width > 0 and im.height > 0:
                    return min(3 / 4, max(9 / 21, im.height / im.width))
        except Exception:      # noqa: BLE001 - a broken frame: try the next one
            continue
    return default
