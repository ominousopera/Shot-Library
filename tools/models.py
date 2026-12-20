"""Download and check the model files for search and cutting.

  uv run python -m tools.models            install Base, which cutting uses, and the search model chosen in
                                           the settings: So400m as shipped, 6.1 GB to download in all
  uv run python -m tools.models --so400m   also install So400m when the settings choose Base
  uv run python -m tools.models check      check the search and cutting files already in place, download
                                           nothing
  uv run python -m tools.models speech     download the speech model (optional, about 1.6 GB): with whisper.cpp
                                           installed (brew install whisper-cpp), pipeline speech finds what is
                                           said in the films
  uv run python -m tools.models captions   download the model for shot descriptions (optional) and convert it
                                           on this Mac: pipeline captions then describes each shot in one line

Files go to the models folder in data_dir. The weights come only from Google's own repositories on
huggingface.co, at the pinned revision, and every file must match the SHA-256 recorded in
server/models.py. The speech model comes from its publisher's repository there (ggerganov/whisper.cpp), pinned
the same way in pipeline/speech.py. The model for shot descriptions comes from its publisher's repository too,
pinned in pipeline/captions.py, safetensors only, and is converted on this Mac with mlx-vlm and checked again.
Then the command makes the search files (ONNX) from those weights, on this Mac. The cutting model
(transnetv2.onnx) comes with the project, in pipeline/weights.

If a download stops, run the same command again: it continues where it stopped and skips files that
are already in place. The command signs in nowhere and sends nothing but the file requests.
"""

from __future__ import annotations

import argparse
import errno
import http.client
import os
import re
import shutil
import socket
import ssl
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import pipeline  # noqa: F401  (sets ORT_DISABLE_TELEMETRY and HF_HUB_OFFLINE before the libraries are imported)
from server import models

from .common import Progress, Stop, disk_error, free_bytes, gb, load_settings, require_disk, require_folder

# Where the command goes online: only huggingface.co over HTTPS, and from there redirects to the Hugging Face
# file storage (names under .hf.co, for example us.aws.cdn.hf.co). The command goes to no other address.
# SCHEME, HOST and PORT are module constants so that a caller can point them at a server on 127.0.0.1.
SCHEME = "https"
HOST = "huggingface.co"
PORT = 443
STORAGE_SUFFIX = ".hf.co"
TIMEOUT = 60          # s: wait for the connection and for each read (a firewall such as LuLu may hold the connection)
CHUNK = 1 << 20
RESERVE = 10**9       # free space kept on top of what is needed


def service_version(root: Path = Path(__file__).resolve().parent.parent) -> str:
    """VERSION from server/archive.py, the version every User-Agent of the service names. It is read as text:
    importing server.archive would load numpy and the export code just for one string."""
    try:
        m = re.search(r'^VERSION = "([^"]+)"$', (root / "server" / "archive.py").read_text(encoding="utf-8"), re.M)
    except OSError:
        m = None
    return m.group(1) if m else "unknown"


VERSION = service_version()
USER_AGENT = f"shot-library/{VERSION}"

LABEL = {models.BASE.name: "Base", models.SO400M.name: "So400m"}

