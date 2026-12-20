"""Embedding models known to the pipeline and the server, and the checksums of their files.

The line [model] name in settings.toml selects the model in use (server/config.py, model_spec).
model_id is written into the index when it is built. The server does not work with an index built by
another model: vectors of different models cannot be compared.

Each model has its own places in the data folder: Google's weights, the text part in ONNX for the server,
frame vectors and the index. Cutting into shots (pipeline/recut.py, recheck.py, repair.py) always uses
the frame vectors of CUT_MODEL: its thresholds were chosen on them, so the Base vectors stay on disk
even when another model is in use.

The command uv run python -m tools.models installs the weights and exports ONNX (Base and the search model
from the settings, So400m in the shipped settings.toml): weights from the pinned revision on huggingface.co,
checked against the checksums below, exported by pipeline/siglip.py, export_text. ONNX is made from the
weights on this Mac by the same command (tools.models check checks the files without downloading); the ONNX
checksums below are those of the files this export gives.
"""

from __future__ import annotations

from dataclasses import dataclass, field

PREP = "prep1"  # version of frame and text preparation: when it changes, the index must be rebuilt
TOKENIZER = "tokenizer.npz"
TOKEN_TABLE = "token_embedding.f16.npy"


@dataclass(frozen=True)
class ModelSpec:
    name: str                 # name in [model] name
    repo: str                 # weights repository on Hugging Face
    revision: str             # weights revision
    dim: int                  # vector length
    source_dir: str           # Google's weights, relative to the data folder
    source_files: dict = field(hash=False)   # weights file -> SHA-256 (checked before loading)
    onnx_dir: str = ""        # files for the server, relative to the data folder
    files: dict = field(default_factory=dict, hash=False)   # file in onnx_dir -> SHA-256
    text_variant: str = "int8mlp"
    index_dir: str = "index"           # search index, relative to the data folder
    embeddings_dir: str = "embeddings"  # frame vectors <hash>.frames.npz, relative to the data folder
    # Multiplier for the [order] weights (penalties, "these first", the film mixing margin): the spread of
    # query similarity to all shots differs from Base for this model, and a penalty in the same numbers would
    # weigh differently for it. The value is the ratio of the typical spread (standard deviation) of query
    # similarity to shots, this model to Base. The numbers in [order] stay as they are.
    order_scale: float = 1.0
    # If the best shot's similarity is below this, the library has no close matches and the results are only
    # "nearest". The value is meant to keep queries that have matching material above it. None: no such sign.
    close_match: float | None = None
    # Black-and-white by the model (pipeline/attrs.py, BwRule): a shot whose middle thumbnail has a chroma spread
    # between BW_LIMIT and BW_BAND (pipeline/facts.py) is b/w if its vector's b/w score is at least this.
    # None: chroma only.
    bw_level: float | None = None

    @property
    def model_id(self) -> str:
        return f"{self.repo}@{self.revision}/{PREP}"


BASE = ModelSpec(
    name="siglip2-base-256",
    repo="google/siglip2-base-patch16-256",
    revision="3f9f96cb90da5dbc758b01813f2f6f1aee24c1ab",
    dim=768,
    source_dir="models/siglip2-base-patch16-256",
    source_files={
        "config.json": "7b5aedcb8893e31376e129c1ffd7a5392f1a806dbc793ce53eda220c2ec59edf",
        "preprocessor_config.json": "d14ba2ee3fd816f3de8abaddc31953565128eaf37c73ad4bed32101a98465aff",
        "special_tokens_map.json": "baec30ea10906f16adb8c18af7a34023002c1746542612b8b41c9f09e1351351",
        "tokenizer_config.json": "14afe629fe4959b9e0d51e1852b8d9f7ad074f90a1a7125a4fcdd17f06e78fc8",
        "tokenizer.json": "cb9140fae3ac5122c972d37adf83e1248471a38147ad76f8215c8872c6fd8322",
        "model.safetensors": "6125cacc01fa93bdc98a0c5101cefcd69b2ed1f8ab4f38d86f4ad5984f5dc863",
    },
    onnx_dir="models/siglip2-onnx",
    # Text only, with int8 in the MLP layers: the pipeline computes image vectors in PyTorch.
    files={
        "tokenizer.npz": "9e8137f42acbb63117dc8d4c0b6fef791479117acd0f4eeb0fbcd9ac1f77a675",
        "token_embedding.f16.npy": "b0a01d84b7f42cc959d47bfa62255f980ae9be26d925b64f8a75952e781ca05c",
        "text.int8mlp.onnx": "3d07af830d15b3bdf5df0a9092db9834f2b9197f6fe972c1dc634e0a862879a0",
    },
    text_variant="int8mlp",
    index_dir="index",
    embeddings_dir="embeddings",
    order_scale=1.0,
    close_match=0.115,
    bw_level=0.025,   # marks as many shots of the chroma band as So400m's level does
)

