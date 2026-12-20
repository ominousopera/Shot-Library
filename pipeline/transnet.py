"""TransNetV2: a neural network detector of cuts and gradual transitions.

Our own implementation of the architecture from the paper (Souček, Lokoč, "TransNet V2: An effective
deep network architecture for fast shot transition detection", 2020) and from the
authors' open code (github.com/soCzech/TransNetV2, MIT), so that the authors' official
weights can be loaded and the network exported to ONNX. The authors' code was not copied.

The network looks at a window of 100 frames of 48×27 RGB and for each frame gives two
probabilities: that a transition is on this frame (single) and that the frame is inside a transition
(many). Layer names match the names of the authors' weights after renaming
(see tf_name_to_torch).

Differences from the authors' code, needed for the ONNX export and not changing the result:
the colour histogram is computed by dividing by 32 instead of bit shifts, and the frame
similarity window is taken with gather instead of advanced indexing.

Kept as the record of how pipeline/weights/transnetv2.onnx was made: cut runs that file and doesn't import
this one.
"""

from __future__ import annotations

import torch
import torch.nn as nn
import torch.nn.functional as F

LOOKUP = 101  # frame similarity window
BN_EPS = 1e-3  # as in TensorFlow BatchNormalization


class SeparableConv3d(nn.Module):
    """(2+1)D convolution: 3×3 over the frame, then 3 over time with dilation."""

    def __init__(self, cin: int, cout: int, dilation: int, bias: bool):
        super().__init__()
        self.layers = nn.ModuleList([
            nn.Conv3d(cin, 2 * cout, (1, 3, 3), padding=(0, 1, 1), bias=False),
            nn.Conv3d(2 * cout, cout, (3, 1, 1), dilation=(dilation, 1, 1),
                      padding=(dilation, 0, 0), bias=bias),
        ])

    def forward(self, x):
        return self.layers[1](self.layers[0](x))


class DilatedBlock(nn.Module):
    """Four convolutions with time dilation 1, 2, 4, 8, concatenated along the channels."""

    def __init__(self, cin: int, filters: int, relu: bool):
        super().__init__()
        # Names Conv3D_1..8 as in the authors' weights.
        self.Conv3D_1 = SeparableConv3d(cin, filters, 1, bias=False)
        self.Conv3D_2 = SeparableConv3d(cin, filters, 2, bias=False)
        self.Conv3D_4 = SeparableConv3d(cin, filters, 4, bias=False)
        self.Conv3D_8 = SeparableConv3d(cin, filters, 8, bias=False)
        self.bn = nn.BatchNorm3d(4 * filters, eps=BN_EPS)
        self.relu = relu

    def forward(self, x):
        x = torch.cat([self.Conv3D_1(x), self.Conv3D_2(x), self.Conv3D_4(x), self.Conv3D_8(x)], 1)
        x = self.bn(x)
        return F.relu(x) if self.relu else x


class StackedBlock(nn.Module):
    """Two blocks, a residual connection from the first one's output, ReLU and halving the frame."""

    def __init__(self, cin: int, filters: int, n: int = 2):
        super().__init__()
        self.DDCNN = nn.ModuleList([
            DilatedBlock(cin if i == 0 else 4 * filters, filters, relu=i != n - 1) for i in range(n)])

    def forward(self, x):
        first = None
        for block in self.DDCNN:
            x = block(x)
            if first is None:
                first = x
        x = F.relu(x) + first
        return F.avg_pool3d(x, (1, 2, 2))


def _band(sim: torch.Tensor, lookup: int) -> torch.Tensor:
    """From the similarity matrix [B, T, T] takes, for each frame, its similarity to the neighbours
    in the lookup window: [B, T, lookup], zeros beyond the edges."""
    b, t, _ = sim.shape
    half = (lookup - 1) // 2
    padded = F.pad(sim, (half, half))  # [B, T, T + lookup - 1]
    idx = torch.arange(t, device=sim.device).view(t, 1) + torch.arange(lookup, device=sim.device).view(1, lookup)
    return torch.gather(padded, 2, idx.unsqueeze(0).expand(b, t, lookup))


class FrameSimilarity(nn.Module):
    def __init__(self, cin: int, dim: int = 128, lookup: int = LOOKUP, out: int = 128):
        super().__init__()
        self.projection = nn.Linear(cin, dim, bias=True)
        self.fc = nn.Linear(lookup, out)
        self.lookup = lookup

    def forward(self, features: list[torch.Tensor]):
        x = torch.cat([f.mean(dim=(3, 4)) for f in features], 1).transpose(1, 2)  # [B, T, C]
        x = F.normalize(self.projection(x), p=2, dim=2)
        sim = torch.bmm(x, x.transpose(1, 2))
        return F.relu(self.fc(_band(sim, self.lookup)))