# File sizes by their SHA-256 (the checksums are in server/models.py): to name the size and check free space
# before the download, and to refuse an answer of another size without downloading it.
SIZES = {
    # Base, weights
    "7b5aedcb8893e31376e129c1ffd7a5392f1a806dbc793ce53eda220c2ec59edf": 276,
    "d14ba2ee3fd816f3de8abaddc31953565128eaf37c73ad4bed32101a98465aff": 394,
    "baec30ea10906f16adb8c18af7a34023002c1746542612b8b41c9f09e1351351": 636,
    "14afe629fe4959b9e0d51e1852b8d9f7ad074f90a1a7125a4fcdd17f06e78fc8": 47_164,
    "cb9140fae3ac5122c972d37adf83e1248471a38147ad76f8215c8872c6fd8322": 34_363_039,
    "6125cacc01fa93bdc98a0c5101cefcd69b2ed1f8ab4f38d86f4ad5984f5dc863": 1_500_985_224,
    # So400m, weights (the other files are the same as for Base)
    "13ee943037e446415ff6e7e406ecf79fd955f482f4ba5b437d3bc10fba7f1362": 537,
    "810ddc85ac019e6b2738b9130ae3602e41eb093a848a297a0ad296ca1f39dc67": 4_542_792_928,
    # ONNX for the server
    "9e8137f42acbb63117dc8d4c0b6fef791479117acd0f4eeb0fbcd9ac1f77a675": 9_458_222,
    "b0a01d84b7f42cc959d47bfa62255f980ae9be26d925b64f8a75952e781ca05c": 393_216_128,
    "3d07af830d15b3bdf5df0a9092db9834f2b9197f6fe972c1dc634e0a862879a0": 171_641_434,
    "74f33e1e43d5e22f6b75907f071378f191f8c18843230d1dd93780c7b5f68c9c": 589_824_128,
    "461306ae148228183ddba6c582e2a2e2e4b8cc8c50ec4effa680fc6988db0003": 845_715_581,
    # The speech model (pipeline/speech.py, MODEL): ggml-large-v3-turbo.bin
    "1fc70f774d38eb169993ac391eea357ef47c88757ef72ee5943879b7e8e2bc69": 1_624_555_275,
    # The caption model (pipeline/captions.py, MODEL): the publisher's files, then the converted ones
    "a4aee8afcf2e0711942cf848899be66016f8d14a889ff9ede07bca099c28f715": 7_756,
    "ddc63e1c717afa86c865bb5e01313d89d72bb53b97ad4a8a03ba8510c0621670": 3_161,
    "a9d356d7bdf1ef4949e3e748e95b8e10ad9d4e2e838eddc38a0a7b6b94d1db8d": 3_353_259,
    "26a93f066e1916adb13453dae5a0c707c0fbc71299ed98779571a907b8e74c61": 5_329_398_688,
    "cb544bd9bfae93dc59b0f22b292f5933573854a7f9b97835c67060d7d910e188": 3_990_429_408,
    "cf3f798ee02ba45f9622aa8892a47369ab667d0afbf154ee7c2212de42e6302d": 76_196,
    "27225450ac9c6529872ee1924fcb0962ff5634834f817040f444118116f4e516": 390,
    "5f9e4d4901a92b997e463c1f46055088b6cca5ca61a6522d1b9f64c4bb81cb42": 12_807_982,
    "316230d6a809701f4db5ea8f8fc862bc3a6f3229c937c174e674ff3ca0a64ac8": 16_710,
    "7768af27c1fafa9cc9011c1dc20067e03f8915e03b63504550e11d5066986d13": 385,
    "ce99b4cb2983d118806ce0a8b777a35b093e2000a503ebde25853284c9dfa003": 6_722_759,
    "9a272b5949a803ab6eadf0703706dab183229952e2b374501d1069d0f6d16557": 84,
    "45de26c103cc699e651049091ade007166e5d078f4b546aa1859cc1348a37fce": 3_391,
    "129835c4ec8cdb7befe00e46e255e337b54350b2cc5c56cd6cae0426deaee676": 3_034_300_809,
    "52e534c41f7b97708329c85f762e5882bf48bd5955a422c6ae74eba321e6048a": 101_944,
    "45fc17c8dd2474af6b493b52483c26c0584b0082d368c480f9fa611e73070040": 991,
    "64267fb0ff932779d9d86768096cdddd05c24e31c23efc5b5a6feb2bd21e04e4": 12_809_321,
    "2984c03425a28d242744e234a5003786fd289b3713db79fe0958c65eb59d85b2": 1_505,
}
# The fp32 network that sits on disk during the export and is deleted afterwards.
EXPORT_TEMP = {models.BASE.name: 343_000_000, models.SO400M.name: 1_660_000_000}


@dataclass
class File:
    name: str
    path: Path
    sha: str
    state: str = "missing"   # ok, missing, bad
    part: int = 0            # how much is already downloaded into .part

    @property
    def size(self) -> int:
        return SIZES[self.sha]

    @property
    def part_path(self) -> Path:
        return self.path.with_name(self.path.name + ".part")


