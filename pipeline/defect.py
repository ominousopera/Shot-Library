"""Defect score of a shot and the length of the mean frame vector.

Both numbers are computed while the index is built, from the index folder already written and data/stats,
and go into the columns shots.mean_norm and shots.defect. The server subtracts [order] defect_weight · defect
from a shot's score; it doesn't read mean_norm.

mean_norm is the length of the mean of the shot's normalized frame vectors. The shot vector in the index is
that mean stretched back to length 1; for a shot with two different setups the mean is short, the stretch
is strong, and the match with a query comes out too high. The score multiplied by mean_norm equals the
mean score of the shot's frames.

defect is the probability of a hard defect (two setups, a transition, a title card, a damaged picture, shorter
than 0.5 s) from a logistic regression on shot features. Talking heads and subtitles don't count as defects:
they can be needed. The coefficients are in the JSON file from [defect] model, learned from shots labelled by
eye. The features (index_features) are the same in training and in the build: they are read from a finished
index folder, so training can be repeated on any index of the same shots.

Features: duration, number of frame vectors, similarity of frame vectors to each other (v_min the lowest, v_adj
between neighbours, v_fl first and last, v_split two parts at the best split), dialogue score, motion,
frame attribute scores, picture jump inside (inner_jump), the highest TransNetV2 probabilities inside the
shot and at its edges. Film type, recognized text, neighbouring cuts and brightness are not features.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from server.search import open_readonly

ATTRS = ("interior", "crowd", "portrait", "night", "aerial", "text", "wide", "close", "nopeople", "day", "screen")
RAW = ("dur", "nf", "v_min", "v_adj", "v_fl", "v_split", "dialog_score", "motion",
       *(f"a_{k}" for k in ATTRS), "step", "tn_single", "tn_many", "many_in", "many_out")
VEC = ("v_min", "v_adj", "v_fl", "v_split")   # empty for a one-frame shot: "missing" flag and 1
SHORT = 0.5
TN_EDGE = 3        # as in inner_jump: frames at the very edge of a shot are the tail of the neighbouring setup
TN_MIN = 6         # this many frames must remain inside
EDGE_FROM, EDGE_TO, EDGE_MIN = 3, 13, 16   # dissolve tail at an edge: frames 3–12 from the start and from the end


def vector_stats(f: np.ndarray) -> tuple[float, float, float, float, float]:
    """(mean_norm, v_min, v_adj, v_fl, v_split) from the shot's frame vectors f [n, dim]."""
    f = np.asarray(f, np.float32)
    f = f / np.maximum(np.linalg.norm(f, axis=1, keepdims=True), 1e-9)
    n = len(f)
    mean_norm = float(np.linalg.norm(f.mean(0))) if n else 0.0
    if n < 2:
        return mean_norm, np.nan, np.nan, np.nan, np.nan
    sim = f @ f.T
    adj = np.einsum("ij,ij->i", f[:-1], f[1:])
    cs = np.cumsum(f, 0, dtype=np.float64)
    c = np.arange(1, n)
    a = cs[:-1] / c[:, None]                   # mean of the first c frames
    b = (cs[-1] - cs[:-1]) / (n - c)[:, None]  # mean of the rest
    cos = (a * b).sum(1) / (np.linalg.norm(a, axis=1) * np.linalg.norm(b, axis=1) + 1e-9)
    return mean_norm, float(sim.min()), float(adj.min()), float(sim[0, -1]), float(min(1.0, cos.min()))


def transnet_stats(single: np.ndarray | None, many: np.ndarray | None, first: int, n: int) -> tuple:
    """(tn_single, tn_many, many_in, many_out): the highest TransNetV2 probabilities of a hard and a gradual
    transition inside the shot without its edges, and of a gradual one at the start and at the end.
    NaN: no data or the shot is short."""
    out = [np.nan] * 4
    if single is None or many is None:
        return tuple(out)
    lo, hi = first + TN_EDGE, first + n - TN_EDGE
    if hi - lo >= TN_MIN and hi <= len(single):
        out[0], out[1] = float(single[lo:hi].max()), float(many[lo:hi].max())
    if n >= EDGE_MIN and first + n <= len(many):
        out[2] = float(many[first + EDGE_FROM:first + EDGE_TO].max())
        out[3] = float(many[first + n - EDGE_TO:first + n - EDGE_FROM].max())
    return tuple(out)


