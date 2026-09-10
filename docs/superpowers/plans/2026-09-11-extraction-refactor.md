# Extraction Refactor Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move the triplicated study-feature extraction pipeline out of notebooks into tested `src/` code, and split `series_audit.py`'s four responsibilities — without changing any measured result.

**Architecture:** Two new modules absorb notebook duplication (`extraction.py`, `encoder.py`); `series_audit.py` splits four ways with two halves folded into existing modules. Behaviour is pinned before anything moves by a golden-file characterization test, and finally verified by one authorized Kaggle run of `05_image_baseline.ipynb`.

**Tech Stack:** Python 3.12, numpy, pandas, pydicom, torch, scikit-learn, pytest, ruff, `uv`.

**Spec:** `docs/superpowers/specs/2026-09-11-extraction-refactor-design.md`

## Global Constraints

- Work on shared `main`. **The project forbids worktrees** unless the user asks.
- `uv run ruff check .` and `uv run pytest -q` must both pass before **every** commit. Never commit a red gate.
- **No behaviour changes.** No model, hyper-parameter, decision rule, threshold, or recorded number may change. A suspected defect found mid-move is recorded in `docs/collaboration/active_task.md`, not fixed.
- **No submission.** No `scripts/submit_kaggle.sh`. Two submissions exist under prior authorization; no further one is authorized.
- Kernel runs, dataset publishes: **only** the single verification run in Task 6, which the user has authorized.
- Narrow exception types only — never bare `except Exception`.
- Notebooks stay output-free: empty `outputs`, `execution_count: null`.
- Notebook prose must not name internal review process, round numbers, file paths under `src/`, or the words in `INTERNAL_WORKFLOW_PHRASES` in `tests/test_notebooks.py`.
- Commit messages end with:
  `Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>`

### Deviation from the spec, already decided

The spec places `WIDE_EMBEDDING_DIM` in `encoder.py`. **It goes in `study_features.py` instead**, beside `EMBEDDING_DIM`, because Task 1 needs it and Task 3 creates `encoder.py`. `encoder.py` imports it. Same constant, same value, no behaviour change.

---

### Task 1: `extraction.py` with a golden characterization test

Transcribe the notebook function into `src/`, pin its exact output to a committed golden array. Notebooks are **not** touched, so this commit provably changes no behaviour.

**Files:**
- Create: `src/knee_mri/extraction.py`
- Modify: `src/knee_mri/study_features.py` (add `WIDE_EMBEDDING_DIM`)
- Create: `tests/test_extraction.py`
- Create: `tests/fixtures/extraction_golden.npy` (generated, committed)

**Interfaces:**
- Consumes: `dataset.validated_plane_candidates`, `slice_sampling.select_plane_sample`, `study_features.build_study_features`, `laterality.study_laterality`, `series_audit.audit_series`.
- Produces: `ExtractionConfig`, `ExtractionTelemetry`, `build_study_vectors(...) -> np.ndarray`, `study_features.WIDE_EMBEDDING_DIM`.

- [ ] **Step 1: Add the wide-embedding constant**

In `src/knee_mri/study_features.py`, immediately after `EMBEDDING_DIM = 384`:

```python
# The encoder used by the image baseline returns the CLS token and the mean of
# the patch tokens side by side, from one forward pass. Kept beside
# EMBEDDING_DIM because it is derived from it; `encoder.py` imports it rather
# than redefining the relationship.
WIDE_EMBEDDING_DIM = 2 * EMBEDDING_DIM
```

- [ ] **Step 2: Write the failing characterization test**

Create `tests/test_extraction.py`. Note the fixture writes **varying** pixels per slice: `tests/test_dataset.py`'s helper writes a constant-valued slice, which `intensity.normalize_slice` rejects with `InsufficientVariationError`, silently making every plane absent.

```python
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
```

- [ ] **Step 3: Run the test and confirm it fails for the right reason**

Run: `uv run pytest -q tests/test_extraction.py 2>&1 | tail -5`
Expected: collection error — `ModuleNotFoundError: No module named 'knee_mri.extraction'`. Any other failure means a fixture bug; fix that first.

- [ ] **Step 4: Create `src/knee_mri/extraction.py`**

Transcribe the notebook logic faithfully. The only changes are that notebook globals (`encode_batch`, `IMAGE_MEAN`, `IMAGE_STD`, `telemetry`) become parameters, and `pydicom` moves to a normal top-level import.