def speech_file(data: Path) -> File:
    from pipeline.speech import MODEL, model_path

    return File(MODEL.name, model_path(data), MODEL.sha256)


def weight_files(data: Path, spec: models.ModelSpec) -> list[File]:
    return [File(n, data / spec.source_dir / n, sha) for n, sha in spec.source_files.items()]


def onnx_files(data: Path, spec: models.ModelSpec) -> list[File]:
    from pipeline.siglip import text_files

    return [File(n, data / spec.onnx_dir / n, spec.files[n]) for n in text_files(spec)]


def inspect(files: list[File], prog: Progress | None = None) -> list[File]:
    """The state of each file: in place with a matching checksum, missing, or not matching."""
    from server.encoders import sha256

    for f in files:
        if f.path.is_file():
            f.state = "ok" if f.path.stat().st_size == f.size and sha256(f.path) == f.sha else "bad"
            if prog:
                prog.add(f.path.stat().st_size)
        else:
            f.state = "missing"
        f.part = f.part_path.stat().st_size if f.part_path.is_file() else 0
    return files


# --- network ---------------------------------------------------------------------------

def base_url() -> str:
    return f"{SCHEME}://{HOST}" + ("" if PORT == 443 else f":{PORT}")


def file_url(spec: models.ModelSpec, name: str) -> str:
    return f"{base_url()}/{spec.repo}/resolve/{spec.revision}/{name}"


def allowed(url: str) -> bool:
    """An address the command may go to: HTTPS, huggingface.co or the Hugging Face storage, without a login."""
    u = urlsplit(url)
    host = (u.hostname or "").lower()
    try:
        port = u.port
    except ValueError:
        return False
    return (u.scheme == SCHEME and u.username is None and u.password is None and port in (None, PORT)
            and (host == HOST or host.endswith(STORAGE_SUFFIX)))


class Redirects(urllib.request.HTTPRedirectHandler):
    """Redirects only to allowed addresses; the hosts the command went to are recorded."""

    def __init__(self, hosts: set[str]):
        self.hosts = hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed(newurl):
            host = urlsplit(newurl).hostname or newurl[:80]
            raise Stop(f"{HOST} sent the download to another site ({host}). The command downloads only from {HOST} "
                       "and its file storage, so it stopped and saved nothing from that site. Try again later. If it "
                       "happens again, report it at https://github.com/ominousopera/shot-library/issues.")
        self.hosts.add(urlsplit(newurl).hostname)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def make_opener(hosts: set[str]) -> urllib.request.OpenerDirector:
    # The certificate is checked (create_default_context). No tokens and no sign-in headers: there are none here.
    return urllib.request.build_opener(Redirects(hosts), urllib.request.HTTPSHandler(context=ssl.create_default_context()))


def python_path() -> str:
    return os.path.realpath(sys.executable)


def connect_error(e: BaseException, name: str) -> Stop:
    """Stop for an error before the answer starts: no network, a firewall holding the connection, a server error,
    a certificate problem."""
    if isinstance(e, urllib.error.HTTPError):
        code = e.code
        if code in (401, 403, 404, 410):
            return Stop(f"{HOST} answered {code} for {name}: the file isn't available at the pinned version. Open "
                        f"{HOST} in a browser to check that the site works. If it does, report it at "
                        "https://github.com/ominousopera/shot-library/issues: the model may have been moved.")
        if code == 429:
            return Stop(f"{HOST} answered 429 for {name}: too many requests. Wait a few minutes and run the same "
                        "command again.")
        return Stop(f"{HOST} answered {code} for {name}: the site has a problem right now. Try again in a few "
                    "minutes: the command continues where it stopped.")
    reason = getattr(e, "reason", e)
    if isinstance(reason, (TimeoutError, socket.timeout)):
        return Stop(f"No answer from {HOST} in {TIMEOUT} s. If a firewall such as LuLu is asking whether "
                    f"{python_path()} may connect to {HOST}, allow it and run the same command again. Otherwise "
                    "check the internet connection.")
    if isinstance(reason, ssl.SSLCertVerificationError):
        return Stop(f"The certificate of {HOST} didn't pass the check, so the command didn't download anything. "
                    "This happens on networks that inspect traffic (some office and public Wi-Fi). Try another "
                    "network.")
    if isinstance(reason, socket.gaierror) or (isinstance(reason, OSError) and reason.errno in (
            errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ECONNREFUSED, errno.ENETDOWN)):
        return Stop(f"Can't reach {HOST}: no internet connection. Connect to the internet and run the same command "
                    "again.")
    return Stop(f"Couldn't connect to {HOST}: {reason}. Check the internet connection and run the same command "
                "again.")


