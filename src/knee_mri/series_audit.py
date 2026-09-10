"""Aggregate-only audit of one DICOM series directory.

Reads a series' headers and a small pixel-decode sample to report geometry
tag coverage, ordering usability, laterality agreement, and decode
reliability -- the evidence used to inform the Phase 3B image pipeline
design before it was frozen (see
`docs/collaboration/archive/2026-08-10-phase-3-baseline-modeling.md`
round 38, finding 3). Every function here is aggregate/per-series -- callers
are responsible for not logging raw pixel data, report text, or study
identifiers alongside the results.

The geometry, ordering, and laterality primitives this composes live in
`knee_mri.geometry`, `knee_mri.ordering`, and `knee_mri.laterality`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pydicom

from knee_mri.geometry import (
    central_band_indices,
    order_agreement,
    slice_normal,
    slice_position,
)
from knee_mri.laterality import (
    _slice_laterality_cross_tag_conflict,
    _slice_laterality_tag,
    laterality_from_geometry,
)
from knee_mri.ordering import (
    _ORIENTATION_TOLERANCE_DEFAULT,
    _ORTHOGONALITY_TOLERANCE_DEFAULT,
    _POSITION_TOLERANCE_MM_DEFAULT,
    _UNIT_NORM_TOLERANCE_DEFAULT,
    OrderingValidation,
    _validate_and_order,
)

__all__ = ["SeriesAudit", "audit_series", "series_transfer_syntax"]


@dataclass(frozen=True)
class SeriesAudit:
    """Aggregate-only geometry/decode audit for one DICOM series.

    Attributes:
        slice_count: Number of `.dcm` files found.
        header_read_failures: Number of those files whose header could not
            be read (malformed DICOM or an OS-level read error). Any value
            above 0 means `ordering_usable`, `has_full_geometry_tags`, and
            `laterality_tag_present_fraction` are all forced away from a
            complete-coverage claim -- an unreadable slice can prove
            neither a valid order nor a present tag, so it counts against
            each of those rather than being silently excluded (round 55,
            finding 1; round 57, cleanup 1). The remaining diagnostics
            (resolved laterality call, pixel spacing, etc.) are still
            computed from whichever headers were read successfully.
        has_full_geometry_tags: Whether every slice in the series carries
            both `ImagePositionPatient` and `ImageOrientationPatient`.
            `False` whenever `header_read_failures` is above 0 -- an
            unreadable slice cannot prove it carries these tags, so it
            counts against this claim rather than being silently excluded
            from it (round 57, cleanup 1).
        order_agreement: Signed `InstanceNumber`-vs-geometry Spearman rank
            correlation, or `None` if geometry tags are missing or there are
            <2 slices. A value near +1 or -1 both mean the two orderings are
            consistently monotonic; the sign alone does not indicate which
            physical direction `InstanceNumber` increases in without a
            separately fixed geometry-axis convention.
        ordering_usable: Whether `validate_and_order_series`'s stricter
            production-grade gate (finite/parseable/non-degenerate/
            consistent-orientation/unique-position geometry, or else a
            fully-parseable-and-unique `InstanceNumber` sequence) passed --
            a stronger requirement than `has_full_geometry_tags`, which only
            checks tag presence, not validity.
        ordering_method: `"geometry"` or `"instance_number"` if
            `ordering_usable`, else `None`.
        laterality_tag_present_fraction: Fraction of `slice_count` slices
            carrying a valid (`L`/`R`) `Laterality` or `ImageLaterality`
            value. `0.0` is "no slice has a valid tag", `1.0` is "every
            slice does" (complete coverage); values between are partial
            coverage. An unreadable slice (see `header_read_failures`)
            always counts against this fraction, the same "can't prove a
            tag is present" reasoning as `has_full_geometry_tags` (round 57,
            cleanup 1).
        laterality_tag: The validated laterality value shared by every
            tag-bearing slice, or `None` if no slice has a valid tag, or if
            tag-bearing slices disagree with each other. Where a slice has
            both a valid `Laterality` and a disagreeing valid
            `ImageLaterality`, this uses `Laterality`'s value (see
            `laterality_cross_tag_conflict` for whether that happened).
        laterality_tag_consistent: Whether every tag-bearing slice's *call*
            (post cross-tag precedence) agrees (trivially `True` if no slice
            has a valid tag).
        laterality_cross_tag_conflict: Whether any single slice has both a
            valid `Laterality` and a valid `ImageLaterality` that disagree
            with each other -- a stronger, more specific signal than
            `laterality_tag_consistent`, which only compares the resolved
            call across slices and would not by itself surface this.
        laterality_from_geometry: The geometry-derived laterality call, if
            resolvable.
        laterality_conflict: Whether `laterality_tag` and
            `laterality_from_geometry` are both resolved and disagree.
        laterality_filled_by_geometry: Whether `laterality_tag` is
            unresolved (missing, invalid, or inconsistent across slices)
            while `laterality_from_geometry` is resolved -- the case where a
            geometry fallback actually recovers a call the tag alone
            couldn't make.
        laterality_resolved_call: `laterality_tag` if resolved, else
            `laterality_from_geometry`, else `None` -- one candidate
            tag-over-geometry precedence for audit/reporting purposes only.
            This precedence (and whether a cross-tag or tag/geometry
            conflict should ever be silently resolved rather than left
            unresolved) is a modeling-pipeline design decision, not yet
            approved; do not treat this field as production policy.
        pixel_spacing: The first slice's `PixelSpacing`, if present.
        decode_attempted: How many slices a full pixel decode was tried on.
        decode_failures: How many of those decodes raised an exception.
        decode_results: One `(transfer_syntax_uid, succeeded)` pair per
            attempted decode, so failures can be attributed to specific
            transfer syntaxes rather than reported as one undifferentiated
            rate.
    """

    slice_count: int
    header_read_failures: int
    has_full_geometry_tags: bool
    order_agreement: float | None
    ordering_usable: bool
    ordering_method: str | None
    laterality_tag_present_fraction: float
    laterality_tag: str | None
    laterality_tag_consistent: bool
    laterality_cross_tag_conflict: bool
    laterality_from_geometry: str | None
    laterality_conflict: bool
    laterality_filled_by_geometry: bool
    laterality_resolved_call: str | None
    pixel_spacing: tuple[float, float] | None
    decode_attempted: int
    decode_failures: int
    decode_results: tuple[tuple[str, bool], ...]


def series_transfer_syntax(series_dir: Path) -> str | None:
    """Read one representative slice's stored `TransferSyntaxUID`.

    Header-only and single-file by design: this is the cheap corpus-wide
    census that answers which transfer syntaxes actually occur
    (`docs/collaboration/archive/2026-08-10-phase-3-baseline-modeling.md`
    round 60, finding 8), not a decode reliability measurement --
    `audit_series`'s `decode_results` already covers that for a sampled
    subset. Scanning one header per series is what makes a full-corpus
    census affordable.

    Slices are tried in filename order until one yields a syntax, so a
    single corrupt file does not make an otherwise-readable series
    uncountable. In practice the first read succeeds: the sampled corpus
    measured zero header-read failures across 4,110 slices
    (`docs/7_image_baseline_insights.md` v6).

    Args:
        series_dir: Directory containing one series' `.dcm` slice files.

    Returns:
        The `TransferSyntaxUID` as a string, or `None` if no slice in the
        series could be read or none declared one.

    Raises:
        FileNotFoundError: If `series_dir` contains no `.dcm` files.
    """
    dcm_paths = sorted(series_dir.glob("*.dcm"))
    if not dcm_paths:
        raise FileNotFoundError(f"No .dcm files found in {series_dir}")

    for path in dcm_paths:
        try:
            dataset = pydicom.dcmread(path, stop_before_pixels=True)
            return str(dataset.file_meta.TransferSyntaxUID)
        except (pydicom.errors.InvalidDicomError, OSError, AttributeError):
            # Same narrow policy as every other reader here: a malformed or
            # unreadable file is data to count, never a reason to crash a
            # corpus-wide scan (round 55, finding 1).
            continue
    return None


def audit_series(series_dir: Path, decode_sample_size: int = 5) -> SeriesAudit:
    """Read every `.dcm` in `series_dir` and compute a geometry/decode audit.

    Header tags are read for every slice (cheap, `stop_before_pixels`) under
    the same narrow exception policy `validate_and_order_series` uses --
    malformed or unreadable files don't crash the audit, they're counted in
    `header_read_failures` and excluded from the diagnostics computed below.
    Pixel data is fully decoded only for a `central_band_indices` sample, so
    decode reliability is measured without paying full-series decode cost.
    The sample is drawn from the series' validated anatomical order when
    `validate_and_order_series` succeeds; when it doesn't, decode-
    reliability sampling (which doesn't depend on slice order) falls back
    to filename order for that narrow purpose only -- see `ordering_usable`/
    `ordering_method` for whether the order actually validated.

    Args:
        series_dir: Directory containing one series' `.dcm` slice files.
        decode_sample_size: How many slices to attempt full pixel decode on.

    Returns:
        The computed `SeriesAudit`.

    Raises:
        FileNotFoundError: If `series_dir` contains no `.dcm` files.
    """
    dcm_paths = sorted(series_dir.glob("*.dcm"))
    if not dcm_paths:
        raise FileNotFoundError(f"No .dcm files found in {series_dir}")

    headers: list[pydicom.Dataset] = []
    header_read_failures = 0
    for path in dcm_paths:
        try:
            headers.append(pydicom.dcmread(path, stop_before_pixels=True))
        except (pydicom.errors.InvalidDicomError, OSError):
            header_read_failures += 1
    slice_count = len(dcm_paths)

    if not headers:
        # Every file was unreadable: nothing to compute header-derived
        # diagnostics from. Decode sampling below still legitimately runs
        # against the original files and will itself report the failures.
        has_full_geometry_tags = False
        agreement: float | None = None
        ordering_validation = OrderingValidation(usable=False, method=None, ordered_paths=None)
        ordered_paths = dcm_paths
        laterality_tag_present_fraction = 0.0
        laterality_tag = None
        laterality_tag_consistent = True
        has_cross_tag_conflict = False
        geometry_laterality = None
        pixel_spacing = None
    else:
        first = headers[0]

        # An unreadable member cannot prove its own tags are present, so it
        # must not be silently excluded from a "coverage" claim -- treated
        # as tags absent, same as `laterality_tag_present_fraction` below
        # (round 57, cleanup 1).
        has_full_geometry_tags = header_read_failures == 0 and all(
            "ImagePositionPatient" in ds and "ImageOrientationPatient" in ds for ds in headers
        )

        # `has_full_geometry_tags` only checks tag *presence* (matching this
        # field's own contract), not validity -- a present-but-degenerate
        # orientation or a missing InstanceNumber on some slice must not
        # crash the whole audit, only leave this one diagnostic unresolved.
        agreement = None
        if has_full_geometry_tags:
            try:
                normal = slice_normal(first.ImageOrientationPatient)
                positions = [slice_position(ds.ImagePositionPatient, normal) for ds in headers]
                instance_numbers = [int(ds.InstanceNumber) for ds in headers]
                agreement = order_agreement(instance_numbers, positions)
            except (ValueError, TypeError, AttributeError, IndexError):
                agreement = None

        if header_read_failures > 0:
            # Can't validate a complete anatomical order when at least one
            # member's data is missing entirely (round 55, finding 1).
            ordering_validation = OrderingValidation(usable=False, method=None, ordered_paths=None)
        else:
            ordering_validation = _validate_and_order(
                dcm_paths,
                headers,
                _ORIENTATION_TOLERANCE_DEFAULT,
                _POSITION_TOLERANCE_MM_DEFAULT,
                _UNIT_NORM_TOLERANCE_DEFAULT,
                _ORTHOGONALITY_TOLERANCE_DEFAULT,
            )
        # Decode-reliability sampling doesn't need a validated order (decode
        # success/failure doesn't depend on slice order) -- fall back to
        # filename order only for that narrow purpose when validation fails,
        # never presented elsewhere as anatomical.
        ordered_paths = (
            ordering_validation.ordered_paths
            if ordering_validation.usable and ordering_validation.ordered_paths is not None
            else dcm_paths
        )

        slice_laterality_tags = [_slice_laterality_tag(ds) for ds in headers]
        has_cross_tag_conflict = any(_slice_laterality_cross_tag_conflict(ds) for ds in headers)
        present_tags = [tag for tag in slice_laterality_tags if tag is not None]
        # Denominator is every `.dcm` member, including unreadable ones --
        # an unreadable file cannot prove it carries a valid tag, so it
        # must count against coverage rather than being excluded from it
        # (round 57, cleanup 1). `slice_count` is always > 0 here since an
        # empty `series_dir` already raised above.
        laterality_tag_present_fraction = len(present_tags) / slice_count
        distinct_tags = set(present_tags)
        laterality_tag_consistent = len(distinct_tags) <= 1
        laterality_tag = present_tags[0] if laterality_tag_consistent and present_tags else None

        geometry_laterality = None
        if has_full_geometry_tags and "PixelSpacing" in first:
            try:
                geometry_laterality = laterality_from_geometry(
                    first.ImagePositionPatient,
                    first.ImageOrientationPatient,
                    int(first.Rows),
                    int(first.Columns),
                    first.PixelSpacing,
                )
            except (ValueError, TypeError, AttributeError, IndexError):
                geometry_laterality = None

        # A tag can be *present* and still carry no usable value: a
        # zero-length element reads back as `None`, and a VM-1 `PixelSpacing`
        # reads back as a bare `DSfloat`. Both are unsubscriptable, so the
        # presence check alone is not enough to make this build safe -- the
        # same presence-is-not-validity distinction `has_full_geometry_tags`
        # already documents. Degrade to `None` rather than aborting an audit
        # that is otherwise complete.
        pixel_spacing = None
        if "PixelSpacing" in first:
            try:
                pixel_spacing = (float(first.PixelSpacing[0]), float(first.PixelSpacing[1]))
            except (ValueError, TypeError, AttributeError, IndexError):
                pixel_spacing = None

    laterality_conflict = bool(
        laterality_tag and geometry_laterality and laterality_tag != geometry_laterality
    )
    laterality_filled_by_geometry = bool(laterality_tag is None and geometry_laterality is not None)
    laterality_resolved_call = laterality_tag if laterality_tag is not None else geometry_laterality

    sample_indices = central_band_indices(len(ordered_paths), decode_sample_size)
    decode_results: list[tuple[str, bool]] = []
    for index in sample_indices:
        path = ordered_paths[index]
        try:
            dataset = pydicom.dcmread(path)
            transfer_syntax = str(dataset.file_meta.TransferSyntaxUID)
            _ = dataset.pixel_array
            decode_results.append((transfer_syntax, True))
        except Exception:
            try:
                transfer_syntax = str(
                    pydicom.dcmread(path, stop_before_pixels=True).file_meta.TransferSyntaxUID
                )
            except Exception:
                transfer_syntax = "unknown"
            decode_results.append((transfer_syntax, False))
    decode_failures = sum(1 for _, succeeded in decode_results if not succeeded)

    return SeriesAudit(
        slice_count=slice_count,
        header_read_failures=header_read_failures,
        has_full_geometry_tags=has_full_geometry_tags,
        order_agreement=agreement,
        ordering_usable=ordering_validation.usable,
        ordering_method=ordering_validation.method,
        laterality_tag_present_fraction=laterality_tag_present_fraction,
        laterality_tag=laterality_tag,
        laterality_tag_consistent=laterality_tag_consistent,
        laterality_cross_tag_conflict=has_cross_tag_conflict,
        laterality_from_geometry=geometry_laterality,
        laterality_conflict=laterality_conflict,
        laterality_filled_by_geometry=laterality_filled_by_geometry,
        laterality_resolved_call=laterality_resolved_call,
        pixel_spacing=pixel_spacing,
        decode_attempted=len(sample_indices),
        decode_failures=decode_failures,
        decode_results=tuple(decode_results),
    )
