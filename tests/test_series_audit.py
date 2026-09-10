from pathlib import Path

import numpy as np
import pytest
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

from knee_mri.series_audit import SeriesAudit, audit_series, series_transfer_syntax

# -- audit_series (integration, synthetic on-disk DICOM) --


def _write_synthetic_slice(
    path: Path,
    instance_number: int,
    *,
    image_position_patient: tuple[float, float, float] | None = None,
    image_orientation_patient: tuple[float, ...] | None = None,
    pixel_spacing: tuple[float, ...] | None = (1.0, 1.0),
    laterality: str | None = None,
    image_laterality: str | None = None,
    corrupt_pixel_data: bool = False,
    omit_instance_number: bool = False,
) -> None:
    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = generate_uid()
    file_meta.MediaStorageSOPInstanceUID = generate_uid()
    file_meta.TransferSyntaxUID = ExplicitVRLittleEndian

    ds = FileDataset(str(path), {}, file_meta=file_meta, preamble=b"\x00" * 128)
    ds.is_little_endian = True
    ds.is_implicit_VR = False

    ds.SOPClassUID = file_meta.MediaStorageSOPClassUID
    ds.SOPInstanceUID = file_meta.MediaStorageSOPInstanceUID
    if not omit_instance_number:
        ds.InstanceNumber = instance_number
    ds.Rows = 4
    ds.Columns = 4
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 0

    if image_position_patient is not None:
        ds.ImagePositionPatient = list(image_position_patient)
    if image_orientation_patient is not None:
        ds.ImageOrientationPatient = list(image_orientation_patient)
    if pixel_spacing is not None:
        ds.PixelSpacing = list(pixel_spacing)
    if laterality is not None:
        ds.Laterality = laterality
    if image_laterality is not None:
        ds.ImageLaterality = image_laterality

    if corrupt_pixel_data:
        ds.PixelData = b"\x00\x00"  # far too short for a 4x4x16-bit slice
    else:
        pixels = np.full((4, 4), instance_number, dtype=np.uint16)
        ds.PixelData = pixels.tobytes()

    ds.save_as(str(path), write_like_original=False)