def stalled(name: str, done: int, size: int, why: str) -> Stop:
    return Stop(f"The download of {name} stopped at {gb(done)} of {gb(size)}: {why}. Run the same command again: "
                "it continues from there.")


def download(opener, url: str, f: File, prog: Progress) -> None:
    """Downloads f into .part from where it stopped (Range), checks the size and SHA-256, and only then gives the
    file its name. On a mismatch the .part is deleted."""
    from server.encoders import sha256

    part = f.part_path
    have = part.stat().st_size if part.is_file() else 0
    if have > f.size:
        part.unlink()
        have = 0
    prog.add(have)
    if have < f.size:
        headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
        if have:
            headers["Range"] = f"bytes={have}-"
        try:
            resp = opener.open(urllib.request.Request(url, headers=headers), timeout=TIMEOUT)
        except urllib.error.HTTPError as e:
            if e.code == 416 and have:
                part.unlink()     # the server won't continue from here: the next run starts from the beginning
                raise Stop(f"{HOST} couldn't continue the download of {f.name}, so the unfinished part was deleted. "
                           "Run the same command again to download it from the start.") from None
            raise connect_error(e, f.name) from None
        except (urllib.error.URLError, TimeoutError, ssl.SSLError, http.client.HTTPException, ConnectionError) as e:
            raise connect_error(e, f.name) from None
        with resp:
            if resp.status == 206:
                rng = resp.headers.get("Content-Range", "")
                if not rng.startswith(f"bytes {have}-") or not rng.endswith(f"/{f.size}"):
                    raise Stop(f"{HOST} sent the wrong part of {f.name} ({rng or 'no Content-Range'}). Nothing was "
                               "added to the file. Run the same command again.")
                mode = "ab"
            elif resp.status == 200:
                prog.add(-have)
                have, mode = 0, "wb"
            else:
                raise Stop(f"{HOST} answered {resp.status} for {f.name}. Try again in a few minutes.")
            length = resp.headers.get("Content-Length")
            if length is not None and length.isdigit() and have + int(length) != f.size:
                raise Stop(f"{HOST} offered {f.name} of a different size ({gb(have + int(length))} instead of "
                           f"{gb(f.size)}), so the command didn't download it. Try again later. If it happens again, "
                           "report it at https://github.com/ominousopera/shot-library/issues.")
            f.path.parent.mkdir(parents=True, exist_ok=True)
            with open(part, mode) as out:
                while True:
                    try:
                        chunk = resp.read(min(CHUNK, f.size - have + 1))
                    except (TimeoutError, socket.timeout):
                        raise stalled(f.name, have, f.size, f"no data for {TIMEOUT} s") from None
                    except (http.client.HTTPException, ConnectionError, ssl.SSLError) as e:
                        raise stalled(f.name, have, f.size, f"the connection broke ({type(e).__name__})") from None
                    if not chunk:
                        break
                    if have + len(chunk) > f.size:
                        out.close()
                        part.unlink()
                        raise Stop(f"{HOST} sent more data for {f.name} than expected, so the file was deleted. "
                                   "Run the same command again.")
                    out.write(chunk)
                    have += len(chunk)
                    prog.add(len(chunk))
        if have < f.size:
            raise stalled(f.name, have, f.size, "the connection closed early")
    actual = sha256(part)
    if actual != f.sha:
        part.unlink()
        raise Stop(f"{f.name} downloaded, but it doesn't match its pinned checksum "
                   f"({actual[:12]}… instead of {f.sha[:12]}…), so the command deleted it. Run the same command "
                   "again. If it happens again, report it at https://github.com/ominousopera/shot-library/issues: "
                   f"the file on {HOST} has changed.")
    os.replace(part, f.path)
    prog.file_done()