SO400M = ModelSpec(
    name="siglip2-so400m-256",
    repo="google/siglip2-so400m-patch16-256",
    revision="e8708ab72d125807e45b36fb7d4e0aacbb59f379",
    dim=1152,
    source_dir="models/siglip2-so400m-patch16-256",
    # The tokenizer is the same as Base's (Gemma vocabulary): the tokenizer.json and tokenizer.npz checksums match.
    source_files={
        "config.json": "13ee943037e446415ff6e7e406ecf79fd955f482f4ba5b437d3bc10fba7f1362",
        "preprocessor_config.json": "d14ba2ee3fd816f3de8abaddc31953565128eaf37c73ad4bed32101a98465aff",
        "special_tokens_map.json": "baec30ea10906f16adb8c18af7a34023002c1746542612b8b41c9f09e1351351",
        "tokenizer_config.json": "14afe629fe4959b9e0d51e1852b8d9f7ad074f90a1a7125a4fcdd17f06e78fc8",
        "tokenizer.json": "cb9140fae3ac5122c972d37adf83e1248471a38147ad76f8215c8872c6fd8322",
        "model.safetensors": "810ddc85ac019e6b2738b9130ae3602e41eb093a848a297a0ad296ca1f39dc67",
    },
    onnx_dir="models/siglip2-so400m-onnx",
    files={
        "tokenizer.npz": "9e8137f42acbb63117dc8d4c0b6fef791479117acd0f4eeb0fbcd9ac1f77a675",
        "token_embedding.f16.npy": "74f33e1e43d5e22f6b75907f071378f191f8c18843230d1dd93780c7b5f68c9c",
        "text.int8mlp.onnx": "461306ae148228183ddba6c582e2a2e2e4b8cc8c50ec4effa680fc6988db0003",
    },
    text_variant="int8mlp",
    index_dir="index-so400m",
    embeddings_dir="embeddings-so400m",
    order_scale=1.039517843145137,   # ratio of its similarity spread to Base's
    close_match=0.112,
    bw_level=0.015,
)

MODELS: dict[str, ModelSpec] = {m.name: m for m in (BASE, SO400M)}
DEFAULT = BASE.name   # for a settings file without [model] name; settings.toml sets So400m
CUT_MODEL = BASE   # frame vectors for cutting (recut, recheck, repair)


INSTALL = "uv run python -m tools.models"   # command that installs the weights and ONNX (tools/models.py)


def install_command(spec: ModelSpec | None = None) -> str:
    """Command that installs the files of model spec. Base is always installed. The plain command also installs
    So400m when the settings choose it for search, so --so400m is added only when they choose Base."""
    if spec is None or spec.name != SO400M.name:
        return INSTALL
    try:
        from .config import model_spec

        chosen = model_spec().name
    except Exception:   # settings that can't be read: the flag installs So400m either way
        chosen = BASE.name
    return INSTALL if chosen == SO400M.name else INSTALL + " --so400m"


def get(name: str | None) -> ModelSpec:
    """Model by name from [model] name; None or empty gives the default model."""
    if not name:
        return MODELS[DEFAULT]
    if not isinstance(name, str) or name not in MODELS:
        raise ValueError(f"[model] name = {name!r}: unknown model. Use one of: {', '.join(MODELS)}")
    return MODELS[name]