```python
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
```

- [ ] **Step 5: Generate and commit the golden array**

Run exactly this, once. It writes the golden from the code just transcribed.

```bash
mkdir -p tests/fixtures
uv run python -c "
import sys, tempfile, numpy as np
from pathlib import Path
sys.path.insert(0, 'tests')
import test_extraction as t
with tempfile.TemporaryDirectory() as d:
    series_df, root, study_ids = t._fixture(Path(d))
    v = t.build_study_vectors(series_df, root, study_ids, t.StubEncoder(), (0.,0.,0.), (1.,1.,1.))
np.save('tests/fixtures/extraction_golden.npy', v)
print('golden shape', v.shape, 'checksum', float(v.sum()))
"
```

Expected: prints `golden shape (2, 388)` and a finite checksum. **If the shape is not `(2, 388)`, stop** — a plane went absent and the fixture is wrong, so the golden would pin broken behaviour.

- [ ] **Step 6: Run the full suite**

Run: `uv run ruff check . && uv run pytest -q 2>&1 | tail -2`
Expected: `All checks passed!` and `516 passed` (509 existing + 7 new).

- [ ] **Step 7: Commit**

```bash
git add src/knee_mri/extraction.py src/knee_mri/study_features.py tests/test_extraction.py tests/fixtures/extraction_golden.npy
git commit -m "$(cat <<'MSG'
Bring study-feature extraction under test

The pipeline was defined three times in notebooks at 78/77/77 lines,
outside src/ and outside unit test coverage, with nothing enforcing that
the copies agree. Silent divergence between artifacts that must agree
produced two defects in this project already.

Transcribed faithfully: only notebook globals becoming parameters and
pydicom moving to a top-level import. Notebooks are untouched by this
commit, so it cannot change behaviour.

A committed golden array pins the output exactly, so the moves in later
commits have something to violate. ExtractionTelemetry replaces the sink
dictionaries the notebooks derived from a template instance, which merge
two passes' counters whenever the template is stale.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>
MSG
)"
```

---

### Task 2: Notebooks call the shared extraction

Delete the three copies. This is where the duplication actually goes away.

**Files:**
- Modify: `notebooks/05_image_baseline.ipynb`, `notebooks/06_maxpool_submission.ipynb`, `notebooks/07_weak_label_training.ipynb`
- Modify: `tests/test_notebooks.py`

**Interfaces:**
- Consumes: `extraction.build_study_vectors`, `ExtractionConfig`, `ExtractionTelemetry` (Task 1).
- Produces: notebooks with no local `build_features_for`.

- [ ] **Step 1: Write the failing guard test**

Append to `tests/test_notebooks.py`:

```python
def test_no_notebook_defines_its_own_extraction_pipeline() -> None:
    """One definition, in src/, under test. Three notebook copies were
    identical with nothing enforcing it, which is how two earlier defects
    reached a kernel.
    """
    for path in NOTEBOOK_PATHS:
        code = _code_source(_load_json(path))
        assert "def build_features_for" not in code, path


def test_image_notebooks_share_the_extraction_module() -> None:
    for path in (
        "notebooks/05_image_baseline.ipynb",
        "notebooks/06_maxpool_submission.ipynb",
        "notebooks/07_weak_label_training.ipynb",
    ):
        code = _code_source(_load_json(path))
        assert "build_study_vectors(" in code, path
        assert "ExtractionTelemetry(" in code, path
```

- [ ] **Step 2: Run it and confirm it fails**

Run: `uv run pytest -q tests/test_notebooks.py -k extraction_pipeline 2>&1 | tail -3`
Expected: FAIL — `assert 'def build_features_for' not in code`.

- [ ] **Step 3: Rewrite each notebook's extraction cell**

In each of the three notebooks, replace the whole cell defining `_study_laterality` and `build_features_for` with configuration and calls. The cell in `05_image_baseline.ipynb` becomes:

