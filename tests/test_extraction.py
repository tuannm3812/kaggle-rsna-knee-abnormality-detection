from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import torch
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

from knee_mri.extraction import (
    ExtractionConfig,
    ExtractionTelemetry,
    build_study_vectors,
)
from knee_mri.study_features import EMBEDDING_DIM, PLANES, WIDE_EMBEDDING_DIM

GOLDEN = Path(__file__).parent / "fixtures" / "extraction_golden.npy"

ORIENTATIONS = {
    "Sagittal": (0.0, 1.0, 0.0, 0.0, 0.0, -1.0),
    "Coronal": (1.0, 0.0, 0.0, 0.0, 0.0, -1.0),
    "Axial": (1.0, 0.0, 0.0, 0.0, 1.0, 0.0),
}


def _write_slice(path: Path, instance_number: int, orientation, position) -> None:
    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = generate_uid()
    file_meta.MediaStorageSOPInstanceUID = generate_uid()
    file_meta.TransferSyntaxUID = ExplicitVRLittleEndian

    ds = FileDataset(str(path), {}, file_meta=file_meta, preamble=b"\x00" * 128)
    ds.is_little_endian = True
    ds.is_implicit_VR = False
    ds.SOPClassUID = file_meta.MediaStorageSOPClassUID
    ds.SOPInstanceUID = file_meta.MediaStorageSOPInstanceUID
    ds.InstanceNumber = instance_number
    ds.Rows = 8
    ds.Columns = 6
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 0
    ds.PixelSpacing = [0.5, 0.4]
    ds.ImageOrientationPatient = list(orientation)
    ds.ImagePositionPatient = list(position)
    ds.Laterality = "R"

    # Varying pixels. A constant slice fails intensity normalization's
    # insufficient-variation gate and would make every plane absent.
    rng = np.random.default_rng(instance_number)
    ds.PixelData = rng.integers(0, 4096, size=(8, 6), dtype=np.uint16).tobytes()
    ds.save_as(str(path), write_like_original=False)


def _study(root: Path, study_id: str, planes=PLANES, slice_count: int = 6) -> None:
    for plane in planes:
        series_dir = root / study_id / f"{study_id}-{plane}"
        series_dir.mkdir(parents=True)
        for index in range(slice_count):
            _write_slice(
                series_dir / f"{index:03d}.dcm",
                instance_number=index + 1,
                orientation=ORIENTATIONS[plane],
                position=(0.0, 0.0, float(index)),
            )


def _series_frame(study_ids, planes=PLANES) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "StudyInstanceUID": study_id,
                "SeriesInstanceUID": f"{study_id}-{plane}",
                "Anatomical_Plane": plane,
                "Fluid_Sensitive": 1,
                "Fat_Suppression": 1,
            }
            for study_id in study_ids
            for plane in planes
        ]
    )


class StubEncoder:
    """Deterministic and dependent on the pixels, so any upstream change moves
    the output. A constant encoder would hide reordering or reframing.
    """

    def __call__(self, batch: torch.Tensor) -> torch.Tensor:
        signature = batch.reshape(batch.shape[0], -1).mean(dim=1, keepdim=True)
        ramp = torch.arange(WIDE_EMBEDDING_DIM, dtype=torch.float32)
        return signature * (1.0 + ramp.unsqueeze(0))


def _fixture(tmp_path: Path):
    study_ids = ["study-a", "study-b"]
    root = tmp_path / "series"
    for study_id in study_ids:
        _study(root, study_id)
    return _series_frame(study_ids), root, study_ids


def test_extraction_matches_the_committed_golden_output(tmp_path: Path):
    """Pins the pre-refactor pipeline byte for byte.

    Ordering, sampling, laterality, framing, normalization, pooling and the
    flag block all feed this array. Nothing in this refactor may move it.
    """
    series_df, root, study_ids = _fixture(tmp_path)

    vectors = build_study_vectors(
        series_df, root, study_ids, StubEncoder(), (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)
    )

    golden = np.load(GOLDEN)
    assert vectors.shape == golden.shape
    np.testing.assert_array_equal(vectors, golden)


def test_the_default_vector_is_the_frozen_388_wide_contract(tmp_path: Path):
    series_df, root, study_ids = _fixture(tmp_path)

    vectors = build_study_vectors(
        series_df, root, study_ids, StubEncoder(), (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)
    )

    assert vectors.shape == (2, EMBEDDING_DIM + len(PLANES) + 1)


def test_a_wider_kept_width_returns_the_whole_pooled_block(tmp_path: Path):
    series_df, root, study_ids = _fixture(tmp_path)

    vectors = build_study_vectors(
        series_df, root, study_ids, StubEncoder(), (0.0, 0.0, 0.0), (1.0, 1.0, 1.0),
        config=ExtractionConfig(kept_width=WIDE_EMBEDDING_DIM),
    )

    assert vectors.shape == (2, WIDE_EMBEDDING_DIM + len(PLANES) + 1)


def test_telemetry_counts_every_present_plane(tmp_path: Path):
    series_df, root, study_ids = _fixture(tmp_path)
    telemetry = ExtractionTelemetry()

    build_study_vectors(
        series_df, root, study_ids, StubEncoder(), (0.0, 0.0, 0.0), (1.0, 1.0, 1.0),
        telemetry=telemetry,
    )

    assert telemetry.planes_absent == 0
    assert len(telemetry.decoded_slice_counts) == len(study_ids) * len(PLANES)
    assert telemetry.studies_with_no_plane == 0


def test_two_passes_do_not_share_counters(tmp_path: Path):
    """Each pass owns its telemetry. The notebooks previously built sink
    dictionaries by inferring each counter's type from a template instance,
    which silently mixed two contracts when the template was wrong.
    """
    series_df, root, study_ids = _fixture(tmp_path)
    first, second = ExtractionTelemetry(), ExtractionTelemetry()

    args = (series_df, root, study_ids, StubEncoder(), (0.0, 0.0, 0.0), (1.0, 1.0, 1.0))
    build_study_vectors(*args, telemetry=first)
    build_study_vectors(*args, telemetry=second)

    assert first.decoded_slice_counts == second.decoded_slice_counts
    assert first.candidates_tried == second.candidates_tried


def test_a_kept_width_wider_than_the_encoder_is_rejected():
    with pytest.raises(ValueError, match="kept_width"):
        ExtractionConfig(encoder_width=EMBEDDING_DIM, kept_width=WIDE_EMBEDDING_DIM)


def test_a_non_positive_sample_size_is_rejected():
    with pytest.raises(ValueError, match="positive"):
        ExtractionConfig(sample_size=0)