# --- installation ------------------------------------------------------------------------------

def export_text(src: Path, out: Path, spec: models.ModelSpec) -> dict[str, str]:
    from pipeline.siglip import export_text as run

    return run(src, out, spec)


def make_service_files(data: Path, spec: models.ModelSpec, out=print) -> None:
    """ONNX for the server from the downloaded weights: into a temporary folder, a checksum check, then in place."""
    target = data / spec.onnx_dir
    tmp = target.with_name(f".{target.name}.part")
    if tmp.exists():
        shutil.rmtree(tmp)
    out(f"{LABEL[spec.name]}: making the search files from the weights (under a minute)…")
    sums = export_text(data / spec.source_dir, tmp, spec)
    wrong = [n for n, s in sums.items() if spec.files.get(n) != s]
    if wrong:
        shutil.rmtree(tmp)
        raise Stop(f"The search files made from the {LABEL[spec.name]} weights don't match their pinned checksums "
                   f"({', '.join(wrong)}), so they weren't kept. The installed Python "
                   "packages probably differ from uv.lock: run uv sync --locked, then run this command again.")
    target.mkdir(parents=True, exist_ok=True)
    for n in sums:
        os.replace(tmp / n, target / n)
    shutil.rmtree(tmp)


def specs_for(cfg, so400m: bool) -> list[models.ModelSpec]:
    """Base is always needed (cutting); So400m with the option or when the settings choose it."""
    return [models.BASE] + ([models.SO400M] if so400m or cfg.model == models.SO400M else [])


def data_folder(cfg) -> Path:
    data = cfg.data_dir
    require_disk(data)
    require_folder(data, "data folder")
    return data


def install(so400m: bool = False, cfg=None, specs: list[models.ModelSpec] | None = None, out=print) -> int:
    cfg = cfg or load_settings()
    data = data_folder(cfg)
    specs = specs or specs_for(cfg, so400m)
    models_dir = data / "models"
    try:
        models_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise disk_error(e, "The install") from None

    weights = {s.name: weight_files(data, s) for s in specs}
    service = {s.name: onnx_files(data, s) for s in specs}
    present = [f for fs in (*weights.values(), *service.values()) for f in fs if f.path.is_file()]
    if any(f.size > 10**8 for f in present):
        out("Checking the files already in place…")
    for fs in (*weights.values(), *service.values()):
        inspect(fs)

    get = [(s, f) for s in specs for f in weights[s.name] if f.state != "ok"]
    remake = [s for s in specs if any(f.state != "ok" for f in service[s.name])]
    if not get and not remake:
        out(f"All model files are in place in {models_dir}.")
        return finish(cfg, specs, out)

    down = sum(f.size - min(f.part, f.size) for _, f in get)
    made = sum(f.size for s in remake for f in service[s.name]) + max((EXPORT_TEMP[s.name] for s in remake), default=0)
    for s in specs:
        todo = [f for f in weights[s.name] if f.state != "ok"]
        if todo:
            left = sum(f.size - min(f.part, f.size) for f in todo)
            resume = " (continuing an unfinished download)" if any(f.part for f in todo) else ""
            out(f"{LABEL[s.name]}: downloading {len(todo)} {'file' if len(todo) == 1 else 'files'}, {gb(left)}, "
                f"from {HOST}/{s.repo}{resume}")
        if s in remake:
            out(f"{LABEL[s.name]}: then making the search files, "
                f"{gb(sum(f.size for f in service[s.name]))} on disk")
    free = free_bytes(models_dir)
    if free < down + made + RESERVE:
        raise Stop(f"Not enough space for the models: they need {gb(down + made)} plus {gb(RESERVE)} to spare, and "
                   f"{gb(free)} is free on the drive with {models_dir}. Free up space and run the same command again.")

    hosts = {HOST}
    try:
        for _, f in get:
            if f.state == "bad":
                out(f"{f.path} doesn't match its checksum: downloading it again.")
                f.path.unlink()
        if get:
            opener = make_opener(hosts)
            prog = Progress("Downloading", sum(f.size for _, f in get), len(get))
            try:
                for spec, f in get:
                    download(opener, file_url(spec, f.name), f, prog)
            finally:
                prog.close()
            out(f"Downloaded {gb(down)} from {', '.join(sorted(hosts))}.")
        for s in remake:
            make_service_files(data, s, out)
    except OSError as e:
        raise disk_error(e, "The install", "Finished files are kept.", ": it continues where it stopped") from None
    out(f"The model files are ready in {models_dir}.")
    return finish(cfg, specs, out)