def index_features(index_dir: Path, stats_dir: Path | None) -> tuple[dict[str, np.ndarray], np.ndarray]:
    """Features of all shots of a finished index (raw, with NaN) and mean_norm by rows of vectors.npy.
    Frame vectors are read in chunks from frames.npy, TransNetV2 probabilities from
    stats_dir/<hash>.transnet.npz (no file or an unreadable one: NaN, the model uses the median)."""
    conn = open_readonly(index_dir / "index.db")
    try:
        meta = dict(conn.execute("SELECT key, value FROM meta"))
        hashes = dict(conn.execute("SELECT id, file_hash FROM films"))
        cols = {r[1] for r in conn.execute("PRAGMA table_info(shots)")}
        jump = "inner_jump" if "inner_jump" in cols else "NULL"
        rows = conn.execute(f"SELECT row, film_id, end_time - start_time, frame_lo, frame_hi, first_index, "
                            f"frame_count, dialog_score, motion, {jump} FROM shots ORDER BY row").fetchall()
    finally:
        conn.close()
    n = len(rows)
    raw = {k: np.full(n, np.nan, np.float64) for k in RAW}
    mean_norm = np.zeros(n, np.float32)
    frames = np.load(index_dir / "frames.npy", mmap_mode="r", allow_pickle=False)
    keys = [a["key"] for a in json.loads(meta.get("attrs") or "[]")]
    attrs = np.load(index_dir / "attrs.npy", allow_pickle=False) if keys else np.zeros((n, 0), np.float16)
    for k in ATTRS:
        if k in keys:
            raw[f"a_{k}"] = attrs[:, keys.index(k)].astype(np.float64)
    tn_film, tn = None, (None, None)
    for i, (row, fid, dur, lo, hi, first, count, dscore, motion, jmp) in enumerate(rows):
        if fid != tn_film:
            tn_film, tn = fid, _transnet(stats_dir, hashes[fid])
        st = vector_stats(frames[lo:hi])
        mean_norm[i] = st[0]
        raw["v_min"][i], raw["v_adj"][i], raw["v_fl"][i], raw["v_split"][i] = st[1:]
        raw["tn_single"][i], raw["tn_many"][i], raw["many_in"][i], raw["many_out"][i] = \
            transnet_stats(tn[0], tn[1], first, count)
        raw["dur"][i], raw["nf"][i] = dur, hi - lo
        raw["dialog_score"][i] = dscore
        raw["motion"][i] = np.nan if motion is None else motion
        raw["step"][i] = np.nan if jmp is None else jmp
    return raw, mean_norm


def _transnet(stats_dir: Path | None, file_hash: str) -> tuple:
    from .transnet_onnx import read_probabilities

    saved = read_probabilities(stats_dir / f"{file_hash}.transnet.npz") if stats_dir is not None else None
    return (saved[0].astype(np.float32), saved[1].astype(np.float32)) if saved else (None, None)


def expand(raw: dict[str, np.ndarray]) -> tuple[np.ndarray, list[str]]:
    """Model columns from raw features, NaN not filled yet (except VEC: they have a "missing" flag)."""
    cols, names = [], []

    def add(x, name):
        cols.append(np.asarray(x, np.float64))
        names.append(name)

    add(np.log(np.maximum(raw["dur"], 0.04)), "log_dur")
    add(raw["dur"] < SHORT, "short")
    add(np.log(np.maximum(raw["nf"], 1)), "log_nf")
    for k in VEC:
        add(np.isnan(raw[k]), f"{k}_na")
        add(np.nan_to_num(raw[k], nan=1.0), k)
    for k in RAW[6:]:
        add(raw[k], k)
    return np.stack(cols, 1), names


@dataclass
class Model:
    """Logistic regression on normalized features. fill is what replaces empty values (the median over all
    shots of the index at training), mu and sd are the normalization, w and b the weights and the intercept."""
    target: str
    lam: float
    names: list
    fill: list
    mu: list
    sd: list
    w: list
    b: float
    note: str = ""

    def design(self, raw: dict[str, np.ndarray]) -> np.ndarray:
        X, names = expand(raw)
        if names != list(self.names):
            raise ValueError(f"defect model expects features {self.names}, index gives {names}")
        X = np.where(np.isnan(X), np.asarray(self.fill, np.float64), X)
        return (X - np.asarray(self.mu)) / np.asarray(self.sd)

    def prob(self, raw: dict[str, np.ndarray]) -> np.ndarray:
        z = self.design(raw) @ np.asarray(self.w) + self.b
        return 1 / (1 + np.exp(-z))

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=1) + "\n")

    @classmethod
    def load(cls, path: Path) -> "Model":
        try:
            d = json.loads(Path(path).read_text(encoding="utf-8"))
            m = cls(**d)
        except (OSError, ValueError, TypeError) as e:
            raise ValueError(f"defect model {path} cannot be read ({e}). {restore_hint(path)}") from None
        k = len(m.names)
        lists = (m.fill, m.mu, m.sd, m.w)
        if not all(isinstance(x, list) and len(x) == k for x in lists):
            raise ValueError(f"defect model {path} is damaged: lists of different length. {restore_hint(path)}")
        number = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and np.isfinite(v)  # noqa: E731
        if not (all(number(v) for x in lists for v in x) and number(m.b) and all(v > 0 for v in m.sd)):
            raise ValueError(f"defect model {path} is damaged: a value isn't a number or a spread isn't above 0. "
                             f"{restore_hint(path)}")
        return m

    @property
    def id(self) -> str:
        import hashlib

        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()[:12]