```python
train_df = pd.read_csv(DATA_DIR / "train.csv")
test_df = pd.read_csv(DATA_DIR / "test.csv")
sample_df = pd.read_csv(DATA_DIR / "sample_submission.csv")
train_series_df = pd.read_csv(DATA_DIR / "train_series.csv")
test_series_df = pd.read_csv(DATA_DIR / "test_series.csv")

labeled_studies, _ = split_labeled_studies(train_df)
labeled_studies = labeled_studies.reset_index(drop=True)

# The reported baseline's settings. Each variant below differs from this by
# one field, so a variant cannot pick up an unintended second change.
BASELINE_CONFIG = ExtractionConfig()

telemetry = ExtractionTelemetry()
labeled_timings = []
labeled_plane_embeddings = []
extraction_start = time.perf_counter()
train_features = pd.DataFrame(
    build_study_vectors(
        train_series_df,
        DATA_DIR / "train_series",
        labeled_studies["StudyInstanceUID"],
        encode_batch,
        IMAGE_MEAN,
        IMAGE_STD,
        config=BASELINE_CONFIG,
        telemetry=telemetry,
        timings=labeled_timings,
        per_plane=labeled_plane_embeddings,
    )
)
train_extraction_seconds = time.perf_counter() - extraction_start
```

Update the import cell in each notebook: drop `SLICE_SAMPLE_SIZE`/`select_plane_sample`/`validated_plane_candidates`/`audit_series`/`SeriesLateralityEvidence`/`study_laterality`/`PlaneInput`/`build_study_features`/`mean_pool` if now unused, and add:

```python
from knee_mri.extraction import ExtractionConfig, ExtractionTelemetry, build_study_vectors
```

`ruff` reports anything left unused; remove exactly what it names.

- [ ] **Step 4: Replace every remaining call site**

Each later call passing `sample_size=`, `slice_pool=`, `pooled_width=` or `sink=` becomes a `config=` plus `telemetry=`. Apply these substitutions:

| Notebook | Old call | New arguments |
|---|---|---|
| 05 (E1 density) | `sample_size=DENSE_SAMPLE_SIZE, sink=dense_telemetry` | `config=ExtractionConfig(sample_size=DENSE_SAMPLE_SIZE), telemetry=dense_telemetry` |
| 05 (E2/E3 pools) | `sample_size=DENSE_SAMPLE_SIZE, sink=pool_sink, slice_pool=pool` | `config=ExtractionConfig(sample_size=DENSE_SAMPLE_SIZE, slice_pool=pool), telemetry=pool_telemetry` |
| 05 (E4 mean-max) | `sample_size=DENSE_SAMPLE_SIZE, sink=meanmax_sink, slice_pool=mean_max_pool(EMBEDDING_DIM), pooled_width=WIDE_EMBEDDING_DIM` | `config=ExtractionConfig(sample_size=DENSE_SAMPLE_SIZE, slice_pool=mean_max_pool(EMBEDDING_DIM), kept_width=WIDE_EMBEDDING_DIM), telemetry=meanmax_telemetry` |
| 06 | `sample_size=SUBMISSION_SAMPLE_SIZE, slice_pool=SUBMISSION_POOL` | `config=ExtractionConfig(sample_size=SUBMISSION_SAMPLE_SIZE, slice_pool=SUBMISSION_POOL)` |
| 07 (weak set) | `sink=weak_sink` | `telemetry=weak_telemetry` |

Every `{key: (0 if not isinstance(v, list) else []) for key, v in telemetry.items()}` construction is deleted and replaced with `ExtractionTelemetry()`. Every `telemetry["x"]` read becomes `telemetry.x`; every `np.mean(telemetry["decoded_slice_counts"])` becomes `np.mean(telemetry.decoded_slice_counts)`.

- [ ] **Step 5: Verify notebook JSON and gates**

Run:
```bash
uv run python -c "
import json,glob,ast
for f in sorted(glob.glob('notebooks/0[5-7]*.ipynb')):
    nb=json.load(open(f))
    ast.parse('\n\n'.join(''.join(c['source']) for c in nb['cells'] if c['cell_type']=='code'))
    assert all(c.get('execution_count') is None and not c.get('outputs') for c in nb['cells'] if c['cell_type']=='code'), f
    print('ok', f)
"
uv run ruff check . && uv run pytest -q 2>&1 | tail -2
```
Expected: three `ok` lines, `All checks passed!`, `518 passed`.

- [ ] **Step 6: Commit**

```bash
git add notebooks tests/test_notebooks.py
git commit -m "$(cat <<'MSG'
Point the notebooks at the shared extraction module

Deletes three copies of the extraction pipeline and the sink
dictionaries built by inferring counter types from a template instance.
Each variant is now an ExtractionConfig differing from the baseline by
one field, so a variant cannot acquire an unintended second change --
which is exactly how widening the encoder silently redefined two
pre-registered comparisons.

Guards assert no notebook defines its own pipeline and that all three
image notebooks use the shared one.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>
MSG
)"
```