def install_speech(cfg=None, out=print) -> int:
    """The whisper.cpp model for pipeline speech: one file, resumed like the others, checked by its SHA-256."""
    from pipeline.speech import INSTALL_HINT, MODEL, whisper_cli

    cfg = cfg or load_settings()
    data = data_folder(cfg)
    f = speech_file(data)
    if f.path.is_file():
        out("Checking the speech model already in place…")
    inspect([f])
    if f.state == "ok":
        out(f"The speech model is in place: {f.path}.")
    else:
        left = f.size - min(f.part, f.size)
        resume = " (continuing an unfinished download)" if f.part else ""
        out(f"Speech model: downloading {f.name}, {gb(left)}, from {HOST}/{MODEL.repo}{resume}")
        try:
            f.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise disk_error(e, "The install") from None
        free = free_bytes(f.path.parent)
        if free < left + RESERVE:
            raise Stop(f"Not enough space for the speech model: it needs {gb(left)} plus {gb(RESERVE)} to spare, and "
                       f"{gb(free)} is free on the drive with {f.path.parent}. Free up space and run the same command "
                       "again.")
        hosts = {HOST}
        try:
            if f.state == "bad":
                out(f"{f.path} doesn't match its checksum: downloading it again.")
                f.path.unlink()
            prog = Progress("Downloading", f.size, 1)
            try:
                download(make_opener(hosts), f"{base_url()}/{MODEL.repo}/resolve/{MODEL.revision}/{MODEL.name}",
                         f, prog)
            finally:
                prog.close()
        except OSError as e:
            raise disk_error(e, "The install", "The unfinished part is kept.", ": it continues where it stopped") from None
        out(f"Downloaded {gb(left)} from {', '.join(sorted(hosts))}. The speech model is ready: {f.path}.")
    if whisper_cli() is None:
        out(f"whisper.cpp isn't installed yet: {INSTALL_HINT.split(',')[0]}. Then run uv run python -m pipeline speech.")
    else:
        out("Next: press Recognize under Speech in Settings. Or run uv run python -m pipeline speech, then quit "
            "Shot Library and open it again.")
    return 0


def convert_captions(source: Path, out_dir: Path) -> dict[str, str]:
    """Converts the publisher's files of the caption model into MLX weights in out_dir with mlx-vlm on this Mac and
    returns the SHA-256 of every file written there. Nothing is downloaded: source is a folder, the hub is offline
    (pipeline/__init__.py), and no code from the model's repository runs (trust_remote_code stays off)."""
    import contextlib
    import io

    from mlx_vlm.convert import convert
    from pipeline.captions import MODEL
    from server.encoders import sha256

    with contextlib.redirect_stdout(io.StringIO()):          # mlx-vlm prints its own progress lines
        convert(hf_path=str(source), mlx_path=str(out_dir), quantize=True, q_bits=MODEL.bits,
                q_group_size=MODEL.group_size, trust_remote_code=False)
    return {p.relative_to(out_dir).as_posix(): sha256(p) for p in sorted(out_dir.rglob("*")) if p.is_file()}


