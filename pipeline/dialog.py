"""Dialogue shots: scoring while the index is built.

Conversation shots (talking heads, a dialogue at a table, a phone call) stay in the index and in the
results. The "No dialogue" checkbox (no=dialog) hides them when the user wants; it is off by default:
automation doesn't hide shots.

The rule is learned: [dialog] learned = "path to .npz" in settings.toml names a file with the direction d,
the bias b and the threshold trained on labelled shots, and the score is vector · d + b. Shots of films whose
kind in films.csv is in skip_kinds ("visual" in the shipped settings) keep the score but are not marked as
dialogue.

Without learned, [dialog] can hold two lists of descriptions, talk and cutaway, and a threshold (0.02 by
default); the shipped settings have none. The score is then the highest similarity of the shot's vector to talk
minus the highest to cutaway. With either list missing there is no rule, and no shot is marked as dialogue.
The descriptions are encoded by the server's text encoder (ONNX), the same one that encodes queries, so the
build is repeatable and doesn't depend on PyTorch.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np


@dataclass
class DialogRule:
    talk: np.ndarray | None     # [n, dim] normalized vectors of the conversation descriptions
    cutaway: np.ndarray | None  # [m, dim] vectors of the cutaway descriptions
    threshold: float
    prompts_id: str       # checksum of the descriptions and threshold (or of the learned rule), written to the index
    direction: np.ndarray | None = None  # learned rule: score = v · direction + bias
    bias: float = 0.0
    skip_kinds: frozenset = frozenset()  # film kinds whose shots are not marked as dialogue

    def scores(self, vectors: np.ndarray) -> np.ndarray:
        if self.direction is not None:
            v = np.asarray(vectors, dtype=np.float32).reshape(-1, len(self.direction))
            return v @ self.direction + np.float32(self.bias)
        v = np.asarray(vectors, dtype=np.float32).reshape(-1, self.talk.shape[1])
        return (v @ self.talk.T).max(axis=1) - (v @ self.cutaway.T).max(axis=1)

    def is_dialog(self, score: float, film_kind: str | None) -> bool:
        return score > self.threshold and (film_kind or "") not in self.skip_kinds

    def score(self, vector: np.ndarray) -> float:
        return float(self.scores(vector)[0])


def rule_from_settings(table: dict, encode, root: Path | None = None) -> DialogRule | None:
    """table: the [dialog] section of settings.toml; encode: texts -> vectors [n, dim];
    root: the folder the learned path is relative to. Without learned and without descriptions: None."""
    skip = frozenset(table.get("skip_kinds", []))
    if table.get("learned"):
        with np.load((root or Path(".")) / table["learned"], allow_pickle=False) as z:
            d, bias, thr = z["direction"].astype(np.float32), float(z["bias"]), float(z["threshold"])
        pid = hashlib.sha256(d.tobytes() + np.float32(bias).tobytes() + np.float32(thr).tobytes()
                             + json.dumps(sorted(skip)).encode()).hexdigest()[:12]
        return DialogRule(None, None, thr, pid, d, bias, skip)
    talk, cut = list(table.get("talk", [])), list(table.get("cutaway", []))
    if not talk or not cut:
        return None
    threshold = float(table.get("threshold", 0.02))
    pid = hashlib.sha256(json.dumps([talk, cut, threshold], ensure_ascii=False).encode()).hexdigest()[:12]
    return DialogRule(np.asarray(encode(talk), np.float32), np.asarray(encode(cut), np.float32), threshold, pid,
                      skip_kinds=skip)


def load_rule(cfg) -> DialogRule | None:
    from server.encoders import TextEncoder

    if not cfg.dialog:
        return None
    from .config import PROJECT_ROOT

    enc = TextEncoder.for_model(cfg.data_dir, cfg.model)
    return rule_from_settings(cfg.dialog, enc, PROJECT_ROOT)
