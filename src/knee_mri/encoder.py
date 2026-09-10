"""Loading the frozen DINOv2 encoder and turning it into a batch callable.

`transformers` is imported inside `load_frozen_dinov2` rather than at module
scope: it is a test-time dependency here and a Kaggle-runtime one, and this
module's other functions are useful -- and tested -- without it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import torch

from knee_mri.study_features import EMBEDDING_DIM, WIDE_EMBEDDING_DIM

__all__ = [
    "EMBEDDING_DIM",
    "WIDE_EMBEDDING_DIM",
    "find_dinov2_directory",
    "load_frozen_dinov2",
    "make_encode_batch",
    "require_supported_gpu",
]


def find_dinov2_directory(root: Path) -> Path:
    """Locate an attached DINOv2 model by its config, not by its path.

    Args:
        root: Directory to search recursively.

    Returns:
        The directory holding a `config.json` with `model_type == "dinov2"`.

    Raises:
        RuntimeError: If no such directory exists under `root`.
    """
    for config_path in sorted(Path(root).rglob("config.json")):
        try:
            config = json.loads(config_path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if config.get("model_type") == "dinov2":
            return config_path.parent
    raise RuntimeError("Could not find an attached DINOv2 model source.")


def require_supported_gpu() -> tuple[int, int]:
    """Fail fast when the allocated GPU is unusable by the installed PyTorch.

    Returns:
        The allocated device's `(major, minor)` compute capability.

    Raises:
        RuntimeError: If that capability is absent from PyTorch's arch list.
            Kaggle allocates the accelerator, and a run that proceeds here
            fails much later, after the dataset mount and part-way through
            extraction.
    """
    major, minor = torch.cuda.get_device_capability(0)
    if f"sm_{major}{minor}" not in torch.cuda.get_arch_list():
        raise RuntimeError(
            f"Allocated GPU compute capability sm_{major}{minor} is "
            "unsupported by the installed PyTorch."
        )
    return major, minor


def load_frozen_dinov2(directory: Path, device: torch.device) -> torch.nn.Module:
    """Load DINOv2 from a local directory with every parameter frozen.

    Args:
        directory: A local model directory, from `find_dinov2_directory`.
        device: Device to place the model on.

    Returns:
        The model in eval mode with `requires_grad_(False)` everywhere.
    """
    from transformers import AutoModel

    model = AutoModel.from_pretrained(str(directory), local_files_only=True)
    model = model.to(device).eval()
    for parameter in model.parameters():
        parameter.requires_grad_(False)
    return model


def make_encode_batch(
    model: object, device: torch.device
) -> Callable[[torch.Tensor], torch.Tensor]:
    """Build the batch encoder used by feature extraction.

    The returned callable emits the CLS token and the mean of the patch
    tokens concatenated, from a **single** forward pass. Computing both
    together is what guarantees a variant using one half differs from the
    baseline only in the representation and in nothing upstream of it.

    Args:
        model: A loaded DINOv2 model, or any callable with its output shape.
        device: Device the batch is moved to before the forward pass.

    Returns:
        A callable mapping `(N, 3, 336, 336)` to `(N, WIDE_EMBEDDING_DIM)`
        on the CPU, detached.
    """

    def encode_batch(batch: torch.Tensor) -> torch.Tensor:
        with torch.no_grad():
            outputs = model(
                pixel_values=batch.to(device), interpolate_pos_encoding=True
            )
        hidden = outputs.last_hidden_state
        cls_token = hidden[:, 0, :]
        patch_mean = hidden[:, 1:, :].mean(dim=1)
        return torch.cat([cls_token, patch_mean], dim=1).detach().cpu()

    return encode_batch
