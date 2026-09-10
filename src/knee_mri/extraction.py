"""Study-level feature extraction, from a series directory to a study vector.

This is the pipeline the image baseline runs per study: select a validated
series per anatomical plane, retry the next candidate when one fails to
decode, sample the central band, resolve laterality across every series in
the study, frame and normalize each slice, encode, pool within a plane and
then across present planes.

It lived in notebook cells until this module existed -- defined three times,
in `05_image_baseline`, `06_maxpool_submission` and `07_weak_label_training`,
identical but with nothing enforcing that. Silent divergence between copies
that must agree has produced two defects in this project already, so the
pipeline now has one definition and unit tests.

Every counter here is aggregate: counts and rates, never a study or series
identifier.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, MutableSequence, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
import pydicom

from knee_mri.dataset import validated_plane_candidates
from knee_mri.laterality import SeriesLateralityEvidence, study_laterality
from knee_mri.series_audit import audit_series
from knee_mri.slice_sampling import SLICE_SAMPLE_SIZE, select_plane_sample
from knee_mri.study_features import (
    EMBEDDING_DIM,
    PLANES,
    WIDE_EMBEDDING_DIM,
    PlaneInput,
    build_study_features,
    mean_pool,
)

Encoder = Callable[..., object]
SlicePool = Callable[[np.ndarray], np.ndarray]


@dataclass(frozen=True)
class ExtractionConfig:
    """One experiment variant's extraction settings.

    Attributes:
        sample_size: Central-band slices attempted per plane.
        slice_pool: How a plane's slice embeddings collapse to one vector.
        encoder_width: Width the encoder returns.
        kept_width: Leading dimensions of the pooled block retained in the
            study vector. The baseline keeps the CLS half of a wide encoder.

    Raises:
        ValueError: If any value is non-positive, or `kept_width` exceeds
            `encoder_width` -- which would slice past the pooled block and
            silently pad the study vector with whatever followed it.
    """

    sample_size: int = SLICE_SAMPLE_SIZE
    slice_pool: SlicePool = mean_pool
    encoder_width: int = WIDE_EMBEDDING_DIM
    kept_width: int = EMBEDDING_DIM

    def __post_init__(self) -> None:
        if self.sample_size <= 0:
            raise ValueError("sample_size must be positive")
        if self.encoder_width <= 0 or self.kept_width <= 0:
            raise ValueError("encoder_width and kept_width must be positive")
        if self.kept_width > self.encoder_width:
            raise ValueError("kept_width must not exceed encoder_width")


@dataclass
class ExtractionTelemetry:
    """Aggregate counters for one extraction pass.

    A pass constructs its own instance. The notebooks previously derived a
    fresh sink from a template dict, inferring each counter's type from the
    template's value, which merges two passes' counters whenever the template
    is stale.
    """

    planes_absent: int = 0
    plane_retries: int = 0
    candidates_tried: int = 0
    decoded_slice_counts: list[int] = field(default_factory=list)
    laterality_unreliable_studies: int = 0
    studies_with_no_plane: int = 0
    header_read_failures: int = 0

    def summary(self) -> dict[str, float]:
        """Aggregate view for display and persistence."""
        counts = self.decoded_slice_counts
        return {
            "Planes absent": float(self.planes_absent),
            "Plane retries triggered": float(self.plane_retries),
            "Candidates tried": float(self.candidates_tried),
            "Decoded slices per plane (mean)": float(np.mean(counts)) if counts else 0.0,
            "Decoded slices per plane (min)": float(np.min(counts)) if counts else 0.0,
            "Studies with unreliable laterality": float(self.laterality_unreliable_studies),
            "Studies with no usable plane": float(self.studies_with_no_plane),
            "Header read failures": float(self.header_read_failures),
        }


def study_laterality_for(
    series_root: Path, study_id: str, telemetry: ExtractionTelemetry
) -> object:
    """Conservative laterality consensus over EVERY series in the study."""
    evidence = []
    study_dir = series_root / study_id
    if not study_dir.is_dir():
        return study_laterality([])
    for series_dir in sorted(p for p in study_dir.iterdir() if p.is_dir()):
        try:
            audit = audit_series(series_dir, decode_sample_size=1)
        except FileNotFoundError:
            continue
        telemetry.header_read_failures += audit.header_read_failures
        evidence.append(
            SeriesLateralityEvidence(
                tag=audit.laterality_tag,
                geometry=audit.laterality_from_geometry,
                cross_tag_conflict=audit.laterality_cross_tag_conflict,
            )
        )
    return study_laterality(evidence)


def build_study_vectors(
    series_df: pd.DataFrame,
    series_root: Path,
    study_ids: Iterable[str],
    encoder: Encoder,
    mean: Sequence[float],
    std: Sequence[float],
    config: ExtractionConfig | None = None,
    telemetry: ExtractionTelemetry | None = None,
    timings: MutableSequence[dict] | None = None,
    per_plane: MutableSequence[dict] | None = None,
) -> np.ndarray:
    """Assemble one study vector per study id.

    Args:
        series_df: A `train_series.csv`/`test_series.csv`-shaped frame.
        series_root: Directory holding `<study>/<series>/` DICOM directories.
        study_ids: Studies to extract, in output row order.
        encoder: Frozen callable mapping `(N, 3, 336, 336)` to
            `(N, config.encoder_width)`.
        mean: Channel means from the attached processor's configuration.
        std: Channel standard deviations from the same configuration.
        config: Extraction settings. Defaults to the reported baseline's.
        telemetry: Counters to accumulate into. A fresh instance is used and
            discarded when omitted.
        timings: When given, appended one `{"slices", "seconds"}` per study.
        per_plane: When given, appended each study's per-plane embeddings.

    Returns:
        A `(len(study_ids), kept_width + len(PLANES) + 1)` array.
    """
    config = ExtractionConfig() if config is None else config
    telemetry = ExtractionTelemetry() if telemetry is None else telemetry

    vectors = []
    for study_id in study_ids:
        study_start = time.perf_counter()
        study_dir = series_root / study_id
        # Total .dcm files is the real I/O surface: ordering validation reads
        # every header of every candidate series, not only the sampled slices.
        study_slices = len(list(study_dir.rglob("*.dcm"))) if study_dir.is_dir() else 0
        planes = {}
        for plane in PLANES:
            candidates = validated_plane_candidates(series_df, series_root, study_id, plane)
            telemetry.candidates_tried += len(candidates)
            outcome = select_plane_sample(
                [paths for _, paths in candidates], sample_size=config.sample_size
            )
            if outcome.absent or outcome.sample is None:
                telemetry.planes_absent += 1
                continue
            if outcome.candidates_tried > 1:
                telemetry.plane_retries += 1
            telemetry.decoded_slice_counts.append(outcome.sample.decoded)
            winning_paths = candidates[outcome.candidates_tried - 1][1]
            header = pydicom.dcmread(winning_paths[0], stop_before_pixels=True)
            planes[plane] = PlaneInput(
                images=outcome.sample.images,
                image_orientation_patient=[float(v) for v in header.ImageOrientationPatient],
                pixel_spacing=[float(v) for v in header.PixelSpacing],
            )

        features = build_study_features(
            planes,
            study_laterality_for(series_root, study_id, telemetry),
            encoder,
            mean,
            std,
            embedding_dim=config.encoder_width,
            slice_pool=config.slice_pool,
        )
        if not features.laterality_reliable:
            telemetry.laterality_unreliable_studies += 1
        if not features.has_any_plane:
            telemetry.studies_with_no_plane += 1
        if timings is not None:
            timings.append(
                {"slices": study_slices, "seconds": time.perf_counter() - study_start}
            )
        if per_plane is not None:
            per_plane.append(features.plane_embeddings)
        vectors.append(
            np.concatenate(
                [
                    features.vector[: config.kept_width],
                    features.vector[config.encoder_width :],
                ]
            )
        )
    return np.vstack(vectors)
