from dataclasses import replace

import numpy as np
import pytest

from orchestrator.perception.coordinate_transform import CoordinateTransform
from orchestrator.perception.som import (
    GroundingError,
    GroundedCandidate,
    SomSnapshot,
    annotate_snapshot,
    build_som_snapshot,
    locate_target,
)


def _transform():
    return CoordinateTransform(
        crop_origin=(-100, 50),
        crop_size=(400, 300),
        window_rect=(-100, 50, 300, 350),
        virtual_screen_rect=(-1920, 0, 1920, 1080),
    )


def _uia(name="Save", *, x=10, y=20, automation_id="save", control_type="Button"):
    return {
        "name": name,
        "control_type": control_type,
        "automation_id": automation_id,
        "visible": True,
        "enabled": True,
        "sensitive": False,
        "bounds": [-100 + x, 50 + y, -100 + x + 60, 50 + y + 30],
    }


def _snapshot(**kwargs):
    return build_som_snapshot(
        observation_id="obs-grounding-api",
        scope="123:456",
        transform=_transform(),
        **kwargs,
    )


def test_candidate_order_and_label_normalization_are_deterministic():
    first = _snapshot(
        uia_elements=[
            _uia("  Ｓａｖｅ   now ", x=100, automation_id="b"),
            _uia("Open", x=10, automation_id="a"),
        ],
        now=lambda: 123.0,
    )
    second = _snapshot(
        uia_elements=[
            _uia("Open", x=10, automation_id="a"),
            _uia("  Ｓａｖｅ   now ", x=100, automation_id="b"),
        ],
        now=lambda: 123.0,
    )

    assert [item.label for item in first.candidates] == ["Open", "Save now"]
    assert [item.candidate_id for item in first.candidates] == [1, 2]
    assert first.fingerprint == second.fingerprint


def test_duplicate_uia_labels_and_duplicate_automation_ids_are_non_actionable():
    duplicate_labels = _snapshot(uia_elements=[
        _uia("Save", x=10, automation_id="save-a"),
        _uia("  save ", x=100, automation_id="save-b"),
    ])
    assert len(duplicate_labels.candidates) == 2
    assert all(not item.actionable for item in duplicate_labels.candidates)

    duplicate_ids = _snapshot(uia_elements=[
        _uia("Save", x=10, automation_id="same-id"),
        _uia("Apply", x=100, automation_id="same-id"),
    ])
    assert len(duplicate_ids.candidates) == 2
    assert all(not item.actionable for item in duplicate_ids.candidates)


def test_spatially_duplicate_uia_targets_are_both_non_actionable():
    snapshot = _snapshot(uia_elements=[
        _uia("Save", x=10, automation_id="one"),
        _uia("Commit", x=11, automation_id="two"),
    ])
    assert len(snapshot.candidates) == 2
    assert all(not item.actionable for item in snapshot.candidates)


def test_visual_duplicates_merge_into_higher_trust_candidates():
    snapshot = _snapshot(
        uia_elements=[_uia("Save")],
        ocr_texts=[
            {"text": "Ｓａｖｅ", "confidence": 0.99, "bounds": [-90, 70, -30, 100]},
            {"text": "Save", "confidence": 0.80, "bounds": [-90, 70, -30, 100]},
            {"text": "Customer", "confidence": 0.90, "bounds": [0, 120, 100, 145]},
        ],
        visual_candidates=[
            {"heuristic_score": 0.9, "bounds": [-90, 70, -30, 100]},
            {"heuristic_score": 0.7, "bounds": [120, 180, 180, 215]},
        ],
    )
    assert [item.source for item in snapshot.candidates] == [
        "uia", "ocr", "geometry",
    ]
    assert [item.candidate_id for item in snapshot.candidates] == [1, 2, 3]
    assert all(not item.actionable for item in snapshot.candidates[1:])



def test_visual_duplicate_ties_keep_highest_score_independent_of_input_order():
    def create(ocr, geometry):
        return _snapshot(
            ocr_texts=ocr,
            visual_candidates=geometry,
            now=lambda: 4321.0,
        )

    ocr_low = {"text": "Status", "confidence": 0.40, "bounds": [0, 120, 90, 145]}
    ocr_high = {"text": "Status", "confidence": 0.95, "bounds": [0, 120, 90, 145]}
    geometry_low = {"heuristic_score": 0.30, "bounds": [120, 180, 180, 215]}
    geometry_high = {"heuristic_score": 0.90, "bounds": [120, 180, 180, 215]}

    first = create([ocr_low, ocr_high], [geometry_low, geometry_high])
    second = create([ocr_high, ocr_low], [geometry_high, geometry_low])

    assert first.fingerprint == second.fingerprint
    assert [candidate.quality_score for candidate in first.candidates] == [0.95, 0.90]
    assert [candidate.quality_score for candidate in second.candidates] == [0.95, 0.90]


