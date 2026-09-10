import math
from pathlib import Path

import numpy as np
import pytest

from knee_mri import geometry
from knee_mri.geometry import (
    central_band_indices,
    order_agreement,
    slice_normal,
    slice_position,
)

# -- slice_normal / slice_position --


def test_slice_normal_is_unit_cross_product_for_axial_orientation():
    normal = slice_normal([1, 0, 0, 0, 1, 0])
    assert normal == pytest.approx([0, 0, 1])


def test_slice_normal_raises_on_degenerate_orientation():
    with pytest.raises(ValueError, match="degenerate"):
        slice_normal([1, 0, 0, 1, 0, 0])


def test_slice_position_is_dot_product_with_normal():
    normal = np.array([0.0, 0.0, 1.0])
    assert slice_position([1, 2, 5], normal) == pytest.approx(5.0)


@pytest.mark.parametrize(
    ("orientation", "expected_axis", "expected_signed_x"),
    [
        ((-1, 0, 0, 0, 1, 0), "columns", -1.0),
        ((0, 1, 0, 1, 0, 0), "rows", 1.0),
        ((0, 1, 0, 0, 0, 1), "slices", 1.0),
    ],
)
def test_patient_lr_axis_metrics_maps_signed_x_to_array_axis(
    orientation: tuple[float, ...], expected_axis: str, expected_signed_x: float
):
    result = geometry.patient_lr_axis_metrics(orientation)

    assert result.array_axis == expected_axis
    assert result.signed_x == pytest.approx(expected_signed_x)
    assert result.dominant_abs_x == pytest.approx(1.0)
    assert result.runner_up_abs_x == pytest.approx(0.0)
    assert result.dominance_gap == pytest.approx(1.0)


def test_patient_lr_axis_metrics_leaves_tied_axis_unresolved():
    root_half = math.sqrt(0.5)
    result = geometry.patient_lr_axis_metrics(
        (root_half, root_half, 0, root_half, -root_half, 0)
    )

    assert result.array_axis is None
    assert result.signed_x is None
    assert result.dominant_abs_x == pytest.approx(root_half)
    assert result.runner_up_abs_x == pytest.approx(root_half)
    assert result.dominance_gap == pytest.approx(0.0)


# -- order_agreement --


def test_order_agreement_perfect_when_instance_number_tracks_geometry():
    assert order_agreement([1, 2, 3], [0, 5, 10]) == pytest.approx(1.0)


def test_order_agreement_negative_one_on_consistent_reversal():
    assert order_agreement([1, 2, 3], [10, 5, 0]) == pytest.approx(-1.0)


def test_order_agreement_none_below_two_slices():
    assert order_agreement([1], [0]) is None
    assert order_agreement([], []) is None


def test_order_agreement_raises_on_length_mismatch():
    with pytest.raises(ValueError, match="same length"):
        order_agreement([1, 2], [0])


def test_order_agreement_midranks_ties_rather_than_ordinal_ranks():
    # True Spearman depends only on the values, never on the order tied
    # entries happen to arrive in. Ordinal (double-argsort) ranks broke that:
    # these two inputs differ only in which tied slice comes first on disk.
    assert order_agreement([1, 1, 2], [0.0, 1.0, 2.0]) == pytest.approx(
        order_agreement([1, 1, 2], [1.0, 0.0, 2.0])
    )
    assert order_agreement([1, 1, 2], [0.0, 1.0, 2.0]) == pytest.approx(0.8660254037844387)


@pytest.mark.parametrize(
    ("instance_numbers", "positions"),
    [
        ([7, 7, 7, 7], [0.0, 1.0, 2.0, 3.0]),
        ([7, 7, 7, 7], [3.0, 2.0, 1.0, 0.0]),
        ([1, 2, 3, 4], [5.0, 5.0, 5.0, 5.0]),
    ],
)
def test_order_agreement_none_when_either_input_is_constant(instance_numbers, positions):
    # A constant input carries no ordering information, so the correlation is
    # undefined. Ordinal ranks reported a perfect +/-1.0 here, which would let
    # a series with no usable InstanceNumber inflate a "fraction monotonic"
    # statistic cited as evidence that every series is internally ordered.
    assert order_agreement(instance_numbers, positions) is None


# -- central_band_indices --


def test_central_band_indices_full_band_covers_whole_stack():
    assert central_band_indices(5, 5, band=(0.0, 1.0)) == [0, 1, 2, 3, 4]


def test_central_band_indices_caps_at_slice_count():
    indices = central_band_indices(3, 10)
    assert len(indices) <= 3
    assert all(0 <= i < 3 for i in indices)


def test_central_band_indices_yields_the_full_sample_for_every_observed_stack_depth():
    """Rounding collapses duplicate positions, so a small stack can yield
    fewer indices than requested. Section 4 of the Phase 3B spec samples five
    and requires at least three decodes, which silently assumes five are
    actually attempted. Pin where that assumption holds: the shortest series
    observed in the corpus has 11 slices, and every depth from 7 up returns
    the full five.
    """
    for slice_count in range(7, 330):
        assert len(central_band_indices(slice_count, 5)) == 5


def test_central_band_indices_collapses_only_on_very_short_stacks():
    """The converse, pinned so the boundary cannot drift unnoticed.

    Section 4 needs at least three decoded slices, so the depths that can
    never satisfy it are exactly those yielding fewer than three indices:
    **{1, 2, 4}**. The set is NOT monotonic -- three slices yield [0, 1, 2]
    and can meet the minimum, while four yield only [1, 2] and cannot.
    Round 83 recorded this as "four or fewer", which is wrong; corrected in
    round 87. Unreachable on observed data (minimum observed depth is 11).
    """
    lengths = [len(central_band_indices(n, 5)) for n in range(1, 7)]

    assert lengths == [1, 2, 3, 2, 3, 4]
    assert [n for n in range(1, 7) if lengths[n - 1] < 3] == [1, 2, 4]


def test_central_band_indices_rejects_non_positive_inputs():
    with pytest.raises(ValueError, match="slice_count"):
        central_band_indices(0, 5)
    with pytest.raises(ValueError, match="sample_size"):
        central_band_indices(5, 0)


def test_slice_normal_returns_a_unit_vector_for_non_unit_inputs(tmp_path: Path):
    """The docstring promises a unit-length normal. For the already-normalized
    inputs the geometry route feeds it the normalization is near-redundant, so
    dropping it left the suite green; pin the documented contract directly.
    """
    normal = slice_normal([3.0, 0.0, 0.0, 0.0, 4.0, 0.0])

    assert np.linalg.norm(normal) == pytest.approx(1.0)
    assert normal == pytest.approx([0.0, 0.0, 1.0])
