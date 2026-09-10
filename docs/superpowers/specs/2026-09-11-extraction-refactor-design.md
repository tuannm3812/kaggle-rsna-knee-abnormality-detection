# Extraction Refactor — Design

**Date:** 2026-09-11
**Status:** approved by the user through the design conversation; implementation not started.
**Scope:** structural only. No measured result, model contract, or hyper-parameter changes.

## 1. Why

Phase 3B is complete and submitted. The score work is closed: nine
pre-registered comparisons, none resolved, and the weak-label experiment (W1)
returned `0.6056` against the baseline's `0.6346`. What remains is a codebase
that carries avoidable structural risk, and one untested lever
(representation) that would need a new notebook to explore.

Three measured problems motivate this work.

**The study-feature extraction pipeline exists three times, in notebooks, and
is not covered by unit tests.** `build_features_for` is defined in
`05_image_baseline.ipynb`, `06_maxpool_submission.ipynb` and
`07_weak_label_training.ipynb` at 78, 77 and 77 lines. The three copies are
currently identical apart from one blank line, with **nothing enforcing that**.
Every other component of the pipeline lives in `src/knee_mri/` under test; this
one — which orders slices, applies laterality, frames, normalises, encodes and
pools — is verified only by string-matching assertions in
`tests/test_notebooks.py`.

Silent divergence between artifacts that must agree is not a hypothetical
failure mode here. It has occurred twice: the V1/V2 feature-width defect and
the hand-rolled fold loop that carried its own scaler width. A fourth copy
would be created by any new experiment notebook.

**`series_audit.py` holds four unrelated responsibilities in 1039 lines** —
coordinate geometry, DICOM laterality resolution, ordering validation, and
cohort summaries over the series CSV. Laterality is additionally split across
this module and `laterality.py`, so a reader must consult both to know how
laterality is decided.

**344 lines of notebook code are byte-identical across three notebooks** — the
bootstrap cell (103 lines, x3) and the encoder cell (69 lines, x3).

## 2. Non-goals

- No change to any model, hyper-parameter, decision rule, or recorded result.
- No new experiment. Strategy B (representation-first work on the 4349
  unlabelled studies) is a **separate** project and gets its own spec after
  this one lands.
- No submission. The carried-forward boundary stands: two submissions have been
  made under explicit authorization and no further submission is authorized.
- `04_image_baseline_preflight.ipynb` is out of scope. It shares no duplicated
  cell with 05/06/07 and records a completed preflight audit; touching it would
  change a finished artifact for no benefit.
- No notebook generation or templating. The notebook under `notebooks/` remains
  the single source of truth, per the project standard.

## 3. Target structure

### 3.1 `series_audit.py` splits four ways

| Destination | Moved contents | Boundary |
|---|---|---|
| `geometry.py` (new) | `PatientLRAxisMetrics`, `slice_normal`, `patient_lr_axis_metrics`, `slice_position`, `order_agreement`, `central_band_indices` | Pure arithmetic over direction cosines and positions. No I/O, no `pydicom` objects |
| `ordering.py` (new) | `OrderingValidation`, `validate_and_order_series`, `_finite_floats`, `_validated_geometry_order`, `_validated_instance_number_order`, `_validated_pixel_spacing`, `_validate_and_order`, `_require_tolerance_in_range` | One question: can this series be placed in anatomical order, and by which route |
| `laterality.py` (existing) | `laterality_from_geometry`, `GroupLateralityAgreement`, `aggregate_group_laterality`, `_normalize_laterality`, `_slice_laterality_values`, `_slice_laterality_tag`, `_slice_laterality_cross_tag_conflict` | Ends the two-module split rather than deepening it |
| `dataset.py` (existing) | `fluid_fat_suppression_agreement`, `plane_series_counts` | These summarise the series **CSV**; `dataset.py` already owns frame-shaped helpers |

`series_audit.py` retains `SeriesAudit`, `audit_series` and
`series_transfer_syntax` — what actually audits a series directory.

### 3.2 `extraction.py` (new)

Absorbs the triplicated notebook function.

```
@dataclass(frozen=True)
class ExtractionConfig:
    sample_size: int = SLICE_SAMPLE_SIZE      # 5
    slice_pool: SlicePool = mean_pool
    encoder_width: int = WIDE_EMBEDDING_DIM   # what the encoder returns, 768
    kept_width: int = EMBEDDING_DIM           # leading pooled dims retained, 384
```

`WIDE_EMBEDDING_DIM` moves from the notebooks to `encoder.py`, so
`extraction.py` imports from `encoder.py`. The dependency runs one way only —
`encoder.py` never imports `extraction.py` — and neither is imported by any
module listed in section 3.1.

`__post_init__` rejects `kept_width > encoder_width` and non-positive values.
The four configurations already measured (baseline, denser sampling, max
pooling, mean-and-max) become four `ExtractionConfig` values rather than four
argument threadings.

```
@dataclass
class ExtractionTelemetry:
    planes_absent: int = 0
    plane_retries: int = 0
    candidates_tried: int = 0
    decoded_slice_counts: list[int] = field(default_factory=list)
    laterality_unreliable_studies: int = 0
    studies_with_no_plane: int = 0
    header_read_failures: int = 0
```

This replaces the sink dictionaries the notebooks build with
`{key: (0 if not isinstance(v, list) else []) for key, v in telemetry.items()}`
— a construction that infers a counter's type from a template instance and
fails silently if the template is wrong. Each extraction pass constructs its
own instance, so a second pass cannot contaminate the first's counters by
omission.