def test_candidates_outside_window_or_virtual_desktop_are_rejected():
    snapshot = _snapshot(
        uia_elements=[
            {
                **_uia("Outside"),
                "bounds": [-101, 60, -40, 90],
            },
        ],
        ocr_texts=[
            {"text": "off screen", "confidence": 0.9, "bounds": [400, 400, 450, 440]},
        ],
    )
    assert snapshot.candidates == ()

    wide_window_transform = CoordinateTransform(
        crop_origin=(-100, 50),
        crop_size=(400, 300),
        window_rect=(-100, 50, 2000, 350),
        virtual_screen_rect=(-1920, 0, 1920, 1080),
    )
    outside_virtual = build_som_snapshot(
        observation_id="outside-virtual",
        scope="123:456",
        transform=wide_window_transform,
        uia_elements=[{
            **_uia("Outside virtual"),
            "bounds": [1900, 60, 1960, 90],
        }],
    )
    assert outside_virtual.candidates == ()


def test_rectangles_partly_outside_capture_are_clipped_without_extrapolation():
    wider_window = CoordinateTransform(
        crop_origin=(-100, 50),
        crop_size=(400, 300),
        window_rect=(-150, 0, 400, 400),
        virtual_screen_rect=(-1920, 0, 1920, 1080),
    )
    snapshot = build_som_snapshot(
        observation_id="clipped",
        scope="123:456",
        transform=wider_window,
        uia_elements=[{
            **_uia("Partly clipped"),
            "bounds": [-140, 70, -40, 100],
        }],
    )
    assert snapshot.candidates[0].frame_bounds == (0, 20, 60, 50)
    assert snapshot.candidates[0].desktop_bounds == (-100, 70, -40, 100)


def test_locate_target_returns_read_only_observation_bound_metadata():
    snapshot = _snapshot(
        uia_elements=[_uia("  Ｓａｖｅ   ")],
        ocr_texts=[
            {"text": "Status", "confidence": 0.9, "bounds": [0, 120, 90, 145]},
        ],
    )
    match = locate_target(
        snapshot,
        "save",
        expected_observation_id=snapshot.observation_id,
        expected_fingerprint=snapshot.fingerprint,
    )
    assert match.candidate_id == 1
    assert match.source == "uia"
    assert match.control_type == "Button"
    assert match.frame_bounds == (10, 20, 70, 50)
    assert match.desktop_bounds == (-90, 70, -30, 100)
    assert match.observation_id == snapshot.observation_id
    assert match.fingerprint == snapshot.fingerprint
    assert not hasattr(match, "actionable")
    assert not hasattr(match, "action")
    assert not hasattr(match, "dispatch")


def test_locate_ocr_hint_never_grants_actionability():
    snapshot = _snapshot(
        ocr_texts=[
            {"text": "Canvas title", "confidence": 0.88, "bounds": [-80, 90, 20, 120]},
        ],
    )
    match = locate_target(snapshot, "Canvas title")
    assert match.source == "ocr"
    assert match.control_type is None
    assert not hasattr(match, "actionable")


def test_locate_rejects_ambiguous_exact_matches():
    snapshot = _snapshot(
        uia_elements=[
            _uia("Save", x=10, automation_id="save-a"),
            _uia("Save", x=100, automation_id="save-b"),
        ],
    )
    with pytest.raises(GroundingError, match="ambiguous"):
        locate_target(snapshot, "SAVE")

    duplicate_identity = _snapshot(
        uia_elements=[
            _uia("Save", x=10, automation_id="duplicate"),
            _uia("Apply", x=100, automation_id="duplicate"),
        ],
    )
    with pytest.raises(GroundingError, match="control identity is duplicated"):
        locate_target(duplicate_identity, "Save")