def test_audit_series_reports_geometry_order_and_laterality(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    orientation = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    for instance_number, z in [(1, 0.0), (2, 5.0), (3, 10.0)]:
        _write_synthetic_slice(
            series_dir / f"{instance_number}.dcm",
            instance_number=instance_number,
            image_position_patient=(30.0, 0.0, z),
            image_orientation_patient=orientation,
            pixel_spacing=(1.0, 1.0),
            laterality="L",
        )

    result = audit_series(series_dir)

    assert isinstance(result, SeriesAudit)
    assert result.slice_count == 3
    assert result.has_full_geometry_tags is True
    assert result.order_agreement == pytest.approx(1.0)
    assert result.laterality_tag_present_fraction == pytest.approx(1.0)
    assert result.laterality_tag == "L"
    assert result.laterality_tag_consistent is True
    assert result.laterality_from_geometry == "L"
    assert result.laterality_conflict is False
    assert result.laterality_filled_by_geometry is False
    assert result.pixel_spacing == (1.0, 1.0)
    assert result.decode_attempted == 3
    assert result.decode_failures == 0
    assert len(result.decode_results) == 3
    assert all(succeeded for _, succeeded in result.decode_results)


def test_audit_series_reports_consistent_reversal_as_negative_correlation(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    orientation = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    # InstanceNumber increases while geometry position decreases: a
    # consistent reversal, not disagreement.
    for instance_number, z in [(1, 10.0), (2, 5.0), (3, 0.0)]:
        _write_synthetic_slice(
            series_dir / f"{instance_number}.dcm",
            instance_number=instance_number,
            image_position_patient=(30.0, 0.0, z),
            image_orientation_patient=orientation,
            pixel_spacing=(1.0, 1.0),
        )

    result = audit_series(series_dir)

    assert result.order_agreement == pytest.approx(-1.0)


def test_audit_series_falls_back_to_image_laterality(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    for instance_number in (1, 2):
        _write_synthetic_slice(
            series_dir / f"{instance_number}.dcm",
            instance_number=instance_number,
            image_laterality="R",
        )

    result = audit_series(series_dir)

    assert result.laterality_tag_present_fraction == pytest.approx(1.0)
    assert result.laterality_tag == "R"
    assert result.laterality_tag_consistent is True


def test_audit_series_rejects_invalid_laterality_values(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    _write_synthetic_slice(series_dir / "1.dcm", instance_number=1, laterality="")
    _write_synthetic_slice(series_dir / "2.dcm", instance_number=2, laterality="U")

    result = audit_series(series_dir)

    assert result.laterality_tag_present_fraction == pytest.approx(0.0)
    assert result.laterality_tag is None
    assert result.laterality_tag_consistent is True


def test_audit_series_flags_inconsistent_laterality_across_slices(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    _write_synthetic_slice(series_dir / "1.dcm", instance_number=1, laterality="L")
    _write_synthetic_slice(series_dir / "2.dcm", instance_number=2, laterality="R")

    result = audit_series(series_dir)

    assert result.laterality_tag_present_fraction == pytest.approx(1.0)
    assert result.laterality_tag_consistent is False
    assert result.laterality_tag is None


def test_audit_series_flags_cross_tag_conflict_between_laterality_tags(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    _write_synthetic_slice(
        series_dir / "1.dcm", instance_number=1, laterality="L", image_laterality="R"
    )

    result = audit_series(series_dir)

    assert result.laterality_cross_tag_conflict is True
    # Laterality still takes precedence for the resolved call.
    assert result.laterality_tag == "L"


def test_audit_series_no_cross_tag_conflict_when_tags_agree(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    _write_synthetic_slice(
        series_dir / "1.dcm", instance_number=1, laterality="L", image_laterality="L"
    )

    result = audit_series(series_dir)

    assert result.laterality_cross_tag_conflict is False


def test_audit_series_resolved_call_prefers_tag_over_geometry(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    _write_synthetic_slice(
        series_dir / "1.dcm",
        instance_number=1,
        image_position_patient=(-30.0, 0.0, 0.0),
        image_orientation_patient=(1.0, 0.0, 0.0, 0.0, 1.0, 0.0),
        pixel_spacing=(1.0, 1.0),
        laterality="L",
    )

    result = audit_series(series_dir)

    # Geometry alone would call this "R" (negative x); the tag still wins.
    assert result.laterality_from_geometry == "R"
    assert result.laterality_resolved_call == "L"


def test_audit_series_resolved_call_falls_back_to_geometry(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    _write_synthetic_slice(
        series_dir / "1.dcm",
        instance_number=1,
        image_position_patient=(30.0, 0.0, 0.0),
        image_orientation_patient=(1.0, 0.0, 0.0, 0.0, 1.0, 0.0),
        pixel_spacing=(1.0, 1.0),
    )

    result = audit_series(series_dir)

    assert result.laterality_tag is None
    assert result.laterality_resolved_call == "L"


def test_audit_series_resolved_call_none_when_unresolvable(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    _write_synthetic_slice(series_dir / "1.dcm", instance_number=1)

    result = audit_series(series_dir)

    assert result.laterality_resolved_call is None


def test_audit_series_reports_geometry_filling_a_missing_laterality_tag(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    orientation = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    for instance_number, z in [(1, 0.0), (2, 5.0)]:
        _write_synthetic_slice(
            series_dir / f"{instance_number}.dcm",
            instance_number=instance_number,
            image_position_patient=(30.0, 0.0, z),
            image_orientation_patient=orientation,
            pixel_spacing=(1.0, 1.0),
        )

    result = audit_series(series_dir)

    assert result.laterality_tag is None
    assert result.laterality_from_geometry == "L"
    assert result.laterality_filled_by_geometry is True
    assert result.laterality_conflict is False


def test_audit_series_handles_missing_geometry_tags(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    for instance_number in (1, 2):
        _write_synthetic_slice(
            series_dir / f"{instance_number}.dcm", instance_number, pixel_spacing=None
        )

    result = audit_series(series_dir)

    assert result.has_full_geometry_tags is False
    assert result.order_agreement is None
    assert result.laterality_tag_present_fraction == pytest.approx(0.0)
    assert result.laterality_from_geometry is None
    assert result.laterality_conflict is False
    assert result.laterality_filled_by_geometry is False
    assert result.pixel_spacing is None


def test_audit_series_counts_pixel_decode_failures(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    _write_synthetic_slice(series_dir / "1.dcm", instance_number=1, corrupt_pixel_data=True)
    _write_synthetic_slice(series_dir / "2.dcm", instance_number=2)

    result = audit_series(series_dir, decode_sample_size=2)

    assert result.decode_attempted == 2
    assert result.decode_failures == 1
    assert len(result.decode_results) == 2
    assert sum(1 for _, succeeded in result.decode_results if not succeeded) == 1
    assert all(transfer_syntax != "unknown" for transfer_syntax, _ in result.decode_results)


def test_audit_series_raises_on_empty_directory(tmp_path: Path):
    empty_dir = tmp_path / "empty_series"
    empty_dir.mkdir()

    with pytest.raises(FileNotFoundError, match=r"No \.dcm files"):
        audit_series(empty_dir)


def test_audit_series_does_not_crash_on_degenerate_present_orientation(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    # Row and column direction cosines identical: geometry tags are present
    # but the cross product (slice normal) is degenerate.
    degenerate_orientation = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    _write_synthetic_slice(
        series_dir / "1.dcm",
        instance_number=1,
        image_position_patient=(0.0, 0.0, 0.0),
        image_orientation_patient=degenerate_orientation,
    )
    _write_synthetic_slice(
        series_dir / "2.dcm",
        instance_number=2,
        image_position_patient=(0.0, 0.0, 1.0),
        image_orientation_patient=degenerate_orientation,
    )

    result = audit_series(series_dir)

    assert result.order_agreement is None
    # Geometry fails (degenerate), but valid unique InstanceNumbers let the
    # fallback route still validate the series.
    assert result.ordering_usable is True
    assert result.ordering_method == "instance_number"


def test_audit_series_does_not_crash_on_missing_instance_number(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    orientation = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    _write_synthetic_slice(
        series_dir / "1.dcm",
        instance_number=1,
        image_position_patient=(0.0, 0.0, 0.0),
        image_orientation_patient=orientation,
        omit_instance_number=True,
    )
    _write_synthetic_slice(
        series_dir / "2.dcm",
        instance_number=2,
        image_position_patient=(0.0, 0.0, 1.0),
        image_orientation_patient=orientation,
        omit_instance_number=True,
    )

    result = audit_series(series_dir)

    assert result.order_agreement is None
    # Valid geometry lets the series validate even without InstanceNumber.
    assert result.ordering_usable is True
    assert result.ordering_method == "geometry"


def test_audit_series_counts_unreadable_header_in_mixed_series(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    orientation = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    _write_synthetic_slice(
        series_dir / "1.dcm",
        instance_number=1,
        image_position_patient=(0.0, 0.0, 0.0),
        image_orientation_patient=orientation,
        pixel_spacing=(1.0, 1.0),
        laterality="L",
    )
    _write_synthetic_slice(
        series_dir / "2.dcm",
        instance_number=2,
        image_position_patient=(0.0, 0.0, 1.0),
        image_orientation_patient=orientation,
        pixel_spacing=(1.0, 1.0),
        laterality="L",
    )
    (series_dir / "3.dcm").write_bytes(b"not a real dicom file")

    result = audit_series(series_dir)

    assert result.slice_count == 3
    assert result.header_read_failures == 1
    # A series missing one member's data entirely cannot be validated as a
    # complete order, even though the two readable slices agree.
    assert result.ordering_usable is False
    assert result.ordering_method is None
    # An unreadable slice cannot prove it carries valid geometry tags, so it
    # counts against "coverage" claims rather than being silently excluded
    # from their denominator (round 57, cleanup 1) -- even though both
    # readable slices have full geometry tags and a valid "L" laterality
    # tag, has_full_geometry_tags is False and the fraction is 2/3, not 1.0.
    assert result.has_full_geometry_tags is False
    assert result.laterality_tag_present_fraction == pytest.approx(2 / 3)
    assert result.laterality_tag == "L"


def test_audit_series_handles_wholly_unreadable_series(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    (series_dir / "1.dcm").write_bytes(b"not a real dicom file")
    (series_dir / "2.dcm").write_bytes(b"also not a real dicom file")

    result = audit_series(series_dir)

    assert result.slice_count == 2
    assert result.header_read_failures == 2
    assert result.ordering_usable is False
    assert result.ordering_method is None
    assert result.has_full_geometry_tags is False
    assert result.order_agreement is None
    assert result.laterality_tag_present_fraction == pytest.approx(0.0)
    assert result.laterality_tag is None
    assert result.laterality_from_geometry is None
    assert result.pixel_spacing is None
    # Decode sampling still runs against the original files and reports
    # the same underlying unreadability as a decode failure.
    assert result.decode_failures == result.decode_attempted


@pytest.mark.parametrize(
    ("label", "orientation", "spacing", "expected_spacing", "expected_ordering_usable"),
    [
        # Unusable spacing now fails spec section 5's precondition, so the
        # series is not orderable either -- framing could not letterbox it.
        ("pixel_spacing_zero_length", (1.0, 0.0, 0.0, 0.0, 1.0, 0.0), (), None, False),
        ("pixel_spacing_vm_1", (1.0, 0.0, 0.0, 0.0, 1.0, 0.0), (0.5,), None, False),
        # Spacing is fine here; only the orientation is valueless, so the
        # geometry route fails and the InstanceNumber route still validates.
        ("orientation_zero_length", (), (0.5, 0.5), (0.5, 0.5), True),
    ],
)
def test_audit_series_survives_present_but_valueless_tags(
    tmp_path: Path,
    label: str,
    orientation: tuple,
    spacing: tuple,
    expected_spacing: tuple | None,
    expected_ordering_usable: bool,
):
    # A tag can be present and still carry no usable value: a zero-length
    # element reads back as None and a VM-1 PixelSpacing as a bare DSfloat,
    # both unsubscriptable. audit_series documents FileNotFoundError as its
    # only exception, and one such slice anywhere in the corpus would
    # otherwise abort the whole preflight run rather than degrade.
    series_dir = tmp_path / label
    series_dir.mkdir()
    for instance_number in (1, 2):
        _write_synthetic_slice(
            series_dir / f"{instance_number}.dcm",
            instance_number=instance_number,
            image_position_patient=(30.0, 0.0, 5.0 * instance_number),
            image_orientation_patient=orientation,
            pixel_spacing=spacing,
        )

    result = audit_series(series_dir)

    assert result.slice_count == 2
    assert result.pixel_spacing == expected_spacing
    # Geometry-derived laterality cannot resolve from a valueless tag, but
    # that degrades one diagnostic rather than condemning the series.
    assert result.laterality_from_geometry is None
    assert result.ordering_usable is expected_ordering_usable


# -- series_transfer_syntax (codec census, round 60 finding 8) --


def test_series_transfer_syntax_reads_representative_slice(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    for instance_number in (1, 2):
        _write_synthetic_slice(series_dir / f"{instance_number}.dcm", instance_number)

    # _write_synthetic_slice stores ExplicitVRLittleEndian (uncompressed).
    assert series_transfer_syntax(series_dir) == "1.2.840.10008.1.2.1"


def test_series_transfer_syntax_skips_unreadable_leading_file(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    # Sorts first, so a naive "read dcm_paths[0]" would report the series as
    # unknown even though every other slice states its syntax perfectly well.
    (series_dir / "0.dcm").write_bytes(b"not a real dicom file")
    _write_synthetic_slice(series_dir / "1.dcm", instance_number=1)

    assert series_transfer_syntax(series_dir) == "1.2.840.10008.1.2.1"


def test_series_transfer_syntax_none_when_every_file_unreadable(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    (series_dir / "1.dcm").write_bytes(b"not a real dicom file")
    (series_dir / "2.dcm").write_bytes(b"also not a real dicom file")

    assert series_transfer_syntax(series_dir) is None


def test_series_transfer_syntax_raises_on_empty_directory(tmp_path: Path):
    empty_dir = tmp_path / "empty_series"
    empty_dir.mkdir()

    with pytest.raises(FileNotFoundError, match=r"No \.dcm files"):
        series_transfer_syntax(empty_dir)
