# transnetv2.onnx

This network finds cuts and transitions when films are split into shots.

- Model: TransNetV2 by Tomáš Souček and Jakub Lokoč, "TransNet V2: An effective deep network architecture for fast shot transition detection", 2020.
- Authors' repository: https://github.com/soCzech/TransNetV2
- How this file was made: the authors' TensorFlow weights (`inference/transnetv2-weights/`, commit `85cef72af9a916bdfd7cc94a670c9cdfbf12d1ed`) were loaded into our PyTorch implementation of the network (`pipeline/transnet.py`) and exported to ONNX; the outputs match the authors' model.
- SHA-256: `78b4252cec6baafad1e11a712188fd8e55cec22bb2b66c61deb777ee0fec744c`, 30,524,429 bytes. The pipeline checks it before every use (`MODEL_SHA256` in `pipeline/transnet_onnx.py`).

The weights are under the MIT License, Copyright (c) 2020 Tomáš Souček. Its full text is next to them, in `LICENSE.txt`, as the authors' repository gives it.
