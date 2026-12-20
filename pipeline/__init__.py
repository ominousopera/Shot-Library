"""Film processing pipeline.

onnxruntime sends telemetry to Microsoft by default; only the ORT_DISABLE_TELEMETRY=1 variable turns it off.
Nothing about the user's films may leave the machine, so the variable is set here: this file runs before
any pipeline module, and onnxruntime is imported only inside them (transnet_onnx, siglip, server.encoders).
The value is overwritten even if the environment sets ORT_DISABLE_TELEMETRY=0. server/encoders.py does
the same.
"""

import os

os.environ["ORT_DISABLE_TELEMETRY"] = "1"

# transformers and huggingface_hub (pulled in by the PyTorch part of the pipeline) can reach huggingface.co on
# their own: for model files, for version checks, with a token saved in the home folder. The pipeline reads
# weights only from disk (pipeline/siglip.py, local_files_only=True), and only tools.models downloads them, with
# its own urllib code. So offline mode is set here, before the first import of these libraries, and does not
# depend on the environment: the value is overwritten even if someone set HF_HUB_OFFLINE=0.
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TRANSFORMERS_OFFLINE"] = "1"
os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