def fit_lr(X: np.ndarray, y: np.ndarray, lam: float) -> np.ndarray:
    """Logistic regression with L2 (the intercept is not penalized), Newton's method. The last
    element of the result is the intercept."""
    Xb = np.hstack([X, np.ones((len(X), 1))])
    w = np.zeros(Xb.shape[1])
    R = lam * np.eye(Xb.shape[1])
    R[-1, -1] = 0
    for _ in range(50):
        p = 1 / (1 + np.exp(-Xb @ w))
        g = Xb.T @ (p - y) + R @ w
        H = (Xb * (p * (1 - p))[:, None]).T @ Xb + R
        step = np.linalg.solve(H, g)
        w -= step
        if np.abs(step).max() < 1e-9:
            break
    return w


def fit(raw: dict[str, np.ndarray], rows: np.ndarray, y: np.ndarray, lam: float, target: str,
        note: str = "") -> Model:
    """Model from the features of all shots in raw (medians and normalization come from them) and labels y
    for the rows listed in rows (a row can repeat: one shot in the results of several queries)."""
    X, names = expand(raw)
    fill = np.nanmedian(np.where(np.isnan(X).all(0), 0.0, X), axis=0)
    X = np.where(np.isnan(X), fill, X)
    mu, sd = X.mean(0), X.std(0)
    sd = np.where(sd > 0, sd, 1.0)
    w = fit_lr((X[rows] - mu) / sd, np.asarray(y, np.float64), lam)
    r = lambda a: [round(float(x), 10) for x in a]  # noqa: E731
    return Model(target=target, lam=lam, names=names, fill=r(fill), mu=r(mu), sd=r(sd), w=r(w[:-1]),
                 b=round(float(w[-1]), 10), note=note)


def annotate(index_dir: Path, stats_dir: Path | None, model: Model | None) -> dict:
    """Writes the columns mean_norm and defect (empty without a model) and meta defect_model into a finished
    index.db. Returns a summary for printing."""
    raw, mean_norm = index_features(index_dir, stats_dir)
    p = model.prob(raw) if model is not None else None
    conn = sqlite3.connect(index_dir / "index.db")
    try:
        with conn:
            conn.executemany("UPDATE shots SET mean_norm = ?, defect = ? WHERE row = ?",
                             ((round(float(m), 5), None if p is None else round(float(p[i]), 5), i)
                              for i, m in enumerate(mean_norm)))
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('defect_model', ?)",
                         (f"{model.target} {model.id}" if model is not None else "",))
    finally:
        conn.close()
    return {"defect_model": model.id if model is not None else "",
            "defect_high": int((p > 0.5).sum()) if p is not None else 0}


def restore_hint(path: Path) -> str:
    """How to get a shipped model file back: by its path inside the project, quoted for the shell."""
    import shlex

    from .config import PROJECT_ROOT

    p = Path(path)
    try:
        p = p.resolve().relative_to(PROJECT_ROOT.resolve())
    except ValueError:
        return ("Put a good copy of the file there, or delete the [defect] model line from settings.local.toml to use "
                "the model that comes with Shot Library")
    return (f"Restore it with git checkout -- {shlex.quote(p.as_posix())} in the project folder; if the project came "
            "as a ZIP, download the ZIP again and copy that file from it")


def load_model(cfg) -> Model | None:
    """Model from [defect] model (path relative to the project folder). No key: no defect score."""
    from .config import PROJECT_ROOT

    path = (cfg.defect or {}).get("model")
    if not path:
        return None
    p = Path(path)
    return Model.load(p if p.is_absolute() else PROJECT_ROOT / p)