def install_captions(cfg=None, out=print) -> int:
    """The caption model for pipeline captions: the publisher's files at the pinned revision, each checked by its
    SHA-256, converted on this Mac into a smaller MLX model, which is checked against its own SHA-256 too. The
    publisher's files are deleted once the converted model is in place: the step reads only the converted one."""
    from pipeline.captions import MODEL, model_dir
    from server.encoders import sha256

    cfg = cfg or load_settings()
    data = data_folder(cfg)
    target = model_dir(data)
    converted = [File(n, target / n, s) for n, s in MODEL.converted.items()]
    if target.is_dir():
        out("Checking the model for shot descriptions already in place…")
        inspect(converted)
        # Finder leaves .DS_Store in any folder it opens: not a reason to download the model again.
        extra = sorted(p.relative_to(target).as_posix() for p in target.rglob("*")
                       if p.is_file() and p.name != ".DS_Store"
                       and p.relative_to(target).as_posix() not in MODEL.converted)
        if all(f.state == "ok" for f in converted) and not extra:
            out(f"The model for shot descriptions is in place: {target}. Next: uv run python -m pipeline captions.")
            return 0
    source = data / "models" / MODEL.source_dir
    files = inspect([File(n, source / n, s) for n, s in MODEL.source.items()])
    get = [f for f in files if f.state != "ok"]
    left = sum(f.size - min(f.part, f.size) for f in get)
    made = sum(f.size for f in converted)
    if get:
        resume = " (continuing an unfinished download)" if any(f.part for f in get) else ""
        out(f"Model for shot descriptions: downloading {len(get)} {'file' if len(get) == 1 else 'files'}, "
            f"{gb(left)}, from {HOST}/{MODEL.repo}{resume}; then converting it on this Mac to {gb(made)}")
    try:
        source.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise disk_error(e, "The install") from None
    free = free_bytes(source)
    if free < left + made + RESERVE:
        raise Stop(f"Not enough space for the model for shot descriptions: it needs {gb(left + made)} plus "
                   f"{gb(RESERVE)} to spare, "
                   f"and {gb(free)} is free on the drive with {source}. Free up space and run the same command again.")
    hosts = {HOST}
    new = target.with_name(target.name + ".new")
    try:
        for f in get:
            if f.state == "bad":
                out(f"{f.path} doesn't match its checksum: downloading it again.")
                f.path.unlink()
        if get:
            opener = make_opener(hosts)
            prog = Progress("Downloading", sum(f.size for f in get), len(get))
            try:
                for f in get:
                    download(opener, f"{base_url()}/{MODEL.repo}/resolve/{MODEL.revision}/{f.name}", f, prog)
            finally:
                prog.close()
            out(f"Downloaded {gb(left)} from {', '.join(sorted(hosts))}.")
        out("Converting the model for shot descriptions on this Mac (a few minutes)…")
        if new.exists():
            shutil.rmtree(new)
        try:
            sums = convert_captions(source, new)
        except OSError:
            raise
        except Exception as e:  # noqa: BLE001 — the converter's own errors: one line instead of a traceback
            shutil.rmtree(new, ignore_errors=True)
            raise Stop(f"Converting the model for shot descriptions failed: {str(e).rstrip('.')}. Check that the "
                       "project's packages are the pinned ones (uv sync --locked) and run the same command again: "
                       "the downloaded files are kept.") from None
        if sums != MODEL.converted:
            differ = sorted(set(sums) ^ set(MODEL.converted) | {n for n in sums if MODEL.converted.get(n) != sums[n]})
            shutil.rmtree(new)
            raise Stop(f"The converted model for shot descriptions doesn't match its pinned checksums "
                       f"({', '.join(differ[:3])}), so the command kept nothing of it. Check that the project's "
                       "packages are the pinned ones (uv sync --locked) and run the same command again.")
        if target.exists():
            shutil.rmtree(target)
        os.replace(new, target)
        # The publisher's files were only the converter's input. The folder name is fixed, never empty.
        shutil.rmtree(data / "models" / MODEL.source_dir)
    except OSError as e:
        raise disk_error(e, "The install", "Finished files are kept.", ": it continues where it stopped") from None
    out(f"The model for shot descriptions is ready: {target}. Next: uv run python -m pipeline captions.")
    return 0