---

### Task 3: `encoder.py` and the bootstrap-identity guard

**Files:**
- Create: `src/knee_mri/encoder.py`
- Create: `tests/test_encoder.py`
- Modify: the three image notebooks
- Modify: `tests/test_notebooks.py`

**Interfaces:**
- Consumes: `study_features.WIDE_EMBEDDING_DIM` (Task 1).
- Produces: `find_dinov2_directory`, `require_supported_gpu`, `load_frozen_dinov2`, `make_encode_batch`.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_encoder.py`:

```python
from __future__ import annotations

import json
from pathlib import Path

import pytest
import torch

from knee_mri.encoder import (
    find_dinov2_directory,
    make_encode_batch,
    require_supported_gpu,
)
from knee_mri.study_features import EMBEDDING_DIM, WIDE_EMBEDDING_DIM


def _model_dir(root: Path, name: str, model_type: str) -> Path:
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "config.json").write_text(json.dumps({"model_type": model_type}))
    return directory


def test_the_dinov2_directory_is_found_by_model_type_not_by_name(tmp_path: Path):
    _model_dir(tmp_path, "some-other-model", "resnet")
    expected = _model_dir(tmp_path, "unrelated-name", "dinov2")

    assert find_dinov2_directory(tmp_path) == expected


def test_a_missing_dinov2_directory_raises_rather_than_returning_none(tmp_path: Path):
    _model_dir(tmp_path, "only-model", "resnet")

    with pytest.raises(RuntimeError, match="DINOv2"):
        find_dinov2_directory(tmp_path)


def test_an_unreadable_config_does_not_abort_the_search(tmp_path: Path):
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "config.json").write_text("{not json")
    expected = _model_dir(tmp_path, "good", "dinov2")

    assert find_dinov2_directory(tmp_path) == expected


def test_an_unsupported_gpu_is_rejected(monkeypatch):
    """The guard exists because Kaggle allocated a P100 (sm_60) against a
    PyTorch built for sm_70 and above, and the run died after the mount.
    """
    monkeypatch.setattr(torch.cuda, "get_device_capability", lambda index=0: (6, 0))
    monkeypatch.setattr(torch.cuda, "get_arch_list", lambda: ["sm_70", "sm_75"])

    with pytest.raises(RuntimeError, match="compute capability"):
        require_supported_gpu()


def test_a_supported_gpu_returns_its_capability(monkeypatch):
    monkeypatch.setattr(torch.cuda, "get_device_capability", lambda index=0: (7, 5))
    monkeypatch.setattr(torch.cuda, "get_arch_list", lambda: ["sm_70", "sm_75"])

    assert require_supported_gpu() == (7, 5)


class _StubModel:
    """Returns a last_hidden_state with a known CLS row and known patches."""

    def __call__(self, pixel_values, interpolate_pos_encoding=False):
        batch = pixel_values.shape[0]
        cls = torch.full((batch, 1, EMBEDDING_DIM), 3.0)
        patches = torch.full((batch, 4, EMBEDDING_DIM), 5.0)

        class Output:
            last_hidden_state = torch.cat([cls, patches], dim=1)

        return Output()


def test_encode_batch_returns_the_cls_token_and_the_patch_mean_side_by_side():
    """Both representations from ONE forward pass, so a variant using the
    patch half differs from the baseline only in the representation.
    """
    encode = make_encode_batch(_StubModel(), torch.device("cpu"))

    encoded = encode(torch.zeros(2, 3, 336, 336))

    assert encoded.shape == (2, WIDE_EMBEDDING_DIM)
    assert torch.allclose(encoded[:, :EMBEDDING_DIM], torch.full((2, EMBEDDING_DIM), 3.0))
    assert torch.allclose(encoded[:, EMBEDDING_DIM:], torch.full((2, EMBEDDING_DIM), 5.0))


def test_encode_batch_detaches_and_returns_cpu_tensors():
    encode = make_encode_batch(_StubModel(), torch.device("cpu"))

    encoded = encode(torch.zeros(1, 3, 336, 336))

    assert encoded.requires_grad is False
    assert encoded.device.type == "cpu"