class ColorHistograms(nn.Module):
    def __init__(self, lookup: int = LOOKUP, out: int = 128):
        super().__init__()
        self.fc = nn.Linear(lookup, out)
        self.lookup = lookup

    @staticmethod
    def histograms(frames: torch.Tensor) -> torch.Tensor:
        """frames [B, T, H, W, 3] with values 0..255 -> normalized histograms
        [B, T, 512]: the 3 high bits per channel, bin = R·64 + G·8 + B."""
        b, t = frames.shape[0], frames.shape[1]
        q = torch.div(frames.float(), 32.0, rounding_mode="floor")
        bins = (q[..., 0] * 64 + q[..., 1] * 8 + q[..., 2]).reshape(b * t, -1).long()
        hist = torch.zeros(b * t, 512, dtype=torch.float32, device=frames.device)
        hist = hist.scatter_add(1, bins, torch.ones_like(bins, dtype=torch.float32))
        return F.normalize(hist.view(b, t, 512), p=2, dim=2)

    def forward(self, frames):
        x = self.histograms(frames)
        sim = torch.bmm(x, x.transpose(1, 2))
        return F.relu(self.fc(_band(sim, self.lookup)))


class TransNetV2(nn.Module):
    """Input: frames [B, 100, 27, 48, 3] RGB 0..255 (float or uint8).
    Output: single and many probabilities [B, 100]."""

    def __init__(self, filters: int = 16, levels: int = 3, dense: int = 1024):
        super().__init__()
        widths = [filters * 2 ** i for i in range(levels)]
        self.SDDCNN = nn.ModuleList([
            StackedBlock(3 if i == 0 else 4 * widths[i - 1], widths[i]) for i in range(levels)])
        self.frame_sim_layer = FrameSimilarity(sum(4 * w for w in widths))
        self.color_hist_layer = ColorHistograms()
        flat = 4 * widths[-1] * 3 * 6  # a 27×48 frame after three halvings: 3×6
        self.fc1 = nn.Linear(flat + 128 + 128, dense)
        self.cls_layer1 = nn.Linear(dense, 1)
        self.cls_layer2 = nn.Linear(dense, 1)
        self.eval()

    def forward(self, frames: torch.Tensor):
        frames = frames.float()
        x = frames.permute(0, 4, 1, 2, 3) / 255.0  # [B, 3, T, H, W]
        features = []
        for block in self.SDDCNN:
            x = block(x)
            features.append(x)
        x = x.permute(0, 2, 3, 4, 1).flatten(2)  # [B, T, H·W·C], same order as in TF
        x = torch.cat([self.color_hist_layer(frames), self.frame_sim_layer(features), x], 2)
        x = F.relu(self.fc1(x))
        single = torch.sigmoid(self.cls_layer1(x)).squeeze(-1)
        many = torch.sigmoid(self.cls_layer2(x)).squeeze(-1)
        return single, many


# --- The authors' weights ------------------------------------------------------

def tf_name_to_torch(name: str) -> str:
    """Variable name in the authors' SavedModel -> parameter name in this implementation.
    Example: TransNet/SDDCNN_1/DDCNN_2/Conv3D_4/conv_spatial/kernel:0
    -> SDDCNN.0.DDCNN.1.Conv3D_4.layers.0.weight."""
    simple = {
        "conv_spatial": "layers.0", "conv_temporal": "layers.1",
        "kernel:0": "weight", "gamma:0": "weight", "bias:0": "bias", "beta:0": "bias",
        "moving_mean:0": "running_mean", "moving_variance:0": "running_var",
        "dense": "fc1", "dense_1": "cls_layer1", "dense_2": "cls_layer2",
        "dense_3": "frame_sim_layer.projection", "dense_4": "frame_sim_layer.fc",
        "dense_5": "color_hist_layer.fc",
    }
    out = []
    for part in name.removeprefix("TransNet/").split("/"):
        if part.startswith(("SDDCNN_", "DDCNN_")):
            head, num = part.rsplit("_", 1)
            out.append(f"{head}.{int(num) - 1}")
        elif part in ("FrameSimilarity", "ColorHistograms"):
            continue
        else:
            out.append(simple.get(part, part))
    return ".".join(out)


def tf_tensor_to_torch(value):
    """TF convolution kernel [t, h, w, in, out] -> torch [out, in, t, h, w];
    TF dense layer matrix [in, out] -> torch [out, in]."""
    import numpy as np
    if value.ndim == 5:
        return np.ascontiguousarray(value.transpose(4, 3, 0, 1, 2))
    if value.ndim == 2:
        return np.ascontiguousarray(value.T)
    return value


def load_tf_weights(model: TransNetV2, weights: dict) -> None:
    """weights is {TF variable name: numpy}. Every name and shape must match."""
    state = model.state_dict()
    converted = {tf_name_to_torch(k): tf_tensor_to_torch(v) for k, v in weights.items()}
    missing = [k for k in state if k not in converted and not k.endswith("num_batches_tracked")]
    extra = [k for k in converted if k not in state]
    wrong = [k for k in converted if k in state and tuple(converted[k].shape) != tuple(state[k].shape)]
    if missing or extra or wrong:
        raise ValueError(f"weights don't fit: missing {missing[:5]}, extra {extra[:5]}, shape {wrong[:5]}")
    for k, v in converted.items():
        state[k] = torch.from_numpy(v).to(state[k].dtype)
    model.load_state_dict(state)
