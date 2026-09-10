from __future__ import annotations

import json
from pathlib import Path

import pytest
import torch

from knee_mri.encoder import (
    find_dinov2_directory,
    load_frozen_dinov2,
    make_encode_batch,
    require_supported_gpu,
)
from knee_mri.study_features import EMBEDDING_DIM, WIDE_EMBEDDING_DIM


def _model_dir(root: Path, name: str, model_type: str) -> Path:
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "config.json").write_text(json.dumps({"model_type": model_type}))
    return directory


def test_the_dinov2_directory_is_found_by_model_type_not_by_name(tmp_path: Path):
    _model_dir(tmp_path, "some-other-model", "resnet")
    expected = _model_dir(tmp_path, "unrelated-name", "dinov2")

    assert find_dinov2_directory(tmp_path) == expected


def test_a_missing_dinov2_directory_raises_rather_than_returning_none(tmp_path: Path):
    _model_dir(tmp_path, "only-model", "resnet")

    with pytest.raises(RuntimeError, match="DINOv2"):
        find_dinov2_directory(tmp_path)


def test_an_unreadable_config_does_not_abort_the_search(tmp_path: Path):
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "config.json").write_text("{not json")
    expected = _model_dir(tmp_path, "good", "dinov2")

    assert find_dinov2_directory(tmp_path) == expected


def test_an_unsupported_gpu_is_rejected(monkeypatch):
    """The guard exists because Kaggle allocated a P100 (sm_60) against a
    PyTorch built for sm_70 and above, and the run died after the mount.
    """
    monkeypatch.setattr(torch.cuda, "get_device_capability", lambda index=0: (6, 0))
    monkeypatch.setattr(torch.cuda, "get_arch_list", lambda: ["sm_70", "sm_75"])

    with pytest.raises(RuntimeError, match="compute capability"):
        require_supported_gpu()


def test_a_supported_gpu_returns_its_capability(monkeypatch):
    monkeypatch.setattr(torch.cuda, "get_device_capability", lambda index=0: (7, 5))
    monkeypatch.setattr(torch.cuda, "get_arch_list", lambda: ["sm_70", "sm_75"])

    assert require_supported_gpu() == (7, 5)


class _TrainableStub(torch.nn.Module):
    """A minimal module standing in for `AutoModel.from_pretrained`'s return.

    Carries a parameter with `requires_grad=True`, matching how a freshly
    constructed HuggingFace model actually arrives (trainable by default).
    """

    def __init__(self) -> None:
        super().__init__()
        self.weight = torch.nn.Parameter(torch.zeros(2, 2), requires_grad=True)


def test_load_frozen_dinov2_freezes_every_parameter_and_sets_eval_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Guards the one property `load_frozen_dinov2` exists to provide.

    Freezing moved here during a refactor that pulled it out of the
    notebooks and into `src/`, but no test followed it: the old notebook
    test grepped for the literal `"requires_grad_(False)"` string, which no
    longer appears in notebook source now that it lives in this function,
    and `study_features._require_frozen` only inspects objects with a
    `.parameters` attribute -- not the plain `encode_batch` closure that
    actually flows downstream. Without this test, a trainable encoder
    (e.g. a HuggingFace upgrade that changes a default, or a slip in this
    function) would pass every other test while silently changing every
    downstream result, since the project's design assumes a frozen encoder.
    """
    stub = _TrainableStub()
    assert any(parameter.requires_grad for parameter in stub.parameters())
    monkeypatch.setattr(
        "transformers.AutoModel.from_pretrained", lambda *args, **kwargs: stub
    )

    model = load_frozen_dinov2(tmp_path, torch.device("cpu"))

    assert all(not parameter.requires_grad for parameter in model.parameters())
    assert model.training is False


class _StubModel:
    """Returns a last_hidden_state with a known CLS row and known patches."""

    def __call__(self, pixel_values, interpolate_pos_encoding=False):
        batch = pixel_values.shape[0]
        cls = torch.full((batch, 1, EMBEDDING_DIM), 3.0)
        patches = torch.full((batch, 4, EMBEDDING_DIM), 5.0)

        class Output:
            last_hidden_state = torch.cat([cls, patches], dim=1)

        return Output()


def test_encode_batch_returns_the_cls_token_and_the_patch_mean_side_by_side():
    """Both representations from ONE forward pass, so a variant using the
    patch half differs from the baseline only in the representation.
    """
    encode = make_encode_batch(_StubModel(), torch.device("cpu"))

    encoded = encode(torch.zeros(2, 3, 336, 336))

    assert encoded.shape == (2, WIDE_EMBEDDING_DIM)
    assert torch.allclose(encoded[:, :EMBEDDING_DIM], torch.full((2, EMBEDDING_DIM), 3.0))
    assert torch.allclose(encoded[:, EMBEDDING_DIM:], torch.full((2, EMBEDDING_DIM), 5.0))


def test_encode_batch_detaches_and_returns_cpu_tensors():
    encode = make_encode_batch(_StubModel(), torch.device("cpu"))

    encoded = encode(torch.zeros(1, 3, 336, 336))

    assert encoded.requires_grad is False
    assert encoded.device.type == "cpu"
