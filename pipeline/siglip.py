"""SigLIP 2 in the pipeline: Google's weights, PyTorch for frames, and export of the text part to ONNX for the server.

The source files are in data/<model's source_dir> (Base: data/models/siglip2-base-patch16-256/,
So400m: data/models/siglip2-so400m-patch16-256/) and are checked by SHA-256 before loading
(server/models.py). The export (export_text, called by tools.models) puts everything the server
needs without PyTorch into the model's ONNX folder:
  tokenizer.npz            tokenizer tables (server/tokenizer.py)
  token_embedding.f16.npy  word table, float16, read with memory-map
  text.int8mlp.onnx        text network without the word table: inputs_embeds [B, 64, dim] -> [B, dim];
                           only the MLP layers are in one byte, attention stays fp32
"""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np

from server import models
from server.encoders import sha256
from server.tokenizer import MAX_LEN, build_tables

OPSET = 18


def verify_source(src: Path, spec: models.ModelSpec = models.BASE) -> None:
    for name, expected in spec.source_files.items():
        path = src / name
        if not path.is_file():
            raise RuntimeError(f"{path} not found: {spec.name} weights are not in place. Install them with: "
                               f"{models.install_command(spec)}")
        actual = sha256(path)
        if actual != expected:
            raise RuntimeError(f"file {path} of {spec.name} doesn't match the recorded checksum ({actual[:12]}…). "
                               f"Run {models.install_command(spec)}: it downloads the file again")


def quiet_libraries() -> None:
    """Removes torch and transformers housekeeping noise from the pipeline output: torch's note about output
    redirection on macOS, transformers' warnings about bos/eos_token_id in SigLIP's config.json and the
    "Loading weights" bar. A newcomer takes them for errors. Errors (level ERROR and above)
    are printed, exceptions are not touched."""
    logging.getLogger("torch.distributed.elastic.multiprocessing.redirects").setLevel(logging.ERROR)
    from transformers.utils import logging as hf_logging

    hf_logging.set_verbosity_error()
    hf_logging.disable_progress_bar()


def load_torch(src: Path, device: str = "cpu", spec: models.ModelSpec = models.BASE):
    """The SigLIP 2 model of spec, loaded from verified local files, without network access."""
    verify_source(src, spec)
    quiet_libraries()
    from transformers import SiglipModel

    model = SiglipModel.from_pretrained(str(src), attn_implementation="eager", use_safetensors=True,
                                        local_files_only=True)
    return model.eval().to(device)


def _text_body(model):
    import torch
    from torch import nn

    class TextBody(nn.Module):
        """Text network without the word table: it takes ready token vectors as input."""

        def __init__(self, tm):
            super().__init__()
            self.pos = nn.Parameter(tm.embeddings.position_embedding.weight[:MAX_LEN].detach().clone(),
                                    requires_grad=False)
            self.encoder, self.norm, self.head = tm.encoder, tm.final_layer_norm, tm.head

        def forward(self, inputs_embeds):
            h = self.encoder(inputs_embeds=inputs_embeds + self.pos).last_hidden_state
            return self.head(self.norm(h)[:, -1, :])

    with torch.no_grad():
        return TextBody(model.text_model).eval()


def image_torch(model, px: np.ndarray, batch: int = 64) -> np.ndarray:
    import torch

    res = []
    with torch.no_grad():
        for i in range(0, len(px), batch):
            x = torch.from_numpy(np.ascontiguousarray(px[i:i + batch])).to(model.device)
            out = model.get_image_features(pixel_values=x)
            res.append(getattr(out, "pooler_output", out).float().cpu().numpy())
    return np.concatenate(res)


# Which attention path transformers uses to build the model when exporting the text part. The ONNX graph depends
# on it, and so do the checksums in server/models.py: Base is exported with eager, So400m with sdpa.
# With another path the files won't match byte for byte.
TEXT_EXPORT_ATTN = {models.BASE.name: "eager", models.SO400M.name: "sdpa"}
TEXT_FILES = (models.TOKENIZER, models.TOKEN_TABLE)   # plus text.<spec.text_variant>.onnx


def text_files(spec: models.ModelSpec) -> tuple[str, ...]:
    """ONNX files the server and the pipeline need for the model spec: tokenizer, word table, text network."""
    return (*TEXT_FILES, f"text.{spec.text_variant}.onnx")


def export_text(src: Path, out: Path, spec: models.ModelSpec) -> dict[str, str]:
    """Exports the text part of spec for the server: the tokenizer, the float16 word table and the text network
    without the table in int8mlp (only the MLP layers in one byte, attention in fp32). The fp32 reference is needed
    only during quantization and is deleted. The weights are checked against checksums before loading. Returns
    {file: SHA-256}. The bytes match the checksums in server/models.py for both models."""
    if spec.text_variant != "int8mlp":
        raise ValueError(f"{spec.name}: only the int8mlp text network can be exported")
    verify_source(src, spec)
    quiet_libraries()
    import onnx
    import torch
    from onnxruntime.quantization import QuantType, quantize_dynamic
    from transformers import SiglipModel

    model = SiglipModel.from_pretrained(str(src), attn_implementation=TEXT_EXPORT_ATTN[spec.name],
                                        use_safetensors=True, local_files_only=True).eval()
    out.mkdir(parents=True, exist_ok=True)
    build_tables(src / "tokenizer.json", out / models.TOKENIZER)
    table = model.text_model.embeddings.token_embedding.weight.detach().numpy().astype(np.float16)
    np.save(out / models.TOKEN_TABLE, table)
    text = _text_body(model)
    del model
    f32 = out / "text.fp32.onnx"
    dummy = torch.zeros(1, MAX_LEN, table.shape[1])
    del table
    import warnings

    with warnings.catch_warnings():
        # Tracing sdpa in transformers warns about a branch on input size; the input is always [B, 64, dim].
        warnings.simplefilter("ignore", torch.jit.TracerWarning)
        torch.onnx.export(text, (dummy,), str(f32), input_names=["inputs_embeds"], output_names=["embedding"],
                          dynamic_axes={"inputs_embeds": {0: "batch"}, "embedding": {0: "batch"}},
                          opset_version=OPSET, dynamo=False, external_data=False)
    del text
    attention = [n.name for n in onnx.load(str(f32)).graph.node
                 if n.op_type in ("MatMul", "Gemm") and "self_attn" in n.name]
    root = logging.getLogger()
    level = root.level
    root.setLevel(logging.ERROR)   # onnxruntime's "run pre-processing before quantization" tip is useless to the user
    try:
        quantize_dynamic(str(f32), str(out / f"text.{spec.text_variant}.onnx"), weight_type=QuantType.QInt8,
                         per_channel=True, op_types_to_quantize=["MatMul", "Gemm"], nodes_to_exclude=attention)
    finally:
        root.setLevel(level)
    f32.unlink()
    return {name: sha256(out / name) for name in text_files(spec)}