```
def build_study_vectors(
    series_df, series_root, study_ids, encoder,
    config=ExtractionConfig(), telemetry=None,
    timings=None, per_plane=None,
) -> np.ndarray
```

Behaviour is exactly the current function's: per study, select validated
candidates per plane, retry the next candidate on failure, count absence,
read the winning series' orientation and spacing, assemble study features, and
return `[pooled block (kept_width) | presence flags (3) | laterality flag (1)]`.

### 3.3 `encoder.py` (new)

```
WIDE_EMBEDDING_DIM = 2 * EMBEDDING_DIM            # 768

def find_dinov2_directory(root: Path) -> Path
def require_supported_gpu() -> tuple[int, int]
def load_frozen_dinov2(directory: Path, device) -> torch.nn.Module
def make_encode_batch(model, device) -> Callable[[Tensor], Tensor]
```

`transformers` is imported **inside** `load_frozen_dinov2`, so importing the
module does not require it. `make_encode_batch` returns the CLS token and the
mean of the patch tokens concatenated, from a single forward pass — the
property that lets two representations differ only in the representation.

Testable locally without model weights: directory discovery against synthetic
`config.json` trees, the GPU guard by substituting the capability query, and
the CLS/patch concatenation against a stub module returning a known
`last_hidden_state`. Only the real weight load is untestable locally, and it is
unchanged by this work.

## 4. Safety proof

"All tests pass unchanged" is unavailable, because import paths move. Four
mechanisms replace it.

**4.1 Characterization tests, written before anything moves.** The first commit
copies `build_features_for` into `extraction.py` *verbatim* and pins its exact
output on synthetic multi-plane DICOM fixtures using a deterministic stub
encoder. This golden reference covers ordering, sampling, laterality, framing,
normalisation, pooling and the flag block — the code being refactored. The real
encoder is out of scope because it is not changing and its weights are a Kaggle
model mount.

**4.2 Assertion-preservation check.** Splitting a 1201-line test file risks
dropping a test silently. Every `assert` statement in `tests/test_series_audit.py`
is extracted before the split and after, normalised, sorted, and diffed. A lost
test appears as a diff rather than as a smaller total nobody inspects.

**4.3 Import-surface tests.** With re-exports deliberately not retained, each
new module asserts its public names, so an omission fails locally instead of
surfacing as an `ImportError` inside a kernel.

**4.4 Bootstrap-cell identity test.** The 103-line wheel-install cell must stay
duplicated: it is what makes `src/` importable, so it cannot itself be imported
from `src/`. A test asserts the three copies are byte-identical, converting
silent drift into a failing gate.

## 5. Sequencing

Five commits. `uv run ruff check .` and `uv run pytest -q` must pass before each.

1. `extraction.py` added verbatim, with golden characterization tests.
   Notebooks untouched, so this commit cannot change any behaviour.
2. Notebooks 05, 06 and 07 call `build_study_vectors`; the three copies are
   deleted; `ExtractionConfig` and `ExtractionTelemetry` replace the threaded
   arguments and sink dictionaries.
3. `encoder.py` added; notebooks call it; bootstrap-cell identity test added.
4. `series_audit.py` split per section 3.1; test files split correspondingly;
   assertion-preservation diff clean.
5. README test-count badge replaced with a form that does not drift.

## 6. Verification

Local gates prove the pipeline's shape is unchanged. They cannot prove the
recorded constants still reproduce, because those guards execute only on
Kaggle.

The user has authorized **one verification run of `05_image_baseline.ipynb`**
after the refactor lands. That run mechanically requires publishing a new
version of the `rsna-knee-mri-src` dataset first, since the kernel imports
`knee_mri` from it; the authorization is understood to cover that publish. It
does **not** cover any submission.

The run is a pass only if both of the following hold.

**The in-notebook guards fire clean.** These raise on their own and need no
interpretation: `EXPECTED_BASELINE_MACRO_AUC = 0.6345688959`, the E1/E2/E4
membership and width guards, and the fold-assignment signature
`f8c576c81c68fc89582ccdf9cd1eeb6087e60485cebc92165ef6b527475454b0`.

**The persisted summary matches the record exactly.** Only the baseline is
guarded in code; the variant scores are displayed, not asserted. So
`image_baseline_summary.json` is downloaded and compared field by field against
the values recorded in `docs/7_image_baseline_insights.md` — V0 `0.6345688959`,
V1 `0.6301396031`, V2 `0.6635347472`, V3 `0.6074488303`, E1 `0.6321077573`,
E2 `0.6507039913`, E3 `0.6430612307`, E4 `0.6349424811` — to full recorded
precision. This comparison is scripted, not read by eye.

Any divergence means the refactor changed behaviour. The response is to revert,
never to re-baseline the recorded numbers against the new run.

## 7. Risks

- **A pure-move refactor can still change behaviour** through import-time side
  effects or shadowed names. Mitigated by 4.1 and 4.3, and finally by section 6.
- **The characterization test pins current behaviour, including any bug it
  contains.** That is intended: this work must not change behaviour, so a
  faithful pin is correct even where the pinned behaviour is imperfect. Any
  suspected defect found during the move is recorded, not fixed here.
- **`docs/5_submissions.md` and the recorded results are untouched.** If the
  verification run diverges, the documents remain correct and the code is wrong.

## 8. What this does not establish

This refactor changes no result and improves no score. It removes a class of
silent-divergence risk, brings the extraction pipeline under test, and makes a
representation experiment cheap to add. It says nothing about whether such an
experiment would help.
