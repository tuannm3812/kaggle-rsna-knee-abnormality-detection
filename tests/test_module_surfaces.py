from __future__ import annotations

import importlib

import pytest

EXPECTED_SURFACES = {
    "knee_mri.geometry": {
        "PatientLRAxisMetrics",
        "slice_normal",
        "patient_lr_axis_metrics",
        "slice_position",
        "order_agreement",
        "central_band_indices",
    },
    "knee_mri.ordering": {"OrderingValidation", "validate_and_order_series"},
    "knee_mri.encoder": {
        "find_dinov2_directory",
        "load_frozen_dinov2",
        "make_encode_batch",
        "require_supported_gpu",
    },
    "knee_mri.extraction": {
        "ExtractionConfig",
        "ExtractionTelemetry",
        "build_study_vectors",
    },
}


@pytest.mark.parametrize("module_name", sorted(EXPECTED_SURFACES))
def test_module_exposes_its_documented_surface(module_name: str) -> None:
    """The split dropped re-exports deliberately, so a name that failed to
    move would otherwise be discovered inside a Kaggle kernel rather than
    here.
    """
    module = importlib.import_module(module_name)

    missing = sorted(EXPECTED_SURFACES[module_name] - set(dir(module)))

    assert not missing, f"{module_name} is missing {missing}"
