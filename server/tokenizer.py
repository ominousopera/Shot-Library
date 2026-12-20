"""SigLIP 2 tokenizer (Gemma vocabulary) without third-party packages, numpy only.

The tokenizers library with the full vocabulary takes about 430 MB of memory at peak.
This is the same BPE algorithm with the same merge rules,
with tables in numpy arrays (about 10 MB). It gives the same ids as tokenizers
on Russian and English texts.

build_tables() builds the tables from the model's tokenizer.json (the pipeline does this,
pipeline/siglip.py); the server reads the ready tokenizer.npz.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np

MAX_LEN = 64  # the model was trained on texts of exactly 64 tokens, the tail is padded with <pad>
PAD_ID, EOS_ID = 0, 1
SPACE = "▁"  # how the Gemma vocabulary writes a space
_SHIFT = 18  # token ids are below 2**18, so a pair is encoded in one int64


def normalize(text: str) -> str:
    """How a query is prepared: lower case (the model was trained on it), spaces
    collapsed, ends trimmed. Without this, several spaces in a row would give
    special tokens of the vocabulary."""
    return re.sub(r"\s+", " ", text).strip().lower()


def build_tables(tokenizer_json: Path, out: Path) -> Path:
    """tokenizer.json -> tokenizer.npz: single characters, bytes and merge rules."""
    with open(tokenizer_json, encoding="utf-8") as f:
        model = json.load(f)["model"]
    if model["type"] != "BPE" or not model["byte_fallback"] or model["ignore_merges"]:
        raise ValueError("expected BPE with byte_fallback and without ignore_merges")
    vocab: dict[str, int] = model["vocab"]
    chars = sorted(t for t in vocab if len(t) == 1)
    # There are no byte tokens for bytes that are in the vocabulary themselves (tab and the like): -1.
    byte_ids = np.array([vocab.get(f"<0x{b:02X}>", -1) for b in range(256)], dtype=np.int32)
    keys, new_ids = [], []
    for a, b in model["merges"]:
        keys.append((vocab[a] << _SHIFT) | vocab[b])
        new_ids.append(vocab[a + b])
    keys = np.array(keys, dtype=np.int64)
    ranks = np.arange(len(keys), dtype=np.int32)
    order = np.argsort(keys, kind="stable")
    if np.any(np.diff(keys[order]) == 0):
        raise ValueError("repeated pair in the merge rules")
    tmp = out.with_suffix(".part.npz")
    np.savez(tmp, chars=np.array(chars), char_ids=np.array([vocab[c] for c in chars], dtype=np.int32),
             byte_ids=byte_ids, pair_keys=keys[order], pair_ranks=ranks[order],
             pair_new=np.array(new_ids, dtype=np.int32)[order],
             unk_id=np.array(vocab[model["unk_token"]], dtype=np.int32))
    tmp.replace(out)
    return out


class Tokenizer:
    def __init__(self, path: Path):
        with np.load(path, allow_pickle=False) as z:
            self.char_ids = dict(zip(z["chars"].tolist(), z["char_ids"].tolist()))
            self.byte_ids = z["byte_ids"].tolist()
            self.keys = z["pair_keys"]
            self.ranks = z["pair_ranks"]
            self.new = z["pair_new"]
            self.unk = int(z["unk_id"])

    def _symbols(self, text: str) -> list[int]:
        out = []
        for ch in text:
            i = self.char_ids.get(ch)
            if i is not None:
                out.append(i)
            else:  # the character is not in the vocabulary: its UTF-8 bytes, and if those are missing too, <unk>
                b = [self.byte_ids[x] for x in ch.encode("utf-8")]
                out.extend(b if min(b) >= 0 else [self.unk])
        return out

    def _merge(self, ids: list[int]) -> list[int]:
        """BPE: while there are pairs from the rules, the pair with the lowest rule number
        is merged, the leftmost on a tie (as in tokenizers)."""
        if len(ids) < 2:
            return ids
        ids_arr = np.array(ids, dtype=np.int64)
        while len(ids_arr) > 1:
            pairs = (ids_arr[:-1] << _SHIFT) | ids_arr[1:]
            pos = np.searchsorted(self.keys, pairs)
            pos = np.minimum(pos, len(self.keys) - 1)
            found = self.keys[pos] == pairs
            if not found.any():
                break
            rank = np.where(found, self.ranks[pos], np.iinfo(np.int32).max)
            j = int(np.argmin(rank))
            ids_arr = np.concatenate([ids_arr[:j], [self.new[pos[j]]], ids_arr[j + 2:]])
        return ids_arr.tolist()

    def encode(self, text: str) -> list[int]:
        """Token ids without padding: text, <eos>. The text is already normalized."""
        ids = self._merge(self._symbols(text.replace(" ", SPACE)))
        return ids[:MAX_LEN - 1] + [EOS_ID]

    def __call__(self, texts: list[str]) -> np.ndarray:
        """Texts -> int64 [n, 64], as fed to the model."""
        out = np.full((len(texts), MAX_LEN), PAD_ID, dtype=np.int64)
        for k, t in enumerate(texts):
            ids = self.encode(normalize(t))
            out[k, :len(ids)] = ids
        return out