def finish(cfg, specs, out) -> int:
    if models.SO400M in specs and cfg.model != models.SO400M:
        out("To search with So400m, the default model, delete the [model] lines from settings.local.toml. "
            "Then run uv run python -m pipeline all, then quit Shot Library and open it again "
            "(GUIDE.md, Search model).")
    return 0


# --- check -----------------------------------------------------------------------------------

def describe(what: str, folder: Path, files: list[File]) -> str:
    missing = [f.name for f in files if f.state == "missing" and not f.part]
    partial = [f"{f.name} ({gb(f.part)} of {gb(f.size)})" for f in files if f.state == "missing" and f.part]
    bad = [f.name for f in files if f.state == "bad"]
    if not (missing or partial or bad):
        return f"{what}, {folder}: in place, {len(files)} files."
    if len(missing) == len(files):
        return f"{what}, {folder}: not installed yet."
    parts = []
    if missing:
        parts.append("missing " + ", ".join(missing))
    if partial:
        parts.append("partly downloaded " + ", ".join(partial))
    if bad:
        parts.append("checksum doesn't match " + ", ".join(bad))
    return f"{what}, {folder}: " + "; ".join(parts) + "."


def check(cfg=None, out=print) -> int:
    from pipeline.transnet_onnx import MODEL_PATH, MODEL_SHA256, RESTORE
    from server.encoders import sha256

    cfg = cfg or load_settings()
    data = data_folder(cfg)
    problems = []
    if not MODEL_PATH.is_file():
        out(f"Cutting model {MODEL_PATH}: missing. {RESTORE}.")
        problems.append("cut")
    elif sha256(MODEL_PATH) != MODEL_SHA256:
        out(f"Cutting model {MODEL_PATH}: checksum doesn't match, the file is damaged or was replaced. {RESTORE}.")
        problems.append("cut")
    else:
        out(f"Cutting model {MODEL_PATH.name}: in place.")
    needed = specs_for(cfg, False)
    for spec in (models.BASE, models.SO400M):
        w = weight_files(data, spec)
        s = onnx_files(data, spec)
        everything = w + s
        if spec not in needed and not any(f.path.exists() or f.part_path.exists() for f in everything):
            out(f"{LABEL[spec.name]}: not installed (optional: {models.install_command(spec)}).")
            continue
        total = sum(f.path.stat().st_size for f in everything if f.path.is_file())
        prog = Progress(f"Checking {LABEL[spec.name]}", total, len(everything))
        try:
            inspect(everything, prog)
        finally:
            prog.close()
        out(describe(f"{LABEL[spec.name]} weights", data / spec.source_dir, w))
        out(describe(f"{LABEL[spec.name]} search files", data / spec.onnx_dir, s))
        if spec in needed and any(f.state != "ok" for f in everything):
            problems.append(spec.name)
        elif spec not in needed and any(f.state != "ok" for f in everything):
            out(f"{LABEL[spec.name]} isn't complete. To finish it: {models.install_command(spec)}")
    if any(p != "cut" for p in problems):
        flag = models.SO400M if models.SO400M.name in problems else None
        out(f"Some model files are missing or damaged. Install them with: {models.install_command(flag)}")
        return 1
    if problems:
        return 1
    out("Everything Shot Library needs for search and cutting is in place.")
    return 0


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m tools.models", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", nargs="?", choices=["install", "check", "speech", "captions"], default="install",
                   help="install (the default), check, speech (the optional speech model) or captions (the optional "
                        "model for shot descriptions)")
    p.add_argument("--so400m", action="store_true", help="also install the larger So400m search model")
    a = p.parse_args(argv)
    try:
        say = lambda s: print(s, flush=True)   # noqa: E731  lines at once, also when output goes to a file
        if a.command == "speech":
            code = install_speech(out=say)
        elif a.command == "captions":
            code = install_captions(out=say)
        else:
            code = check(out=say) if a.command == "check" else install(a.so400m, out=say)
    except Stop as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        sys.exit("\nStopped. Run the same command again to continue: finished files are kept.")
    except OSError as e:
        sys.exit(str(disk_error(e, "The command")))
    sys.exit(code)


if __name__ == "__main__":
    main()
