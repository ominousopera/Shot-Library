"""Download on the external cards of a collection: the file each kind of card gives.

- a Moving Image Archive clip: the archive's own file (Archive.download), the same file the Archives tab gives;
- a YouTube, Vimeo or NASA video or an Internet Archive film: the card's moment through the Download tab's downloader
  (preset edit: H.264 in MP4), into the tab's latest folder; a file already downloaded with the same moment is used
  as it is, and a download of it already running is joined;
- a photo: its full-size version (photos.Photos.original), fetched only on this press and saved as the site gave it
  in the Download tab's latest folder, named from the card's caption and its link (photo_name); a file already
  saved for the same card is used as it is, and two presses at once fetch it once.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import threading
import warnings
from pathlib import Path

from . import photos as ph
from .archive import Archive
from .downloader import Downloader, DownloadError
from .export import latin_title, latin_words
from .library import ApiError, Library

VIDEO_KINDS = {"youtube": "youtube", "vimeo": "vimeo", "ia": "ia", "nasa": "nasa"}
MOMENT_SECONDS = 10.0        # a card with a start and no end: this long from the start, about one shot
LARGE_BYTES = 2e9            # a card moment estimated above this is not downloaded in one click
LARGE_UNKNOWN_SECONDS = 600  # without a size estimate, a moment longer than this counts as large
PHOTO_EXT = {"JPEG": ".jpg", "PNG": ".png", "TIFF": ".tif"}
FREE_RESERVE = 200 * 1024 * 1024    # bytes left free on the download folder's drive
# Why a full-size photo didn't come (photos.PhotoError codes), for the messages photo_dl_failed (a cause that may pass,
# so trying again later can help) and photo_dl_never (one that stays: the site gives no such photo).
PHOTO_REASONS = {
    "photo_too_big": f"the file is larger than {ph.ORIGINAL_MAX // 2**20} MB",
    "photo_too_many_pixels": f"the photo is larger than {ph.ORIGINAL_PIXELS // 1_000_000} megapixels "
                             f"or {ph.ORIGINAL_SIDE:,} pixels on a side",
    "photo_wrong_type": "the site gives it only as WebP or GIF, which After Effects and Premiere Pro don't import",
    "photo_not_image": "the site sent something that isn't a picture",
    "photo_bad_image": "the file is damaged",
    "photo_too_small": "the picture is too small to be a photo",
    "photo_no_image": "the page names no photo",
    "photo_search_page": "the link is a search page, not one photo",
    "photo_bad_url": "the link, or an address the site sent it to, isn't a plain https address",
    "photo_blocked": "Shot Library doesn't go to this site",
    "photo_private": "the site's address is inside this network",
    "photo_timeout": "the site took too long",
    "photo_network": "the connection broke off",
    "photo_dns": "the site no longer exists",
    "photo_dns_down": "this Mac has no internet connection",
    "photo_redirects": "the site sent it on too many redirects",
    "photo_encoded": "the site sent it compressed",
    "photo_not_json": "the site's catalog gave a wrong answer",
    "photo_bad_json": "the site's catalog gave a wrong answer",
    "photo_api_error": "the site's catalog gave a wrong answer",
}
PHOTO_LASTING = {"photo_too_big", "photo_too_many_pixels", "photo_wrong_type", "photo_not_image", "photo_bad_image",
                 "photo_too_small", "photo_no_image", "photo_search_page", "photo_bad_url", "photo_blocked",
                 "photo_private", "photo_dns", "photo_encoded"}


def photo_name(link: dict) -> str:
    """The file name of a photo card's full-size photo without its extension: the caption in Latin letters (as a
    film title in an export name) and the start of the link's hash, so another photo with the same caption gets
    its own file and the same card always gets the same one: Breadline-1932_3fa1b2c4."""
    title = link.get("title") or ""
    words = latin_title(title, 60) if latin_words(title) else "photo"
    return f"{words}_{hashlib.sha1(str(link.get('url') or '').encode()).hexdigest()[:8]}"


def photo_error(e: ph.PhotoError) -> ApiError:
    host = e.host or "the site"
    if e.code == "photo_rest":
        return ApiError(503, "photo_dl_rest", host=host, min=max(1, round(e.wait / 60)))
    if e.code == "photo_http":
        reason = f"it answered with error {e.status}" if e.status else "it answered with an error"
    else:
        reason = PHOTO_REASONS.get(e.code, "it gave no photo")
    # A missing page (404, 410) stays missing; other error answers and the rest may pass.
    lasting = e.code in PHOTO_LASTING or (e.code == "photo_http" and e.status in (404, 410))
    return ApiError(502, "photo_dl_never" if lasting else "photo_dl_failed", host=host, reason=reason)


def picture_info(path: Path) -> tuple[str, int, int] | None:
    """Format and size of a saved photo from its header, or None if it is not a JPEG, PNG or TIFF."""
    from PIL import Image

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(path, formats=ph.ORIGINAL_TYPES) as im:
                return im.format, *im.size
    except Exception:      # noqa: BLE001 — not a picture this service saved
        return None


def save_new(body: bytes, folder: Path, name: str) -> Path:
    """body as folder/name, all at once: written to a hidden file first and linked in under its name, so the name
    never shows a half-written file. A file already there under that name (a second press got there first) is
    kept and returned."""
    if shutil.disk_usage(folder).free < len(body) + FREE_RESERVE:
        raise ApiError(507, "host_no_space", folder=str(folder), need=f"{len(body) / 1e6:.0f} MB")
    path = folder / name
    tmp = folder / f".shot-library-{secrets.token_hex(6)}.part"
    try:
        with open(tmp, "xb") as f:
            f.write(body)
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass
        except OSError:
            # A drive without hard links (exFAT, some network shares): a look first, then a rename.
            if not path.exists():
                os.rename(tmp, path)
    except OSError as e:
        raise ApiError(500, "host_copy_failed", folder=str(folder), reason=e.strerror or "write error") from None
    finally:
        tmp.unlink(missing_ok=True)
    return path


def clock(sec: float) -> str:
    s = max(0, int(sec))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def moment(link: dict, duration: float | None) -> tuple[float | None, float | None]:
    """The part of a video card to download, in s: from start to end; MOMENT_SECONDS from the start when only a start
    is set (the card's frame is that moment, so the part opens on it); (None, None) for the whole video. At least one
    second, as the downloader takes."""
    lo, hi = link.get("start"), link.get("end")
    if hi is not None:
        lo = lo or 0.0
    elif lo is not None and lo >= 1:
        hi = lo + MOMENT_SECONDS
    else:
        return None, None
    if duration:
        hi = min(hi, duration)
        lo = min(lo, max(0.0, duration - 1))
    hi = max(hi, lo + 1)
    if lo <= 0 and duration and hi >= duration - 0.5:
        return None, None
    return round(lo, 3), round(hi, 3)


class CardFiles:
    def __init__(self, lib: Library, archive: Archive, downloader: Downloader):
        self.lib, self.mia, self.dl = lib, archive, downloader
        self.photo_locks: dict[str, threading.Lock] = {}
        self.photo_guard = threading.Lock()

    def folder(self) -> Path:
        """The Download tab's latest folder, where video cards download to."""
        try:
            return self.dl.current_folder()
        except DownloadError as e:
            if e.code == "dl_folder_unknown":
                raise ApiError(400, "link_no_folder") from None
            raise

    def archive_file(self, link: dict) -> dict:
        """The archive's file of a clip card: Archive.download, with the card's own record for a clip the server no
        longer remembers from results."""
        if not link.get("ref"):
            raise ApiError(400, "link_no_video")
        return self.mia.download(link["ref"], link)

    def video_start(self, link: dict, folder: Path | None = None) -> dict:
        """Starts the download of a video card's moment, joins one already running, or finds a file already
        downloaded: {"job": id} while it runs, {"file", "folder", "path"} when it is there; both with duration, the
        moment's length in s (None when unknown). A new download goes into folder, checked by the caller (the AE and
        PR buttons: next to the project), by default the Download tab's latest folder."""
        source = VIDEO_KINDS.get(link["kind"])
        if source is None or not link.get("ref"):
            raise ApiError(400, "link_no_download")
        p = self.dl.probe_video(source, link["ref"])
        dur = p.get("duration") if isinstance(p.get("duration"), (int, float)) and p["duration"] > 0 else None
        lo, hi = moment(link, dur)
        length = (hi - lo) if lo is not None else dur
        near = lambda a, b: (a is None and b is None) or (a is not None and b is not None and abs(a - b) < 0.01)  # noqa: E731
        for d in p.get("done") or []:
            if d.get("preset") == "edit" and 0 in (d.get("heights") or []) and near(d.get("start"), lo) \
                    and near(d.get("end"), hi) and d.get("folder") and d.get("file"):
                path = Path(d["folder"]) / d["file"]
                if path.is_file():
                    return {"file": d["file"], "folder": d["folder"], "path": path, "duration": length}
        running = self.dl.find_active(p.get("key") or "", "edit", lo, hi)
        if running is not None:
            return {"job": running["id"], "duration": length}
        plan = ((p.get("plans") or {}).get("edit") or {}).get("0") or {}
        size = max(plan.get("size") or 0, plan.get("source_size") or 0)
        share = (hi - lo) / dur if lo is not None and dur else 1.0
        if (size and size * share > LARGE_BYTES) or (not size and (length is None or length > LARGE_UNKNOWN_SECONDS)):
            raise ApiError(413, "link_too_large", start=clock(lo or 0), length=clock(length) if length else "unknown")
        a, b = None if lo is None else f"{lo:.3f}", None if hi is None else f"{hi:.3f}"
        if folder is not None:
            j = self.dl.start(p["id"], "edit", 0, "wav", a, b, None, "h264", checked=folder)
        else:
            j = self.dl.start(p["id"], "edit", 0, "wav", a, b, str(self.folder()), "h264")
        return {"job": j["id"], "duration": length}

    def photo_file(self, link: dict, folder: Path | None = None) -> tuple[Path, dict]:
        """The full-size photo of a photo card in folder (by default the Download tab's latest folder, the AE and PR
        buttons pass the project's), and what the page shows about it: {"kind": "photo", "done", "file", "folder",
        "bytes", "format", "width", "height"}. A photo its Download saved already is copied from there instead of
        fetched again. Two presses of the same card at once wait for one another and get one file."""
        photos = getattr(self.lib.frames, "photos", None)
        if link.get("kind") != "photo" or not link.get("url"):
            raise ApiError(400, "link_no_download")
        if photos is None:
            raise ApiError(503, "photo_dl_off")
        folder = folder or self.folder()
        base = photo_name(link)
        with self.photo_guard:
            lock = self.photo_locks.setdefault(str(folder / base), threading.Lock())
        with lock:
            path = self._saved_photo(folder, base)
            if path is None and (had := self._downloaded_photo(folder, base)) is not None:
                try:
                    path = save_new(had.read_bytes(), folder, had.name)
                except OSError as e:
                    raise ApiError(500, "host_copy_failed", folder=str(folder),
                                   reason=e.strerror or "read error") from None
            if path is None:
                try:
                    got = photos.original(link["url"])
                except ph.PhotoError as e:
                    raise photo_error(e) from None
                path = save_new(got.body, folder, base + PHOTO_EXT[got.fmt])
            info = picture_info(path)
            if info is None:
                raise ApiError(500, "host_copy_failed", folder=str(folder),
                               reason=f"{path.name} is there already and isn't a JPEG, PNG or TIFF")
        return path, {"kind": "photo", "done": True, "file": path.name, "folder": str(folder),
                      "bytes": path.stat().st_size, "format": info[0], "width": info[1], "height": info[2]}

    @staticmethod
    def _saved_photo(folder: Path, base: str) -> Path | None:
        return next((p for ext in PHOTO_EXT.values() if (p := folder / (base + ext)).is_file()), None)

    def _downloaded_photo(self, folder: Path, base: str) -> Path | None:
        """The photo as the card's Download saved it in the Download tab's folder, when folder is another one."""
        try:
            dl = self.folder()
        except ApiError:
            return None
        try:
            if dl.resolve() == folder.resolve():
                return None
        except (OSError, RuntimeError):
            return None
        return self._saved_photo(dl, base)

    def photo_download(self, board: str, link_id: int) -> dict:
        """Download on a photo card (only from the library page: the photo is fetched on a press of the button)."""
        link = self.lib.board_link(board, link_id)
        if link["kind"] != "photo":
            raise ApiError(400, "link_no_download")
        return self.photo_file(link)[1]

    def link_download(self, board: str, link_id: int) -> dict:
        """The card's Download: an archive clip answers the file for the browser to save, as on the Archives tab;
        a video starts (or finds) the download into the Download tab's folder."""
        link = self.lib.board_link(board, link_id)
        if link["kind"] == "archive":
            return {"kind": "archive", **self.archive_file(link)}
        if link["kind"] == "photo":
            raise ApiError(403, "photo_dl_page_only")
        if link["kind"] not in VIDEO_KINDS:
            raise ApiError(400, "link_no_download")
        got = self.video_start(link)
        if "job" in got:
            return {"kind": "video", "job": got["job"]}
        return {"kind": "video", "file": got["file"], "folder": got["folder"], "done": True}
