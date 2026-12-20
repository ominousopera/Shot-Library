"""Black bars and interlacing from the metadata of the cropdetect and idet filters.

Both filters run in the same ffmpeg pass as the proxy, on a sample of frames of
the original, so the original is decoded once.
"""

from __future__ import annotations

from dataclasses import dataclass


def parse_lavfi_metadata(text: str) -> list[dict[str, str]]:
    """Parses the output of the metadata=print filter: 'frame:N pts:...' blocks and key=value lines."""
    frames: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("frame:"):
            current = {}
            frames.append(current)
            for part in line.split():
                if part.startswith("pts_time:"):
                    current["pts_time"] = part.split(":", 1)[1]
            continue
        if current is not None and "=" in line:
            key, value = line.split("=", 1)
            current[key] = value
    return frames


def _percentile(values: list[int], q: float) -> int:
    s = sorted(values)
    return s[min(len(s) - 1, max(0, round(q * (len(s) - 1))))]


@dataclass
class Crop:
    x: int
    y: int
    w: int
    h: int
    has_bars: bool
    samples: int


def crop_from_frames(frames: list[dict[str, str]], width: int, height: int) -> Crop | None:
    """Content box without black bars, in pixels of the original.

    Dark frames give a narrow box, so the edges are taken close to the extremes
    (5th and 95th percentiles): a bar is what is dark almost always.
    """
    boxes = []
    for f in frames:
        try:
            x1, x2 = int(f["lavfi.cropdetect.x1"]), int(f["lavfi.cropdetect.x2"])
            y1, y2 = int(f["lavfi.cropdetect.y1"]), int(f["lavfi.cropdetect.y2"])
        except (KeyError, ValueError):
            continue
        if x2 <= x1 or y2 <= y1:
            continue  # fully black frame
        if (x2 - x1) * (y2 - y1) < 0.1 * width * height:
            continue
        boxes.append((x1, y1, x2, y2))
    if len(boxes) < 5:
        return None
    left = _percentile([b[0] for b in boxes], 0.05)
    top = _percentile([b[1] for b in boxes], 0.05)
    right = _percentile([b[2] for b in boxes], 0.95)
    bottom = _percentile([b[3] for b in boxes], 0.95)

    # Strips thinner than 0.5% of the frame are not bars: that is the scan edge or noise.
    def snap(lo: int, hi: int, size: int) -> tuple[int, int]:
        margin = max(2, round(size * 0.005))
        if lo <= margin:
            lo = 0
        if hi >= size - 1 - margin:
            hi = size - 1
        return lo, hi

    left, right = snap(left, right, width)
    top, bottom = snap(top, bottom, height)
    # Even sizes, so the box can be passed to a 4:2:0 codec.
    left += left % 2
    top += top % 2
    w = (right - left + 1) // 2 * 2
    h = (bottom - top + 1) // 2 * 2
    has_bars = (w, h) != (width, height)
    return Crop(x=left, y=top, w=w, h=h, has_bars=has_bars, samples=len(boxes))


@dataclass
class Interlace:
    progressive: int
    tff: int
    bff: int
    undetermined: int

    @property
    def determined(self) -> int:
        return self.progressive + self.tff + self.bff

    @property
    def interlaced(self) -> bool:
        """Combing is present if it shows in at least a quarter of the confidently classified frames."""
        if self.determined < 10:
            return False
        return (self.tff + self.bff) >= 0.25 * self.determined


def interlace_from_frames(frames: list[dict[str, str]]) -> Interlace:
    """From idet's single-frame estimate: the sampled frames are not consecutive, so comparing
    neighbouring frames makes no sense here."""
    counts = {"progressive": 0, "tff": 0, "bff": 0, "undetermined": 0}
    for f in frames:
        value = f.get("lavfi.idet.single.current_frame")
        if value in counts:
            counts[value] += 1
    return Interlace(**counts)