def test_locate_rejects_partial_matches_and_mismatched_identity():
    snapshot = _snapshot(uia_elements=[_uia("Save as")])
    with pytest.raises(GroundingError, match="No exact"):
        locate_target(snapshot, "Save")
    with pytest.raises(GroundingError, match="different observation"):
        locate_target(
            snapshot, "Save as",
            expected_observation_id="old-observation",
            expected_fingerprint=snapshot.fingerprint,
        )
    with pytest.raises(GroundingError, match="Both expected"):
        locate_target(snapshot, "Save as", expected_observation_id=snapshot.observation_id)


def test_locate_rejects_expired_snapshot():
    snapshot = build_som_snapshot(
        observation_id="obs-expired",
        scope="123:456",
        transform=_transform(),
        uia_elements=[_uia()],
        ttl_seconds=1,
        now=lambda: 10.0,
    )
    with pytest.raises(GroundingError, match="expired"):
        locate_target(snapshot, "Save", now=11.0)


def test_snapshot_rejects_duplicate_ids_and_fingerprint_tampering():
    snapshot = _snapshot(uia_elements=[_uia("Save"), _uia("Open", x=100)])
    first, second = snapshot.candidates
    duplicate = replace(snapshot, candidates=(first, replace(second, candidate_id=1)))
    with pytest.raises(GroundingError, match="duplicate candidate IDs"):
        duplicate.validate()

    tampered = replace(
        snapshot,
        candidates=(replace(first, desktop_bounds=(-80, 70, -20, 100)), second),
    )
    with pytest.raises(GroundingError, match="do not match"):
        tampered.validate()

    extended_ttl = replace(snapshot, ttl_seconds=snapshot.ttl_seconds + 1)
    with pytest.raises(GroundingError, match="fingerprint"):
        extended_ttl.validate()


def test_snapshot_rejects_invalid_candidate_records_and_missing_transform():
    snapshot = _snapshot(uia_elements=[_uia()])
    invalid_id = replace(
        snapshot,
        candidates=(replace(snapshot.candidates[0], candidate_id=0),),
    )
    with pytest.raises(GroundingError, match="invalid candidate ID"):
        invalid_id.validate()

    unknown = replace(snapshot, candidates=(object(),))
    with pytest.raises(GroundingError, match="unknown candidate"):
        unknown.validate()

    no_transform = SomSnapshot(
        snapshot.observation_id, snapshot.scope, snapshot.observed_monotonic,
        snapshot.ttl_seconds, snapshot.candidates, snapshot.fingerprint,
    )
    with pytest.raises(GroundingError, match="transform"):
        no_transform.validate()


def test_annotation_is_in_memory_and_requires_matching_coordinates_and_identity():
    snapshot = _snapshot(uia_elements=[_uia()])
    frame = np.zeros((300, 400, 3), dtype=np.uint8)
    overlay = annotate_snapshot(
        frame,
        snapshot,
        expected_observation_id=snapshot.observation_id,
        expected_fingerprint=snapshot.fingerprint,
    )
    assert overlay is not frame
    assert overlay.shape == frame.shape
    assert np.array_equal(frame, np.zeros_like(frame))
    assert np.any(overlay != frame)

    with pytest.raises(GroundingError, match="different observation"):
        annotate_snapshot(
            frame, snapshot,
            expected_observation_id="wrong",
            expected_fingerprint=snapshot.fingerprint,
        )
    with pytest.raises(GroundingError, match="dimensions"):
        annotate_snapshot(np.zeros((299, 400, 3), dtype=np.uint8), snapshot)


@pytest.mark.parametrize(
    "frame",
    [
        b"not an image",
        np.zeros((10, 10), dtype=np.uint8),
        np.zeros((10, 10, 4), dtype=np.uint8),
        np.zeros((10, 10, 3), dtype=np.float32),
        np.zeros((0, 10, 3), dtype=np.uint8),
    ],
)
def test_annotation_rejects_invalid_image_shape_or_type(frame):
    snapshot = _snapshot(uia_elements=[_uia()])
    with pytest.raises(GroundingError, match="Overlay rendering expects"):
        annotate_snapshot(frame, snapshot)


def test_annotation_rejects_expired_evidence():
    snapshot = build_som_snapshot(
        observation_id="obs-expired-overlay",
        scope="123:456",
        transform=_transform(),
        uia_elements=[_uia()],
        ttl_seconds=1,
        now=lambda: 10.0,
    )
    with pytest.raises(GroundingError, match="expired"):
        annotate_snapshot(np.zeros((300, 400, 3), dtype=np.uint8), snapshot, now=11.0)
