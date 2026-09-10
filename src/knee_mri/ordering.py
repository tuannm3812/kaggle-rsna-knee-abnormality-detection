"""Validated anatomical ordering of a DICOM series' slices.

Decides whether a series directory's slices can be put into a trustworthy
anatomical order, and returns that order. True DICOM geometry is tried
first; `InstanceNumber` is the only fallback, and a series that validates
under neither is reported unusable rather than silently falling back to
filename order.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

import numpy as np
import pydicom

from knee_mri.geometry import slice_normal, slice_position

__all__ = ["OrderingValidation", "validate_and_order_series"]


# Minimum cosine similarity each slice's row/column direction cosines must
# have with the first slice's (round-50-approved full-orientation-agreement
# contract, not just derived-normal agreement -- round 52, finding 3).
# 0.999 corresponds to roughly a 2.6-degree misalignment budget: generous
# enough for real-world floating-point/rounding noise in a single coherent
# acquisition, tight enough to reject a genuinely different orientation
# (e.g. a 90-degree in-plane rotation, which agreeing derived normals alone
# would miss).
_ORIENTATION_TOLERANCE_DEFAULT = 0.999
# Minimum spacing (mm) required between any two slices' projected
# positions, so two slices at (numerically) the same physical location
# aren't treated as orderable. 0.01mm is far below this dataset's observed
# pixel spacing range (0.137-1.172mm, docs/7_image_baseline_insights.md) --
# small enough to only catch genuine duplicates/near-duplicates, not flag
# real, closely-spaced slices as a problem.
_POSITION_TOLERANCE_MM_DEFAULT = 0.01
# Maximum allowed deviation of each direction-cosine vector's norm from 1.0.
# DICOM's ImageOrientationPatient direction cosines are defined as unit
# vectors; 0.01 tolerates ordinary floating-point storage/rounding noise
# without accepting a meaningfully non-unit (and therefore untrustworthy)
# vector.
_UNIT_NORM_TOLERANCE_DEFAULT = 0.01
# Maximum allowed |dot product| between a slice's row and column direction
# cosines, which the DICOM standard defines as orthogonal (dot product 0).
# 0.01 tolerates rounding noise without accepting a meaningfully non-
# orthogonal (and therefore untrustworthy) pair.
_ORTHOGONALITY_TOLERANCE_DEFAULT = 0.01


@dataclass(frozen=True)
class OrderingValidation:
    """Whether a series' slices validate for reliable anatomical ordering.

    Attributes:
        usable: Whether either validation route succeeded.
        method: `"geometry"` or `"instance_number"` if `usable`, else
            `None`.
        ordered_paths: The validated slice order, or `None` if not usable.
    """

    usable: bool
    method: str | None
    ordered_paths: tuple[Path, ...] | None


def _finite_floats(raw: Sequence[object], expected_length: int) -> tuple[float, ...] | None:
    try:
        values = tuple(float(v) for v in raw)
    except (TypeError, ValueError):
        return None
    if len(values) != expected_length or not all(math.isfinite(v) for v in values):
        return None
    return values


def _validated_geometry_order(
    dcm_paths: Sequence[Path],
    headers: Sequence[pydicom.Dataset],
    orientation_tolerance: float,
    position_tolerance_mm: float,
    unit_norm_tolerance: float,
    orthogonality_tolerance: float,
) -> list[Path] | None:
    row_directions: list[np.ndarray] = []
    column_directions: list[np.ndarray] = []
    positions_raw: list[tuple[float, ...]] = []
    for dataset in headers:
        if "ImagePositionPatient" not in dataset or "ImageOrientationPatient" not in dataset:
            return None
        orientation = _finite_floats(dataset.ImageOrientationPatient, 6)
        position = _finite_floats(dataset.ImagePositionPatient, 3)
        if orientation is None or position is None:
            return None
        row_direction = np.asarray(orientation[:3], dtype=float)
        column_direction = np.asarray(orientation[3:], dtype=float)
        row_norm = float(np.linalg.norm(row_direction))
        column_norm = float(np.linalg.norm(column_direction))
        # The approved contract (round 50 of
        # docs/collaboration/archive/2026-08-10-phase-3-baseline-modeling.md)
        # requires every slice's full orientation to agree, not just its
        # derived normal -- comparing normals alone would accept a 90-degree
        # in-plane rotation between slices, since that preserves the normal
        # (round 52, finding 3). Also reject direction cosines that aren't
        # unit-length or mutually orthogonal, which a bare cross-product
        # degeneracy check (`slice_normal`) doesn't catch either.
        if (
            abs(row_norm - 1.0) > unit_norm_tolerance
            or abs(column_norm - 1.0) > unit_norm_tolerance
        ):
            return None
        # Normalize before any angle-based (dot-product) comparison: a raw
        # dot product is only a true cosine similarity for exactly unit
        # vectors, and this project deliberately accepts some unit-norm
        # slack above -- comparing un-normalized vectors against a cosine-
        # similarity threshold produces an asymmetric false rejection
        # entirely within that allowed slack (round 55, finding 2).
        unit_row = row_direction / row_norm
        unit_column = column_direction / column_norm
        if abs(float(np.dot(unit_row, unit_column))) > orthogonality_tolerance:
            return None
        row_directions.append(unit_row)
        column_directions.append(unit_column)
        positions_raw.append(position)

    reference_row, reference_column = row_directions[0], column_directions[0]
    for row_direction, column_direction in zip(row_directions, column_directions, strict=True):
        if (
            float(np.dot(row_direction, reference_row)) < orientation_tolerance
            or float(np.dot(column_direction, reference_column)) < orientation_tolerance
        ):
            return None

    try:
        reference_normal = slice_normal(np.concatenate([reference_row, reference_column]))
    except ValueError:
        return None

    positions = [slice_position(position, reference_normal) for position in positions_raw]
    sorted_positions = sorted(positions)
    if any(
        (later - earlier) < position_tolerance_mm for earlier, later in pairwise(sorted_positions)
    ):
        return None

    rank = np.argsort(positions)
    return [dcm_paths[i] for i in rank]


def _validated_instance_number_order(
    dcm_paths: Sequence[Path], headers: Sequence[pydicom.Dataset]
) -> list[Path] | None:
    instance_numbers: list[int] = []
    for dataset in headers:
        if "InstanceNumber" not in dataset:
            return None
        try:
            instance_numbers.append(int(dataset.InstanceNumber))
        except (TypeError, ValueError):
            return None
    if len(set(instance_numbers)) != len(instance_numbers):
        return None
    order = sorted(range(len(headers)), key=lambda i: instance_numbers[i])
    return [dcm_paths[i] for i in order]


def _validated_pixel_spacing(
    headers: Sequence[pydicom.Dataset],
) -> tuple[float, ...] | None:
    """The `PixelSpacing` precondition from the Phase 3B spec, section 5.

    Physical framing letterboxes each slice by its real millimetre footprint,
    so it needs spacing that is present, parseable as two finite values,
    strictly positive, and identical across the series. A candidate failing
    any of those cannot be framed however well its slices order, which is why
    this gates both ordering routes rather than only the geometry one.

    "Consistent" is checked as exact equality of the parsed floats rather
    than within a tolerance. DICOM stores `PixelSpacing` as a decimal string
    that is in practice identical on every slice of a series, so no tolerance
    constant is invented here; a series that genuinely varies shows up as
    unusable in the aggregate telemetry rather than being silently accepted.

    Returns:
        The shared `(row_spacing, column_spacing)`, or `None` if any slice
        fails the precondition.
    """
    reference: tuple[float, ...] | None = None
    for dataset in headers:
        if "PixelSpacing" not in dataset:
            return None
        # `_finite_floats` also rejects a zero-length element (reads back as
        # `None`) and a VM-1 value (a bare `DSfloat`), both of which are
        # present-but-unusable rather than absent.
        spacing = _finite_floats(dataset.PixelSpacing, 2)
        if spacing is None or any(value <= 0.0 for value in spacing):
            return None
        if reference is None:
            reference = spacing
        elif spacing != reference:
            return None
    return reference


def _validate_and_order(
    dcm_paths: Sequence[Path],
    headers: Sequence[pydicom.Dataset],
    orientation_tolerance: float,
    position_tolerance_mm: float,
    unit_norm_tolerance: float,
    orthogonality_tolerance: float,
) -> OrderingValidation:
    if _validated_pixel_spacing(headers) is None:
        return OrderingValidation(usable=False, method=None, ordered_paths=None)

    geometry_order = _validated_geometry_order(
        dcm_paths,
        headers,
        orientation_tolerance,
        position_tolerance_mm,
        unit_norm_tolerance,
        orthogonality_tolerance,
    )
    if geometry_order is not None:
        return OrderingValidation(
            usable=True, method="geometry", ordered_paths=tuple(geometry_order)
        )

    instance_order = _validated_instance_number_order(dcm_paths, headers)
    if instance_order is not None:
        return OrderingValidation(
            usable=True, method="instance_number", ordered_paths=tuple(instance_order)
        )

    return OrderingValidation(usable=False, method=None, ordered_paths=None)


def _require_tolerance_in_range(
    name: str,
    value: float,
    low: float,
    high: float,
    low_inclusive: bool = True,
    high_inclusive: bool = True,
) -> None:
    if not math.isfinite(value):
        raise ValueError(f"{name} must be finite, got {value}")
    below = value < low if low_inclusive else value <= low
    above = value > high if high_inclusive else value >= high
    if below or above:
        low_bracket = "[" if low_inclusive else "("
        high_bracket = "]" if high_inclusive else ")"
        raise ValueError(f"{name} must be in {low_bracket}{low}, {high}{high_bracket}, got {value}")


def validate_and_order_series(
    series_dir: Path,
    *,
    orientation_tolerance: float = _ORIENTATION_TOLERANCE_DEFAULT,
    position_tolerance_mm: float = _POSITION_TOLERANCE_MM_DEFAULT,
    unit_norm_tolerance: float = _UNIT_NORM_TOLERANCE_DEFAULT,
    orthogonality_tolerance: float = _ORTHOGONALITY_TOLERANCE_DEFAULT,
) -> OrderingValidation:
    """Validate whether `series_dir`'s slices can be reliably, anatomically ordered.

    Tries true DICOM geometry first: every slice must have finite, parseable
    `ImagePositionPatient`/`ImageOrientationPatient`; unit-length row/column
    direction cosines (within `unit_norm_tolerance`); row and column
    direction cosines mutually orthogonal (within `orthogonality_tolerance`);
    every slice's row *and* column direction cosines individually consistent
    with the first slice's (cosine similarity >= `orientation_tolerance` for
    both -- comparing only the derived normal would accept a 90-degree
    in-plane rotation between slices, since that leaves the normal
    unchanged); and projected positions that are pairwise distinguishable
    (>= `position_tolerance_mm` apart). Falls back to `InstanceNumber` order
    only if every slice has one, parseable as an integer, with no
    duplicates. If neither route validates, the series is reported unusable
    rather than silently falling back to filename order -- an ordering this
    project never labels anatomical without validation
    (`docs/collaboration/archive/2026-08-10-phase-3-baseline-modeling.md` rounds 45, 49, and 52).

    The reviewed, production-grade contract is the four defaults below,
    frozen in rounds 53 and 57 of
    `docs/collaboration/archive/2026-08-10-phase-3-baseline-modeling.md` -- no
    repository caller overrides them. The four tolerance arguments are
    keyword-only and exist for tests/diagnostics that need to probe the
    validation boundary directly; each argument's stated numeric range only
    rejects non-finite and structurally nonsensical values (see
    `_require_tolerance_in_range`), it does not mean every value inside
    that range preserves the underlying geometric requirement -- e.g.
    `orientation_tolerance=0.0` re-admits the exact 90-degree in-plane
    rotation the default is designed to reject, and `unit_norm_tolerance`/
    `orthogonality_tolerance` near their upper bound make those checks
    nearly vacuous (round 57, cleanup 2).

    Args:
        series_dir: Directory containing one series' `.dcm` slice files.
        orientation_tolerance: Minimum cosine similarity each slice's row
            and column direction cosines must have with the first slice's.
            Must be in [0.0, 1.0]; default `0.999` is the reviewed value.
        position_tolerance_mm: Minimum spacing required between any two
            slices' projected positions. Must be in (0.0, 1000.0]; default
            `0.01` is the reviewed value.
        unit_norm_tolerance: Maximum allowed deviation of a direction-cosine
            vector's norm from 1.0. Must be in [0.0, 1.0); default `0.01` is
            the reviewed value.
        orthogonality_tolerance: Maximum allowed |dot product| between a
            slice's (normalized) row and column direction cosines. Must be
            in [0.0, 1.0); default `0.01` is the reviewed value.

    Returns:
        The computed `OrderingValidation`. An unreadable or malformed
        `.dcm` file counts as unusable (`usable=False`), the same as failed
        geometry/`InstanceNumber` validation -- a candidate this project
        can't read is a candidate it can't trust, not a reason to crash the
        caller.

    Raises:
        FileNotFoundError: If `series_dir` contains no `.dcm` files.
        ValueError: If any tolerance argument is out of its valid range.
    """
    # Bounds are deliberately tighter than "any non-negative float": an
    # infinite or requirement-defeating value (e.g. a unit-norm/orthogonality
    # tolerance >= 1.0 accepts a zero/degenerate vector; a zero position
    # tolerance admits exact duplicate positions via the strict "<" spacing
    # check; a negative orientation tolerance can admit oppositely-directed
    # axes) would silently disable the very check it configures rather than
    # raising (round 55, finding 3).
    _require_tolerance_in_range("orientation_tolerance", orientation_tolerance, 0.0, 1.0)
    _require_tolerance_in_range(
        "position_tolerance_mm",
        position_tolerance_mm,
        0.0,
        1000.0,
        low_inclusive=False,
    )
    _require_tolerance_in_range(
        "unit_norm_tolerance", unit_norm_tolerance, 0.0, 1.0, high_inclusive=False
    )
    _require_tolerance_in_range(
        "orthogonality_tolerance", orthogonality_tolerance, 0.0, 1.0, high_inclusive=False
    )

    dcm_paths = sorted(series_dir.glob("*.dcm"))
    if not dcm_paths:
        raise FileNotFoundError(f"No .dcm files found in {series_dir}")
    try:
        headers = [pydicom.dcmread(path, stop_before_pixels=True) for path in dcm_paths]
    except (pydicom.errors.InvalidDicomError, OSError):
        return OrderingValidation(usable=False, method=None, ordered_paths=None)
    return _validate_and_order(
        dcm_paths,
        headers,
        orientation_tolerance,
        position_tolerance_mm,
        unit_norm_tolerance,
        orthogonality_tolerance,
    )
