"""Frame attributes: shot scores for the filters.

Each attribute is one direction in the vector space: the mean vector of descriptions
of "such a frame" (pos) minus the mean vector of descriptions of "not such a frame" (neg).
A shot's score is the dot product of its vector with this direction, that is, the mean
similarity to pos minus the mean similarity to neg. Descriptions, thresholds and the group
(filter or prefer) are in settings.toml, section [attrs]. Dialogue is scored by its own
rule (pipeline/dialog.py, section [dialog]) and goes into the same file as the last
column. pipeline index writes the scores to attrs.npy in the model's index folder.

Learned rule: if [attrs.<key>] has learned = "path to .npz" (relative to the project
folder), the direction, bias and threshold come from that file (trained on labelled
shots), and pos, neg and threshold are not needed. The score is then vector · d + b.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from pathlib import Path

import numpy as np

KINDS = ("filter", "prefer")


@dataclass
class Attr:
    key: str
    name: str                     # name for people, in English
    kind: str
    threshold: float
    direction: np.ndarray | None  # [dim]; None means the score comes from the dialogue rule
    prompts_id: str
    bias: float = 0.0
    source: str = "prompts"       # prompts: descriptions, learned: a learned rule

    def spec(self) -> dict:
        return {"key": self.key, "name": self.name, "kind": self.kind,
                "threshold": round(self.threshold, 5), "prompts_id": self.prompts_id, "source": self.source}


def attrs_from_settings(table: dict, encode, root: Path | None = None) -> list[Attr]:
    """table: the [attrs] section of settings.toml; encode: texts -> normalized vectors [n, dim];
    root: the folder that learned paths are relative to."""
    out = []
    for key, a in (table or {}).items():
        kind = a.get("kind", "prefer")
        if kind not in KINDS:
            raise ValueError(f"[attrs.{key}]: kind must be filter or prefer, got {kind!r}")
        if a.get("learned"):
            path = (root or Path(".")) / a["learned"]
            with np.load(path, allow_pickle=False) as z:
                d, bias, threshold = z["direction"].astype(np.float32), float(z["bias"]), float(z["threshold"])
            pid = hashlib.sha256(d.tobytes() + np.float32(bias).tobytes()).hexdigest()[:12]
            out.append(Attr(key, a.get("name", key), kind, threshold, d, pid, bias, "learned"))
            continue
        pos, neg = list(a.get("pos", [])), list(a.get("neg", []))
        if not pos or not neg:
            raise ValueError(f"[attrs.{key}]: needs pos and neg descriptions or a learned file")
        threshold = float(a["threshold"])
        d = np.asarray(encode(pos), np.float32).mean(0) - np.asarray(encode(neg), np.float32).mean(0)
        pid = hashlib.sha256(json.dumps([pos, neg, threshold], ensure_ascii=False).encode()).hexdigest()[:12]
        out.append(Attr(key, a.get("name", key), kind, threshold, d, pid))
    return out


# Black-and-white by the model. The chroma spread of the middle thumbnail (pipeline/facts.py) can't tell digitized
# b/w newsreel with the colour noise of its source from a colour frame in one tone (a yellow sunset, a blue sea)
# when it is between BW_LIMIT and BW_BAND. There the shot is b/w if its score along these descriptions is at least
# the model's level (ModelSpec.bw_level). The level was chosen on shots labelled by eye: it catches most b/w shots
# of the band and marks few colour ones, since a wrong mark hides a colour shot from the Color filter.
BW_POS = ["a black and white photo", "a black and white film still", "monochrome archival footage",
          "a grayscale image"]
BW_NEG = ["a color photo", "a color film still", "colorful footage", "a full color image"]


@dataclass(frozen=True)
class BwRule:
    direction: np.ndarray   # [dim], mean of BW_POS minus mean of BW_NEG
    level: float

    def is_bw(self, chroma: float | None, vector: np.ndarray) -> bool:
        from .facts import BW_BAND, BW_LIMIT

        return (chroma is not None and BW_LIMIT <= chroma < BW_BAND
                and float(np.asarray(vector, np.float32) @ self.direction) >= self.level)

    def spec(self) -> dict:
        from .facts import BW_BAND, BW_LIMIT

        pid = hashlib.sha256(json.dumps([BW_POS, BW_NEG], ensure_ascii=False).encode()).hexdigest()[:12]
        return {"band": [BW_LIMIT, BW_BAND], "level": self.level, "prompts_id": pid}


def bw_rule(cfg) -> BwRule | None:
    """The model's b/w rule, None if the model has no level (then chroma alone decides)."""
    if cfg.model.bw_level is None:
        return None
    from server.encoders import TextEncoder

    enc = TextEncoder.for_model(cfg.data_dir, cfg.model)
    d = np.asarray(enc(BW_POS), np.float32).mean(0) - np.asarray(enc(BW_NEG), np.float32).mean(0)
    return BwRule(d, cfg.model.bw_level)


def dialog_attr(rule) -> Attr | None:
    if rule is None:
        return None
    return Attr("dialog", "Dialogue", "filter", rule.threshold, None, rule.prompts_id,
                source="learned" if getattr(rule, "direction", None) is not None else "prompts")


def scores(attrs: list[Attr], vectors: np.ndarray, dialog_scores: np.ndarray | None = None) -> np.ndarray:
    """float16 [shots, attributes] in the order of attrs."""
    v = np.asarray(vectors, np.float32)
    cols = []
    for a in attrs:
        if a.direction is None:
            cols.append(np.zeros(len(v), np.float32) if dialog_scores is None else np.asarray(dialog_scores, np.float32))
        else:
            cols.append(v @ a.direction + np.float32(a.bias))
    return (np.stack(cols, 1) if cols else np.zeros((len(v), 0), np.float32)).astype(np.float16)


def learned_for_other_model(cfg, rule, attrs: list) -> str | None:
    """What is wrong if a learned rule file ([dialog] or [attrs.<key>] learned) was made for another model: its
    direction has another length than the selected model's vectors. None if every learned rule fits."""
    spec = cfg.model
    found = []
    if rule is not None and getattr(rule, "direction", None) is not None:
        found.append(("dialog", (cfg.dialog or {}).get("learned"), rule.direction))
    for a in attrs:
        if a.source == "learned" and a.direction is not None:
            found.append((f"attrs.{a.key}", ((cfg.attrs or {}).get(a.key) or {}).get("learned"), a.direction))
    for name, path, direction in found:
        if len(direction) != spec.dim:
            return (f"[{name}]: the learned file {path} is for another model: its vectors have {len(direction)} "
                    f"numbers, and {spec.name} gives {spec.dim}")
    return None


def load_attrs(cfg, rule=None) -> list[Attr]:
    from server.encoders import TextEncoder

    out = []
    if cfg.attrs:
        enc = TextEncoder.for_model(cfg.data_dir, cfg.model)
        from .config import PROJECT_ROOT

        out = attrs_from_settings(cfg.attrs, enc, PROJECT_ROOT)
    d = dialog_attr(rule)
    return out + ([d] if d else [])