```

- [ ] **Step 2: Run and confirm failure**

Run: `uv run pytest -q tests/test_encoder.py 2>&1 | tail -3`
Expected: `ModuleNotFoundError: No module named 'knee_mri.encoder'`.

- [ ] **Step 3: Create `src/knee_mri/encoder.py`**

```python
"""Loading the frozen DINOv2 encoder and turning it into a batch callable.

`transformers` is imported inside `load_frozen_dinov2` rather than at module
scope: it is a test-time dependency here and a Kaggle-runtime one, and this
module's other functions are useful -- and tested -- without it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import torch

from knee_mri.study_features import EMBEDDING_DIM, WIDE_EMBEDDING_DIM

__all__ = [
    "EMBEDDING_DIM",
    "WIDE_EMBEDDING_DIM",
    "find_dinov2_directory",
    "load_frozen_dinov2",
    "make_encode_batch",
    "require_supported_gpu",
]


def find_dinov2_directory(root: Path) -> Path:
    """Locate an attached DINOv2 model by its config, not by its path.

    Args:
        root: Directory to search recursively.

    Returns:
        The directory holding a `config.json` with `model_type == "dinov2"`.

    Raises:
        RuntimeError: If no such directory exists under `root`.
    """
    for config_path in sorted(Path(root).rglob("config.json")):
        try:
            config = json.loads(config_path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if config.get("model_type") == "dinov2":
            return config_path.parent
    raise RuntimeError("Could not find an attached DINOv2 model source.")


def require_supported_gpu() -> tuple[int, int]:
    """Fail fast when the allocated GPU is unusable by the installed PyTorch.

    Returns:
        The allocated device's `(major, minor)` compute capability.

    Raises:
        RuntimeError: If that capability is absent from PyTorch's arch list.
            Kaggle allocates the accelerator, and a run that proceeds here
            fails much later, after the dataset mount and part-way through
            extraction.
    """
    major, minor = torch.cuda.get_device_capability(0)
    if f"sm_{major}{minor}" not in torch.cuda.get_arch_list():
        raise RuntimeError(
            f"Allocated GPU compute capability sm_{major}{minor} is "
            "unsupported by the installed PyTorch."
        )
    return major, minor


def load_frozen_dinov2(directory: Path, device: torch.device) -> torch.nn.Module:
    """Load DINOv2 from a local directory with every parameter frozen.

    Args:
        directory: A local model directory, from `find_dinov2_directory`.
        device: Device to place the model on.

    Returns:
        The model in eval mode with `requires_grad_(False)` everywhere.
    """
    from transformers import AutoModel

    model = AutoModel.from_pretrained(str(directory), local_files_only=True)
    model = model.to(device).eval()
    for parameter in model.parameters():
        parameter.requires_grad_(False)
    return model


def make_encode_batch(
    model: object, device: torch.device
) -> Callable[[torch.Tensor], torch.Tensor]:
    """Build the batch encoder used by feature extraction.

    The returned callable emits the CLS token and the mean of the patch
    tokens concatenated, from a **single** forward pass. Computing both
    together is what guarantees a variant using one half differs from the
    baseline only in the representation and in nothing upstream of it.

    Args:
        model: A loaded DINOv2 model, or any callable with its output shape.
        device: Device the batch is moved to before the forward pass.

    Returns:
        A callable mapping `(N, 3, 336, 336)` to `(N, WIDE_EMBEDDING_DIM)`
        on the CPU, detached.
    """

    def encode_batch(batch: torch.Tensor) -> torch.Tensor:
        with torch.no_grad():
            outputs = model(
                pixel_values=batch.to(device), interpolate_pos_encoding=True
            )
        hidden = outputs.last_hidden_state
        cls_token = hidden[:, 0, :]
        patch_mean = hidden[:, 1:, :].mean(dim=1)
        return torch.cat([cls_token, patch_mean], dim=1).detach().cpu()

    return encode_batch
```

- [ ] **Step 4: Run the encoder tests**

Run: `uv run pytest -q tests/test_encoder.py 2>&1 | tail -2`
Expected: `7 passed`.

- [ ] **Step 5: Rewrite each notebook's encoder cell**

Replace the body of the encoder cell in all three notebooks with:

```python
if not torch.cuda.is_available():
    raise RuntimeError("Expected a GPU-enabled kernel for the image baseline.")

DEVICE = torch.device("cuda")
CUDA_MAJOR, CUDA_MINOR = require_supported_gpu()
dinov2 = load_frozen_dinov2(find_dinov2_directory(Path("/kaggle/input")), DEVICE)
encode_batch = make_encode_batch(dinov2, DEVICE)
```

Keep each notebook's existing smoke-test and environment-summary lines that follow, adjusting `cuda_major`/`cuda_minor` references to `CUDA_MAJOR`/`CUDA_MINOR`. Add to the import cell:

```python
from knee_mri.encoder import (
    find_dinov2_directory,
    load_frozen_dinov2,
    make_encode_batch,
    require_supported_gpu,
)
```

and delete the now-unused `from transformers import AutoModel`.

- [ ] **Step 6: Add the bootstrap-identity guard**

Append to `tests/test_notebooks.py`:

```python
def test_the_three_image_notebooks_share_one_bootstrap_cell() -> None:
    """The wheel-verify-and-install cell cannot move into src/ -- it is what
    makes src/ importable. It therefore stays duplicated, and this converts
    silent drift between the copies into a failing gate.
    """
    bootstraps = {}
    for path in (
        "notebooks/05_image_baseline.ipynb",
        "notebooks/06_maxpool_submission.ipynb",
        "notebooks/07_weak_label_training.ipynb",
    ):
        notebook = _load_json(path)
        cell = next(
            "".join(c["source"])
            for c in notebook["cells"]
            if c["cell_type"] == "code" and "IS_KAGGLE" in "".join(c["source"])
        )
        bootstraps[path] = cell

    reference = bootstraps["notebooks/05_image_baseline.ipynb"]
    for path, cell in bootstraps.items():
        assert cell == reference, f"{path} bootstrap has drifted from notebook 05's"
```

- [ ] **Step 7: Gates and commit**

Run: `uv run ruff check . && uv run pytest -q 2>&1 | tail -2`
Expected: `All checks passed!`, `526 passed` (518 + 7 encoder + 1 bootstrap guard).

```bash
git add src/knee_mri/encoder.py tests/test_encoder.py tests/test_notebooks.py notebooks
git commit -m "$(cat <<'MSG'
Move the frozen encoder into tested code

The load, the GPU capability guard and the CLS-plus-patch-mean batch
callable were duplicated across three notebooks at 69 lines each and
covered by no unit test. The capability guard in particular earned its
place by catching a Tesla P100 allocation against a PyTorch built for
sm_70 and above; it is now tested rather than trusted.

transformers is imported inside the loader so the module's other
functions import and test without it.

The wheel-install bootstrap stays duplicated -- it is what makes src/
importable, so it cannot be imported from src/ -- and a guard now
asserts the three copies are byte-identical.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>
MSG
)"
```

---

### Task 4: Split `series_audit.py`

**Files:**
- Create: `src/knee_mri/geometry.py`, `src/knee_mri/ordering.py`
- Modify: `src/knee_mri/series_audit.py`, `laterality.py`, `dataset.py`, and every importer
- Create: `tests/test_geometry.py`, `tests/test_ordering.py`
- Modify: `tests/test_series_audit.py`, `tests/test_laterality.py`, `tests/test_dataset.py`

**Interfaces:**
- Produces: `geometry.{PatientLRAxisMetrics, slice_normal, patient_lr_axis_metrics, slice_position, order_agreement, central_band_indices}`; `ordering.{OrderingValidation, validate_and_order_series}`; `laterality.{laterality_from_geometry, GroupLateralityAgreement, aggregate_group_laterality}`; `dataset.{fluid_fat_suppression_agreement, plane_series_counts}`.

- [ ] **Step 1: Record the assertion baseline**

```bash
mkdir -p /tmp/refactor
uv run python -c "
import ast, pathlib
src = pathlib.Path('tests/test_series_audit.py').read_text()
lines = src.splitlines()
out = []
for node in ast.walk(ast.parse(src)):
    if isinstance(node, ast.Assert):
        out.append(ast.unparse(node.test))
pathlib.Path('/tmp/refactor/assertions_before.txt').write_text('\n'.join(sorted(out)))
print('assertions recorded:', len(out))
"
```
Expected: a count printed (roughly 200+). This file is the reference for Step 6.

- [ ] **Step 2: Create `geometry.py` and `ordering.py`**

**These steps deliberately enumerate symbol names rather than reproduce ~700
lines of function bodies.** Retyping them into this plan would introduce
exactly the transcription risk the task exists to avoid; the bodies must be
moved verbatim, by cut and paste, and the proof that nothing changed is Step 7's
assertion diff plus Task 6's Kaggle run. If a body needs editing to make the
move work, stop — that is a behaviour change and out of scope.

Move, without editing bodies:

- Into `src/knee_mri/geometry.py`: `PatientLRAxisMetrics`, `slice_normal`, `patient_lr_axis_metrics`, `slice_position`, `order_agreement`, `central_band_indices`.
- Into `src/knee_mri/ordering.py`: `OrderingValidation`, `_finite_floats`, `_validated_geometry_order`, `_validated_instance_number_order`, `_validated_pixel_spacing`, `_validate_and_order`, `_require_tolerance_in_range`, `validate_and_order_series`. It imports `slice_normal`, `slice_position`, `order_agreement` from `geometry`.

Give each module a docstring stating its single responsibility, and an `__all__` listing its public names.

- [ ] **Step 3: Fold the two halves into existing modules**

- Move `laterality_from_geometry`, `GroupLateralityAgreement`, `aggregate_group_laterality`, `_normalize_laterality`, `_slice_laterality_values`, `_slice_laterality_tag`, `_slice_laterality_cross_tag_conflict` into `src/knee_mri/laterality.py`; it imports `patient_lr_axis_metrics` from `geometry`.
- Move `fluid_fat_suppression_agreement` and `plane_series_counts` into `src/knee_mri/dataset.py`.

`series_audit.py` keeps `SeriesAudit`, `audit_series`, `series_transfer_syntax`, importing what it needs from the new modules.

- [ ] **Step 4: Update every importer**

Find them, then fix each:

```bash
grep -rn "from knee_mri.series_audit import\|from knee_mri import series_audit" src tests notebooks | cat
```

Re-exports are **not** added — the user chose a clean API. Every listed site imports from the new home.

- [ ] **Step 5: Split the test files**

Move each test function to the file matching its module, unchanged apart from imports:
`test_geometry.py` (slice_normal, patient_lr_axis_metrics, slice_position, order_agreement, central_band_indices), `test_ordering.py` (validate_and_order_series and the `_validated_*` behaviours), `tests/test_laterality.py` (geometry-laterality and group-agreement tests), `tests/test_dataset.py` (fluid/fat and plane-count tests). `tests/test_series_audit.py` retains `audit_series` and transfer-syntax tests.

- [ ] **Step 6: Add the import-surface test**

Spec section 4.3: with re-exports deliberately not retained, an omitted
name must fail locally rather than surface as an `ImportError` inside a
kernel. Create `tests/test_module_surfaces.py`:

```python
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
```

- [ ] **Step 7: Prove no assertion was lost**

```bash
uv run python -c "
import ast, pathlib
out = []
for name in ('test_series_audit','test_geometry','test_ordering','test_laterality','test_dataset'):
    p = pathlib.Path(f'tests/{name}.py')
    for node in ast.walk(ast.parse(p.read_text())):
        if isinstance(node, ast.Assert):
            out.append(ast.unparse(node.test))
pathlib.Path('/tmp/refactor/assertions_after.txt').write_text('\n'.join(sorted(out)))
"
diff <(sort /tmp/refactor/assertions_before.txt) <(comm -12 <(sort /tmp/refactor/assertions_before.txt) <(sort /tmp/refactor/assertions_after.txt))
```
Expected: **empty diff** — every assertion present before is still present. A non-empty diff names a dropped test; restore it before continuing.

- [ ] **Step 8: Gates and commit**

Run: `uv run ruff check . && uv run pytest -q 2>&1 | tail -2`
Expected: `All checks passed!`, `530 passed` (526 + 4 parametrized surface
cases). The moved tests do not change the total, because they moved rather
than changed — that is the point of Step 7.

```bash
git add src tests
git commit -m "$(cat <<'MSG'
Split series_audit into its four responsibilities

1039 lines held coordinate geometry, DICOM laterality resolution,
ordering validation, and summaries over the series CSV. Laterality was
additionally split across this module and laterality.py, so deciding how
laterality is resolved meant reading both.

Geometry and ordering become their own modules; the laterality half
joins laterality.py, ending that split rather than deepening it; the two
frame summaries join dataset.py, which already owns frame-shaped
helpers. series_audit.py keeps only what audits a series directory.

Bodies are unedited and no re-exports are added. Every assertion present
before the split was verified present after it, so a dropped test would
have shown as a diff rather than as a smaller total.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>
MSG
)"
```

---

### Task 5: README badge

**Files:**
- Modify: `README.md`

- [ ] **Step 1: Replace the hard-coded count**

`README.md` line 7 currently reads:

```html
  <img alt="Tests" src="https://img.shields.io/badge/tests-509%20passing-brightgreen">
```

Replace with:

```html
  <img alt="Tests" src="https://img.shields.io/badge/tests-passing-brightgreen">
```

- [ ] **Step 2: Confirm no count remains**

Run: `grep -n "passing" README.md`
Expected: one line, with no digits before `passing`.

- [ ] **Step 3: Commit**

```bash
git add README.md
git commit -m "$(cat <<'MSG'
Drop the hard-coded test count from the README badge

The count was stale within one commit of every change that added a test,
and a badge that is reliably wrong is worse than one that reports only
the state it can keep accurate.

Co-Authored-By: Claude Opus 5 (1M context) <noreply@anthropic.com>
MSG
)"
```

---

### Task 6: Kaggle verification — the only authorized run

**Stop and confirm with the user before starting this task.** It publishes a dataset version and runs a kernel. Tasks 1-5 must be committed and green first.

- [ ] **Step 1: Publish the code dataset**

```bash
bash scripts/publish_code_dataset.sh version "Extraction refactor"
until [ "$(uv run kaggle datasets status tuannm3812/rsna-knee-mri-src 2>&1 | tail -1)" = "ready" ]; do sleep 15; done
echo ready
```

- [ ] **Step 2: Push and run notebook 05**

```bash
bash scripts/push_kaggle_kernel.sh image-baseline
```
Then poll until the status is `COMPLETE` or `ERROR`:
```bash
uv run kaggle kernels status tuannm3812/rsna-knee-frozen-image-baseline
```

- [ ] **Step 3: Compare the summary against the record, by script**

```bash
D=$(mktemp -d)
uv run kaggle kernels output tuannm3812/rsna-knee-frozen-image-baseline -p "$D"
uv run python - "$D" <<'PY'
import json, sys
d = json.load(open(f"{sys.argv[1]}/image_baseline_summary.json"))
expected = {
    "V0 shared mean (incumbent)": 0.6345688959,
    "V1 plane concatenation": 0.6301396031,
    "V2 per-plane heads": 0.6635347472,
    "V3 patch-token pooling": 0.6074488303,
}
bad = []
if d["pooled_scores"]["Value"]["Pooled OOF macro AUC"] != 0.6345688959:
    bad.append("V0 baseline")
for name, value in expected.items():
    if d["aggregation_variants"]["Macro AUC"][name] != value:
        bad.append(name)
for name, value in {"E1 fifteen slices": 0.6321077573}.items():
    if d["sampling_density"]["Macro AUC"][name] != value:
        bad.append(name)
for name, value in {"E2 max over slices": 0.6507039913, "E3 mean of top 3": 0.6430612307}.items():
    if d["selective_pooling"]["Macro AUC"][name] != value:
        bad.append(name)
if d["fold_identity"]["Value"]["Fold assignment signature"] != \
   "f8c576c81c68fc89582ccdf9cd1eeb6087e60485cebc92165ef6b527475454b0":
    bad.append("fold signature")
print("DIVERGED:", bad) if bad else print("VERIFIED: every recorded value reproduced exactly")
PY
```
Expected: `VERIFIED: every recorded value reproduced exactly`.

- [ ] **Step 4: If anything diverged**

Do **not** update any document to match the run. Revert the refactor commits, report which value moved, and investigate from the golden test. The documents are the record; the code is what would be wrong.

- [ ] **Step 5: Record the outcome**

Append a numbered round to `docs/collaboration/active_task.md` stating the kernel version, the verified values, and that no result changed. Commit.

---

## Notes for the implementer

- **Never regenerate `tests/fixtures/extraction_golden.npy`.** It is generated once in Task 1 and is the only local evidence the moves preserved behaviour. Regenerating it after a change makes any test pass and destroys the proof.
- `docs/5_submissions.md`, `docs/7_image_baseline_insights.md`, and `docs/4_experiments.md` are the record of measured results. This work does not touch them except for Task 6 Step 5.
- If a defect is discovered mid-move, record it in `docs/collaboration/active_task.md` and leave the behaviour alone. Fixing it would invalidate the golden test and the verification run at once.
