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
    "knee_mri.laterality": {
        "AlreadyCanonicalizedError",
        "AxisDecision",
        "CanonicalStudy",
        "CanonicalVolume",
        "DOMINANCE_GATE",
        "GroupLateralityAgreement",
        "SeriesLateralityEvidence",
        "StudyLaterality",
        "aggregate_group_laterality",
        "canonicalization_axis",
        "canonicalize_study",
        "canonicalize_volume",
        "laterality_from_geometry",
        "study_laterality",
    },
    "knee_mri.dataset": {
        "ModelingInputs",
        "PlaneSelection",
        "fluid_fat_suppression_agreement",
        "plane_series_counts",
        "prepare_modeling_inputs",
        "rank_candidate_series",
        "select_primary_series",
        "select_validated_series",
        "series_for_study",
        "split_labeled_studies",
        "validated_plane_candidates",
    },
    "knee_mri.series_audit": {"SeriesAudit", "audit_series", "series_transfer_syntax"},
}

# Names in EXPECTED_SURFACES that the `__module__`-based ownership check
# below cannot evaluate, together with why. A function, class, or dataclass
# always carries a `__module__` naming where it was *defined*, so re-exports
# of those are caught. A plain immutable constant does not: `DOMINANCE_GATE`
# is a bare `float`, and `(0.90).__module__` doesn't exist at all -- there is
# no attribute to compare, on a re-export or not. Excluded here deliberately,
# narrowly, and with the reason on record, rather than loosening the check
# for every other (checkable) name.
OWNERSHIP_CHECK_EXEMPT = {
    "knee_mri.laterality": {"DOMINANCE_GATE"},
}


@pytest.mark.parametrize("module_name", sorted(EXPECTED_SURFACES))
def test_module_exposes_its_documented_surface(module_name: str) -> None:
    """The split dropped re-exports deliberately, so a name that failed to
    move would otherwise be discovered inside a Kaggle kernel rather than
    here.
    """
    module = importlib.import_module(module_name)
    expected = EXPECTED_SURFACES[module_name]
    exempt = OWNERSHIP_CHECK_EXEMPT.get(module_name, set())

    missing = sorted(expected - set(dir(module)))
    assert not missing, f"{module_name} is missing {missing}"

    # `dir()` alone cannot distinguish "defined here" from "imported here",
    # so it would happily accept a re-exported name -- exactly what this
    # refactor deliberately left out. Require that each (checkable) name's
    # owning module match, so a re-export regressing back in still fails.
    not_owned = sorted(
        name
        for name in expected - exempt
        if getattr(getattr(module, name), "__module__", None) != module_name
    )
    assert not not_owned, (
        f"{module_name} exposes {not_owned} via dir() but does not define "
        "them -- looks like a re-export, not an owned definition"
    )
