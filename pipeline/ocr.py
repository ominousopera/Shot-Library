"""Text recognition on a frame with the system Vision framework (Mac only, the pyobjc-framework-vision package).

The frame is passed as a lossless image (BMP in memory); Vision returns text lines
with rectangles. A rectangle here is in fractions of the frame, origin at the top left:
(x, y, w, h). Nothing leaves the machine: the system itself does the recognition.

Memory. Vision and NSData objects live in an Objective-C autorelease pool, and a
Python script has no event loop that drains this pool. Without its own pool the
process grows by hundreds of MB per thousand frames, and a long run with several
processes can exhaust the Mac's memory. So every Vision call runs
inside objc.autorelease_pool(), and only strings and numbers leave the pool.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

LANGUAGES = ["ru-RU", "en-US"]
# The smallest text to look for, as a fraction of the frame height. On a 360-line proxy
# that is about 6 pixels: Vision doesn't read anything smaller anyway.
MIN_TEXT_HEIGHT = 0.015


class VisionError(RuntimeError):
    """Vision could not recognize the frame. The run stops after such an error:
    it can be a sign of low memory."""


@dataclass(frozen=True)
class TextBox:
    x: float
    y: float
    w: float
    h: float
    text: str
    conf: float

    def as_list(self) -> list:
        return [round(self.x, 4), round(self.y, 4), round(self.w, 4), round(self.h, 4),
                self.text, round(self.conf, 3)]


class Recognizer:
    """One Vision request, reused for all frames."""

    def __init__(self, accurate: bool = True, languages=LANGUAGES,
                 min_text_height: float = MIN_TEXT_HEIGHT):
        import Vision

        self._vision = Vision
        req = Vision.VNRecognizeTextRequest.alloc().init()
        req.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate if accurate
                                 else Vision.VNRequestTextRecognitionLevelFast)
        req.setRecognitionLanguages_(list(languages))
        # Language correction invents words from noise; where the text is matters more to us.
        req.setUsesLanguageCorrection_(False)
        req.setMinimumTextHeight_(min_text_height)
        self._req = req

    def boxes(self, frame_bgr: np.ndarray) -> list[TextBox]:
        import cv2
        import objc
        from Foundation import NSData

        ok, buf = cv2.imencode(".bmp", frame_bgr)
        if not ok:
            raise RuntimeError("could not prepare the frame for text recognition")
        with objc.autorelease_pool():
            data = NSData.dataWithBytes_length_(buf.tobytes(), len(buf))
            handler = self._vision.VNImageRequestHandler.alloc().initWithData_options_(data, None)
            ok, err = handler.performRequests_error_([self._req], None)
            if not ok:
                raise VisionError(f"Vision could not read the frame: {err}")
            out = []
            for obs in self._req.results() or []:
                cands = obs.topCandidates_(1)
                if not cands:
                    continue
                c = cands[0]
                (bx, by), (bw, bh) = obs.boundingBox()
                # Vision's coordinate origin is at the bottom left.
                out.append(TextBox(float(bx), float(1.0 - by - bh), float(bw), float(bh),
                                   str(c.string()), float(c.confidence())))
            del handler, data
        return out


def rss_mb() -> float:
    """Peak process memory over its whole life, MB (on a Mac ru_maxrss is in bytes)."""
    import resource
    import sys

    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r / 2**20 if sys.platform == "darwin" else r / 1024
