"""Coordinate geometry for DICOM slice stacks.

Pure functions over `ImagePositionPatient`/`ImageOrientationPatient` and
slice indices: the slice-plane normal, the projected slice position that
recovers physical order, how well `InstanceNumber` agrees with that order,
which array axis follows the patient left-right axis, and which indices sit
in a stack's central band. Nothing here reads a file or imports from
`knee_mri` -- it is the bottom of the dependency order for every module
that reasons about slice geometry.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import pandas as pd

__all__ = [
    "PatientLRAxisMetrics",
    "central_band_indices",
    "order_agreement",
    "patient_lr_axis_metrics",
    "slice_normal",
    "slice_position",
]


@dataclass(frozen=True)
class PatientLRAxisMetrics:
    """Aggregate geometry metrics for the patient left-right image axis."""

    array_axis: str | None
    signed_x: float | None
    dominant_abs_x: float
    runner_up_abs_x: float
    dominance_gap: float


def slice_normal(image_orientation_patient: Sequence[float]) -> np.ndarray:
    """Unit vector normal to a DICOM slice plane.

    Args:
        image_orientation_patient: The six `ImageOrientationPatient` direction
            cosines -- the first three for the row direction (increasing
            column index), the last three for the column direction
            (increasing row index).

    Returns:
        The unit-length cross product of the two direction vectors.

    Raises:
        ValueError: If the two direction vectors are degenerate (cross
            product is zero).
    """
    iop = np.asarray(image_orientation_patient, dtype=float)
    row_direction, column_direction = iop[:3], iop[3:]
    normal = np.cross(row_direction, column_direction)
    norm = np.linalg.norm(normal)
    if norm == 0:
        raise ValueError("image_orientation_patient direction vectors are degenerate")
    return normal / norm


def patient_lr_axis_metrics(
    image_orientation_patient: Sequence[float],
) -> PatientLRAxisMetrics:
    """Measure which array axis most closely follows signed patient X.

    The DICOM row direction controls increasing array-column index, the
    column direction controls increasing array-row index, and their cross
    product controls increasing geometry-ordered slice index. The caller is
    responsible for supplying a series-validated orientation.
    """
    iop = np.asarray(image_orientation_patient, dtype=float)
    if iop.shape != (6,) or not np.isfinite(iop).all():
        raise ValueError("image_orientation_patient must contain six finite values")

    row_direction, column_direction = iop[:3], iop[3:]
    row_norm = float(np.linalg.norm(row_direction))
    column_norm = float(np.linalg.norm(column_direction))
    if row_norm == 0 or column_norm == 0:
        raise ValueError("image_orientation_patient direction vectors are degenerate")
    unit_row = row_direction / row_norm
    unit_column = column_direction / column_norm
    normal = slice_normal(np.concatenate([unit_row, unit_column]))

    axis_names = ("columns", "rows", "slices")
    signed_components = np.asarray([unit_row[0], unit_column[0], normal[0]])
    ranked = np.argsort(-np.abs(signed_components), kind="stable")
    dominant_index, runner_up_index = int(ranked[0]), int(ranked[1])
    dominant_abs_x = float(abs(signed_components[dominant_index]))
    runner_up_abs_x = float(abs(signed_components[runner_up_index]))
    tied = math.isclose(dominant_abs_x, runner_up_abs_x, rel_tol=0.0, abs_tol=1e-12)

    return PatientLRAxisMetrics(
        array_axis=None if tied else axis_names[dominant_index],
        signed_x=None if tied else float(signed_components[dominant_index]),
        dominant_abs_x=dominant_abs_x,
        runner_up_abs_x=runner_up_abs_x,
        dominance_gap=dominant_abs_x - runner_up_abs_x,
    )


def slice_position(image_position_patient: Sequence[float], normal: np.ndarray) -> float:
    """Signed distance of a slice's origin along its plane normal.

    Args:
        image_position_patient: `ImagePositionPatient`, the (x, y, z) of the
            first pixel's center, in mm.
        normal: A slice-plane normal from `slice_normal`.

    Returns:
        The projection of `image_position_patient` onto `normal`; slices
        from the same series can be ranked by this value to recover true
        physical order.
    """
    return float(np.dot(np.asarray(image_position_patient, dtype=float), normal))


def order_agreement(
    instance_numbers: Sequence[int], geometry_positions: Sequence[float]
) -> float | None:
    """Spearman rank correlation between `InstanceNumber` and geometry order.

    A consistent reversal (correlation near -1) is still a usable order --
    only correlations near 0 indicate the two orderings actually disagree.

    Ties are ranked by midrank, so a tied `InstanceNumber` sequence cannot
    masquerade as a perfectly ordered one: a series whose `InstanceNumber`
    is constant carries no ordering information and is reported unresolved,
    not as perfect agreement.

    Args:
        instance_numbers: Each slice's `InstanceNumber`.
        geometry_positions: Each slice's `slice_position`, same order.

    Returns:
        The rank correlation in [-1, 1], or `None` if fewer than two slices
        are given, or if either input is constant (correlation undefined --
        e.g. every slice sharing one `InstanceNumber`).

    Raises:
        ValueError: If the two sequences have different lengths.
    """
    if len(instance_numbers) != len(geometry_positions):
        raise ValueError("instance_numbers and geometry_positions must be the same length")
    if len(instance_numbers) < 2:
        return None
    # Midranks (`rank()` averages ties), not the ordinal ranks a double
    # `argsort` produces. Spearman is defined on midranks; with ordinal ranks
    # every input of length n maps onto a permutation of 0..n-1, so a series
    # whose `InstanceNumber` is entirely constant -- carrying no ordering
    # information at all -- scored a perfect +/-1.0, and a partially-tied
    # series scored differently depending only on the arbitrary filename
    # order of its tied slices.
    instance_ranks = pd.Series(instance_numbers, dtype=float).rank()
    geometry_ranks = pd.Series(geometry_positions, dtype=float).rank()
    # Correlation is undefined against a constant input; report it as
    # unresolved rather than as perfect agreement.
    if instance_ranks.nunique() < 2 or geometry_ranks.nunique() < 2:
        return None
    return float(np.corrcoef(instance_ranks, geometry_ranks)[0, 1])


def central_band_indices(
    slice_count: int, sample_size: int, band: tuple[float, float] = (0.2, 0.8)
) -> list[int]:
    """Evenly-spaced slice indices within a stack's central fraction.

    Args:
        slice_count: Total number of slices in the (anatomically-ordered)
            stack.
        sample_size: How many indices to return.
        band: The (low, high) fraction of the stack to sample within.

    Returns:
        Sorted, de-duplicated 0-based indices; length is at most
        `min(sample_size, slice_count)`.

    Raises:
        ValueError: If `slice_count` or `sample_size` is not positive.
    """
    if slice_count <= 0:
        raise ValueError("slice_count must be positive")
    if sample_size <= 0:
        raise ValueError("sample_size must be positive")
    low, high = band
    low_index = low * (slice_count - 1)
    high_index = high * (slice_count - 1)
    positions = np.linspace(low_index, high_index, num=min(sample_size, slice_count))
    return sorted({round(position) for position in positions})
