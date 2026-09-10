import math
from pathlib import Path

import numpy as np
import pytest
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

from knee_mri.ordering import OrderingValidation, validate_and_order_series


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


# -- validate_and_order_series --


def test_validate_and_order_series_uses_geometry_when_valid(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    orientation = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    # Filenames deliberately sort opposite to the true geometric (z) order.
    _write_synthetic_slice(
        series_dir / "a_last.dcm",
        instance_number=3,
        image_position_patient=(30.0, 0.0, 10.0),
        image_orientation_patient=orientation,
    )
    _write_synthetic_slice(
        series_dir / "b_middle.dcm",
        instance_number=2,
        image_position_patient=(30.0, 0.0, 5.0),
        image_orientation_patient=orientation,
    )
    _write_synthetic_slice(
        series_dir / "c_first.dcm",
        instance_number=1,
        image_position_patient=(30.0, 0.0, 0.0),
        image_orientation_patient=orientation,
    )

    result = validate_and_order_series(series_dir)

    assert result.usable is True
    assert result.method == "geometry"
    assert [path.name for path in result.ordered_paths] == [
        "c_first.dcm",
        "b_middle.dcm",
        "a_last.dcm",
    ]


def test_validate_and_order_series_falls_back_to_instance_number_without_geometry(
    tmp_path: Path,
):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    # Filenames deliberately sort opposite to InstanceNumber, so this only
    # passes if the fallback actually uses InstanceNumber, not filename.
    _write_synthetic_slice(series_dir / "a_first.dcm", instance_number=3)
    _write_synthetic_slice(series_dir / "b_middle.dcm", instance_number=2)
    _write_synthetic_slice(series_dir / "c_last.dcm", instance_number=1)

    result = validate_and_order_series(series_dir)

    assert result.usable is True
    assert result.method == "instance_number"
    assert [path.name for path in result.ordered_paths] == [
        "c_last.dcm",
        "b_middle.dcm",
        "a_first.dcm",
    ]


def test_validate_and_order_series_unusable_on_duplicate_instance_numbers(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    # No geometry, and both slices share the same InstanceNumber: this must
    # be reported unusable, not silently fall back to filename order.
    _write_synthetic_slice(series_dir / "1.dcm", instance_number=1)
    _write_synthetic_slice(series_dir / "2.dcm", instance_number=1)

    result = validate_and_order_series(series_dir)

    assert result == OrderingValidation(usable=False, method=None, ordered_paths=None)


def test_validate_and_order_series_unusable_on_inconsistent_orientation(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    # Two slices with very different orientation -- not one coherent series.
    _write_synthetic_slice(
        series_dir / "1.dcm",
        instance_number=1,
        image_position_patient=(0.0, 0.0, 0.0),
        image_orientation_patient=(1.0, 0.0, 0.0, 0.0, 1.0, 0.0),
    )
    _write_synthetic_slice(
        series_dir / "2.dcm",
        instance_number=2,
        image_position_patient=(0.0, 0.0, 5.0),
        image_orientation_patient=(0.0, 1.0, 0.0, 0.0, 0.0, 1.0),
    )

    result = validate_and_order_series(series_dir)

    # Geometry route fails (inconsistent orientation); InstanceNumber route
    # is valid and unique, so it's the accepted fallback.
    assert result.usable is True
    assert result.method == "instance_number"


def test_validate_and_order_series_unusable_on_duplicate_positions(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    orientation = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    # Both slices at the identical physical position -- geometry can't order them.
    _write_synthetic_slice(
        series_dir / "1.dcm",
        instance_number=1,
        image_position_patient=(0.0, 0.0, 0.0),
        image_orientation_patient=orientation,
    )
    _write_synthetic_slice(
        series_dir / "2.dcm",
        instance_number=2,
        image_position_patient=(0.0, 0.0, 0.0),
        image_orientation_patient=orientation,
    )

    result = validate_and_order_series(series_dir)

    # Geometry route fails (duplicate position); InstanceNumber route is
    # valid and unique, so it's the accepted fallback.
    assert result.usable is True
    assert result.method == "instance_number"


def test_validate_and_order_series_unusable_when_neither_route_validates(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    orientation = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    # Duplicate position (geometry fails) AND duplicate InstanceNumber
    # (InstanceNumber fails too): genuinely unusable.
    _write_synthetic_slice(
        series_dir / "1.dcm",
        instance_number=1,
        image_position_patient=(0.0, 0.0, 0.0),
        image_orientation_patient=orientation,
    )
    _write_synthetic_slice(
        series_dir / "2.dcm",
        instance_number=1,
        image_position_patient=(0.0, 0.0, 0.0),
        image_orientation_patient=orientation,
    )

    result = validate_and_order_series(series_dir)

    assert result == OrderingValidation(usable=False, method=None, ordered_paths=None)


def test_validate_and_order_series_raises_on_empty_directory(tmp_path: Path):
    empty_dir = tmp_path / "empty_series"
    empty_dir.mkdir()

    with pytest.raises(FileNotFoundError, match=r"No \.dcm files"):
        validate_and_order_series(empty_dir)


def test_validate_and_order_series_unusable_on_unreadable_file(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    (series_dir / "1.dcm").write_bytes(b"not a real dicom file")

    result = validate_and_order_series(series_dir)

    assert result == OrderingValidation(usable=False, method=None, ordered_paths=None)


def test_validate_and_order_series_rejects_in_plane_rotation_between_slices(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    # Both slices share the same derived normal (0, 0, 1), but the second is
    # rotated 90 degrees in-plane -- a normal-only check would wrongly
    # accept this as one coherent series.
    _write_synthetic_slice(
        series_dir / "1.dcm",
        instance_number=1,
        image_position_patient=(0.0, 0.0, 0.0),
        image_orientation_patient=(1.0, 0.0, 0.0, 0.0, 1.0, 0.0),
    )
    _write_synthetic_slice(
        series_dir / "2.dcm",
        instance_number=1,  # duplicate on purpose to disable the InstanceNumber fallback
        image_position_patient=(0.0, 0.0, 1.0),
        image_orientation_patient=(0.0, 1.0, 0.0, -1.0, 0.0, 0.0),
    )

    result = validate_and_order_series(series_dir)

    assert result == OrderingValidation(usable=False, method=None, ordered_paths=None)


def test_validate_and_order_series_rejects_rotation_about_a_shared_row_axis(tmp_path: Path):
    """Two slices sharing a row direction but rotated about it.

    Round 52 finding 3 required BOTH row and column agreement, precisely
    because comparing derived normals alone accepts an in-plane rotation.
    But the existing in-plane-rotation fixture rotates 90 degrees, which
    changes the row direction too -- so the ROW check alone catches it and
    the COLUMN check is never exercised. Mutation testing confirmed the whole
    column clause could be deleted with the suite still green.

    Here both slices are orthonormal and share row (1,0,0) exactly, so only
    the column comparison can reject them: dot((0,1,0), (0,0,1)) == 0.
    """
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    _write_synthetic_slice(
        series_dir / "1.dcm",
        instance_number=1,  # duplicated below to disable the InstanceNumber route
        image_position_patient=(0.0, 0.0, 0.0),
        image_orientation_patient=(1.0, 0.0, 0.0, 0.0, 1.0, 0.0),
    )
    _write_synthetic_slice(
        series_dir / "2.dcm",
        instance_number=1,
        image_position_patient=(0.0, 0.0, 1.0),
        image_orientation_patient=(1.0, 0.0, 0.0, 0.0, 0.0, 1.0),
    )

    result = validate_and_order_series(series_dir)

    assert result == OrderingValidation(usable=False, method=None, ordered_paths=None)


def test_validate_and_order_series_rejects_non_unit_orientation_vectors(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    # Direction cosines with norm 2.0, not the DICOM-required 1.0.
    non_unit_orientation = (2.0, 0.0, 0.0, 0.0, 2.0, 0.0)
    _write_synthetic_slice(
        series_dir / "1.dcm",
        instance_number=1,
        image_position_patient=(0.0, 0.0, 0.0),
        image_orientation_patient=non_unit_orientation,
    )
    _write_synthetic_slice(
        series_dir / "2.dcm",
        instance_number=1,
        image_position_patient=(0.0, 0.0, 1.0),
        image_orientation_patient=non_unit_orientation,
    )

    result = validate_and_order_series(series_dir)

    assert result == OrderingValidation(usable=False, method=None, ordered_paths=None)


def test_validate_and_order_series_rejects_non_orthogonal_orientation_vectors(tmp_path: Path):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    # Row and column direction cosines are not orthogonal (45 degrees apart).
    root_half = 0.7071067811865476
    non_orthogonal_orientation = (1.0, 0.0, 0.0, root_half, root_half, 0.0)
    _write_synthetic_slice(
        series_dir / "1.dcm",
        instance_number=1,
        image_position_patient=(0.0, 0.0, 0.0),
        image_orientation_patient=non_orthogonal_orientation,
    )
    _write_synthetic_slice(
        series_dir / "2.dcm",
        instance_number=1,
        image_position_patient=(0.0, 0.0, 1.0),
        image_orientation_patient=non_orthogonal_orientation,
    )

    result = validate_and_order_series(series_dir)

    assert result == OrderingValidation(usable=False, method=None, ordered_paths=None)


def test_validate_and_order_series_accepts_slightly_under_unit_identical_orientation(
    tmp_path: Path,
):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    # Norm 0.995 is within the default 0.01 unit-norm tolerance. Both slices
    # share the exact same (scaled) direction cosines, so a true cosine-
    # similarity comparison between them must be 1.0 regardless of the
    # shared norm -- a raw (non-normalized) dot product would instead
    # compare 0.995**2 == 0.990025 against the 0.999 orientation tolerance
    # and wrongly reject this series (round 55, finding 2).
    scale = 0.995
    orientation = (scale, 0.0, 0.0, 0.0, scale, 0.0)
    _write_synthetic_slice(
        series_dir / "1.dcm",
        instance_number=1,  # duplicate on purpose to disable the InstanceNumber fallback
        image_position_patient=(0.0, 0.0, 0.0),
        image_orientation_patient=orientation,
    )
    _write_synthetic_slice(
        series_dir / "2.dcm",
        instance_number=1,
        image_position_patient=(0.0, 0.0, 1.0),
        image_orientation_patient=orientation,
    )

    result = validate_and_order_series(series_dir)

    assert result.usable is True
    assert result.method == "geometry"

    # A genuinely misaligned orientation -- not merely under-unit-norm --
    # is still correctly rejected once vectors are normalized before the
    # cosine-similarity comparison; see
    # test_validate_and_order_series_rejects_in_plane_rotation_between_slices
    # for that case (exactly unit-norm, orthogonal per-slice, but rotated
    # relative to each other).


@pytest.mark.parametrize(
    "kwargs",
    [
        {"orientation_tolerance": 1.5},
        {"orientation_tolerance": -1.5},
        {"orientation_tolerance": math.inf},
        {"position_tolerance_mm": -0.01},
        {"position_tolerance_mm": 0.0},
        {"position_tolerance_mm": math.inf},
        {"unit_norm_tolerance": -0.01},
        {"unit_norm_tolerance": 1.0},
        {"unit_norm_tolerance": math.inf},
        {"orthogonality_tolerance": -0.01},
        {"orthogonality_tolerance": 1.0},
        {"orthogonality_tolerance": math.inf},
    ],
)
def test_validate_and_order_series_rejects_nonsensical_tolerances(tmp_path: Path, kwargs: dict):
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    _write_synthetic_slice(series_dir / "1.dcm", instance_number=1)

    with pytest.raises(ValueError, match=r"must be (in|finite)"):
        validate_and_order_series(series_dir, **kwargs)


# -- PixelSpacing precondition (spec section 5, plan task 1) --


def _write_spacing_pair(series_dir: Path, first_spacing, second_spacing) -> None:
    """Two otherwise-valid geometry slices with unique InstanceNumbers.

    Both ordering routes would validate this series, so any `usable=False`
    below is attributable to the PixelSpacing precondition alone.
    """
    orientation = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    for instance_number, spacing in ((1, first_spacing), (2, second_spacing)):
        _write_synthetic_slice(
            series_dir / f"{instance_number}.dcm",
            instance_number=instance_number,
            image_position_patient=(0.0, 0.0, float(instance_number)),
            image_orientation_patient=orientation,
            pixel_spacing=spacing,
        )


@pytest.mark.parametrize(
    ("label", "first_spacing", "second_spacing"),
    [
        ("absent", None, None),
        ("zero", (0.0, 0.0), (0.0, 0.0)),
        ("negative", (-0.5, -0.5), (-0.5, -0.5)),
        ("one_component_negative", (0.5, -0.5), (0.5, -0.5)),
        ("non_finite", (float("nan"), 0.5), (float("nan"), 0.5)),
        ("infinite", (float("inf"), 0.5), (float("inf"), 0.5)),
        ("wrong_vm_single_value", (0.5,), (0.5,)),
        ("inconsistent_across_slices", (0.5, 0.5), (0.6, 0.6)),
    ],
)
def test_validate_and_order_series_requires_usable_pixel_spacing(
    tmp_path: Path, label: str, first_spacing, second_spacing
):
    """Spec section 5: a candidate without present, finite, positive and
    consistent PixelSpacing is unusable, so the caller retries the next
    ranked same-plane series. Physical framing cannot letterbox without it,
    which is why this holds regardless of which ordering route would succeed.
    """
    series_dir = tmp_path / label
    series_dir.mkdir()
    _write_spacing_pair(series_dir, first_spacing, second_spacing)

    result = validate_and_order_series(series_dir)

    assert result == OrderingValidation(usable=False, method=None, ordered_paths=None)


def test_validate_and_order_series_accepts_consistent_positive_spacing(tmp_path: Path):
    """Regression guard: the precondition must not reject ordinary series."""
    series_dir = tmp_path / "series"
    series_dir.mkdir()
    _write_spacing_pair(series_dir, (0.5, 0.4), (0.5, 0.4))

    result = validate_and_order_series(series_dir)

    assert result.usable is True
    assert result.method == "geometry"
