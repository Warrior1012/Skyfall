from dataclasses import replace

import numpy as np
import pytest

from orchestrator.perception import (
    AnnotatedFrame,
    CoordinateTransform,
    GroundedUIAControl,
    GroundingError,
    ObservationIdentity,
    VisualHint,
    annotate_snapshot,
    build_som_snapshot,
    locate_target,
)
from orchestrator.perception.coordinate_transform import CoordinateTransformError


def _transform():
    return CoordinateTransform(
        crop_origin=(0, 0),
        crop_size=(200, 120),
        window_rect=(0, 0, 200, 120),
        virtual_screen_rect=(0, 0, 400, 300),
    )


def _uia(
    name="Save",
    *,
    bounds=(10, 10, 60, 40),
    automation_id="save-control",
    control_type="Button",
    sensitive=False,
    **extra,
):
    return {
        "name": name,
        "control_type": control_type,
        "automation_id": automation_id,
        "visible": True,
        "enabled": True,
        "sensitive": sensitive,
        "bounds": list(bounds),
        **extra,
    }


def _identity(snapshot):
    return ObservationIdentity(
        observation_id=snapshot.observation_id,
        scope=snapshot.scope,
        process_id=int(snapshot.scope.split(":")[0]),
        hwnd=int(snapshot.scope.split(":")[1]),
        fingerprint=snapshot.fingerprint,
        observed_monotonic=snapshot.observed_monotonic,
        ttl_seconds=snapshot.ttl_seconds,
    )


def _snapshot(
    *,
    observation_id="obs-1",
    scope="123:456",
    uia=(),
    ocr=(),
    geometry=(),
    now=None,
    ttl=5.0,
    transform=None,
):
    return build_som_snapshot(
        observation_id=observation_id,
        scope=scope,
        transform=transform or _transform(),
        uia_elements=list(uia),
        ocr_texts=list(ocr),
        visual_candidates=list(geometry),
        ttl_seconds=ttl,
        now=now or __import__("time").monotonic,
    )


def test_candidate_types_and_cross_source_overlap_prefer_uia():
    snapshot = _snapshot(
        uia=[_uia()],
        ocr=[
            {"text": "Save", "confidence": 0.99, "bounds": [10, 10, 60, 40]},
            {"text": "Status", "confidence": 0.90, "bounds": [80, 70, 140, 90]},
        ],
        geometry=[
            {"heuristic_score": 0.95, "bounds": [10, 10, 60, 40]},
            {"heuristic_score": 0.70, "bounds": [160, 70, 190, 100]},
        ],
    )

    assert [candidate.source for candidate in snapshot.candidates] == [
        "uia", "ocr", "geometry",
    ]
    assert isinstance(snapshot.candidates[0], GroundedUIAControl)
    assert all(isinstance(candidate, VisualHint) for candidate in snapshot.candidates[1:])
    assert snapshot.candidates[0].actionable is True
    assert all(not candidate.actionable for candidate in snapshot.candidates[1:])
    assert [candidate.candidate_id for candidate in snapshot.candidates] == [1, 2, 3]


def test_duplicate_unicode_normalized_labels_make_all_uia_matches_ambiguous():
    snapshot = _snapshot(uia=[
        _uia("Save", bounds=(10, 10, 60, 40), automation_id="save-a"),
        _uia("Ｓａｖｅ", bounds=(100, 10, 150, 40), automation_id="save-b"),
    ])

    assert len(snapshot.candidates) == 2
    assert all(isinstance(candidate, GroundedUIAControl) for candidate in snapshot.candidates)
    assert all(candidate.ambiguous and not candidate.actionable for candidate in snapshot.candidates)
    with pytest.raises(GroundingError, match="ambiguous"):
        locate_target(snapshot, "save")


def test_unicode_nfkc_and_casefold_exact_locate_returns_typed_uia_control():
    snapshot = _snapshot(uia=[
        _uia("  ＳＡＶＥ　ＮＯＷ  ", automation_id="save-now"),
    ])

    match = locate_target(snapshot, "save now", expected_identity=snapshot.identity)

    assert match.candidate_id == 1
    assert isinstance(match.candidate, GroundedUIAControl)
    assert match.source == "uia"
    assert match.control_type == "Button"
    assert match.frame_bounds == (10, 10, 60, 40)
    assert match.desktop_bounds == (10, 10, 60, 40)
    assert match.identity.process_id == 123
    assert match.identity.hwnd == 456
    assert not hasattr(match, "action")
    assert not hasattr(match, "actionable")


def test_overlapping_conflicting_uia_candidates_are_ambiguous_and_non_actionable():
    snapshot = _snapshot(
        uia=[
            _uia("Save", bounds=(10, 10, 80, 60), automation_id="save"),
            _uia("Delete", bounds=(12, 12, 78, 58), automation_id="delete"),
        ],
        ocr=[
            {"text": "Save", "confidence": 0.99, "bounds": [10, 10, 80, 60]},
        ],
    )

    assert len(snapshot.candidates) == 2
    assert all(candidate.ambiguous for candidate in snapshot.candidates)
    assert all(not candidate.actionable for candidate in snapshot.candidates)
    with pytest.raises(GroundingError, match="ambiguous"):
        locate_target(snapshot, "Save")


def test_duplicate_automation_identity_makes_distinct_labels_non_actionable():
    snapshot = _snapshot(uia=[
        _uia("Save", bounds=(10, 10, 60, 40), automation_id="duplicate"),
        _uia("Apply", bounds=(100, 10, 150, 40), automation_id="duplicate"),
    ])

    assert len(snapshot.candidates) == 2
    assert all(candidate.ambiguous and not candidate.actionable for candidate in snapshot.candidates)


def test_different_overlapping_ocr_labels_are_retained_as_ambiguous_visual_hints():
    snapshot = _snapshot(ocr=[
        {"text": "Account", "confidence": 0.95, "bounds": [20, 60, 100, 90]},
        {"text": "Account number", "confidence": 0.90, "bounds": [25, 60, 110, 90]},
    ])

    assert len(snapshot.candidates) == 2
    assert all(isinstance(candidate, VisualHint) for candidate in snapshot.candidates)
    assert all(candidate.ambiguous and not candidate.actionable for candidate in snapshot.candidates)
    with pytest.raises(GroundingError, match="ambiguous"):
        locate_target(snapshot, "Account")


def test_unique_ocr_label_can_be_located_but_remains_a_visual_hint():
    snapshot = _snapshot(ocr=[
        {"text": "Page title", "confidence": 0.87, "bounds": [80, 70, 140, 90]},
    ])

    match = locate_target(snapshot, "page title")

    assert isinstance(match.candidate, VisualHint)
    assert match.source == "ocr"
    assert match.control_type is None
    assert not hasattr(match, "actionable")


def test_geometry_hints_are_typed_unlabelled_and_never_located_by_text():
    snapshot = _snapshot(geometry=[
        {"heuristic_score": 0.84, "bounds": [80, 70, 140, 100]},
    ])

    hint = snapshot.candidates[0]
    assert isinstance(hint, VisualHint)
    assert hint.source == "geometry"
    assert hint.label is None
    assert hint.actionable is False
    with pytest.raises(GroundingError, match="No exact"):
        locate_target(snapshot, "button")


def test_sensitive_password_and_unknown_sensitivity_regions_are_not_exposed_to_ocr():
    snapshot = _snapshot(
        uia=[
            _uia(
                "Password", bounds=(10, 10, 100, 50),
                automation_id="password", control_type="Edit", sensitive=True,
            ),
            _uia(
                "Unknown sensitivity", bounds=(110, 10, 190, 50),
                automation_id="unknown", control_type="Edit",
            ) | {"sensitive": None},
        ],
        ocr=[
            {"text": "hunter2", "confidence": 0.99, "bounds": [20, 20, 90, 40]},
            {"text": "private text", "confidence": 0.99, "bounds": [120, 20, 180, 40]},
            {"text": "Public heading", "confidence": 0.90, "bounds": [20, 70, 90, 90]},
        ],
    )

    assert all(candidate.source != "uia" for candidate in snapshot.candidates)
    assert [candidate.label for candidate in snapshot.candidates] == ["Public heading"]
    serialized = repr(snapshot.as_dict())
    assert "Password" not in serialized
    assert "hunter2" not in serialized
    assert "private text" not in serialized
    assert "password" not in serialized


def test_default_serialization_redacts_labels_and_automation_ids():
    snapshot = _snapshot(uia=[
        _uia("Do not expose", automation_id="internal-automation-id"),
    ])

    public = snapshot.as_dict()
    candidate_public = snapshot.candidates[0].as_dict()

    assert "Do not expose" not in repr(public)
    assert "internal-automation-id" not in repr(public)
    assert "Do not expose" not in repr(candidate_public)
    assert "internal-automation-id" not in repr(candidate_public)
    assert public["candidates"][0]["candidate_kind"] == "grounded_uia_control"
    assert public["process_id"] == 123
    assert public["hwnd"] == 456

    # Explicit prompt payload is the deliberate opt-in path for visible,
    # non-sensitive candidate labels; automation IDs remain redacted.
    prompt = snapshot.prompt_payload()
    assert prompt["candidates"][0]["label"] == "Do not expose"
    assert "automation_id" not in prompt["candidates"][0]


def test_locate_rejects_stale_snapshot_and_expected_identity_mismatch():
    snapshot = _snapshot(uia=[_uia()], now=lambda: 10.0, ttl=1.0)
    with pytest.raises(GroundingError, match="expired"):
        locate_target(snapshot, "Save", now=11.0)

    fresh = _snapshot(uia=[_uia()], now=lambda: 10.0)
    old_identity = _identity(fresh)
    changed_window = _snapshot(
        uia=[_uia()], observation_id="obs-1", scope="123:457",
        now=lambda: 10.0,
    )
    with pytest.raises(GroundingError, match="different observation"):
        locate_target(
            changed_window, "Save", expected_identity=old_identity, now=10.1,
        )


def test_observation_id_fingerprint_pid_hwnd_and_ttl_are_identity_bound():
    original = _snapshot(uia=[_uia()], observation_id="obs-one", scope="123:456", now=lambda: 10.0)
    original_identity = _identity(original)

    variants = [
        _snapshot(uia=[_uia()], observation_id="obs-two", scope="123:456", now=lambda: 10.0),
        _snapshot(uia=[_uia()], observation_id="obs-one", scope="123:457", now=lambda: 10.0),
        _snapshot(uia=[_uia()], observation_id="obs-one", scope="124:456", now=lambda: 10.0),
        _snapshot(uia=[_uia()], observation_id="obs-one", scope="123:456", now=lambda: 10.1),
    ]
    for variant in variants:
        with pytest.raises(GroundingError, match="different observation"):
            locate_target(
                variant, "Save", expected_identity=original_identity, now=10.2,
            )


def test_candidate_identity_and_fingerprint_tampering_fail_closed():
    snapshot = _snapshot(
        uia=[_uia()],
        ocr=[{"text": "Status", "confidence": 0.8, "bounds": [80, 70, 140, 90]}],
    )
    duplicate_ids = replace(
        snapshot,
        candidates=(
            snapshot.candidates[0],
            replace(snapshot.candidates[1], candidate_id=1),
        ),
    )
    with pytest.raises(GroundingError, match="duplicate candidate IDs"):
        duplicate_ids.validate()

    tampered_candidate = replace(
        snapshot,
        candidates=(
            replace(snapshot.candidates[0], desktop_bounds=(11, 10, 61, 40)),
            snapshot.candidates[1],
        ),
    )
    with pytest.raises(GroundingError, match="coordinates|fingerprint"):
        tampered_candidate.validate()

    changed_ttl = replace(snapshot, ttl_seconds=snapshot.ttl_seconds + 1)
    with pytest.raises(GroundingError, match="fingerprint"):
        changed_ttl.validate()

    with pytest.raises(GroundingError, match="positive integer"):
        snapshot.get_candidate(True)
    with pytest.raises(GroundingError, match="not present"):
        snapshot.get_candidate(999)


def test_invalid_scope_and_transform_are_rejected_without_coordinate_guessing():
    with pytest.raises(GroundingError, match="PID and HWND"):
        _snapshot(scope="foreground-window", uia=[_uia()])

    with pytest.raises(GroundingError, match="CoordinateTransform"):
        build_som_snapshot(
            observation_id="bad-transform",
            scope="123:456",
            transform=object(),
        )

    with pytest.raises(CoordinateTransformError):
        CoordinateTransform(
            crop_origin=(0, 0),
            crop_size=(100, 100),
            window_rect=(0, 0, 100, 100),
            virtual_screen_rect=(10, 10, 90, 90),
        )


def test_out_of_window_candidates_are_rejected_and_crop_clipping_is_calibrated():
    outside = _snapshot(uia=[
        _uia("Outside", bounds=(190, 100, 220, 115)),
    ])
    assert outside.candidates == ()

    larger_window_transform = CoordinateTransform(
        crop_origin=(50, 50),
        crop_size=(100, 80),
        window_rect=(0, 0, 200, 160),
        virtual_screen_rect=(0, 0, 400, 300),
    )
    clipped = _snapshot(
        transform=larger_window_transform,
        uia=[_uia("Partial", bounds=(20, 70, 80, 100))],
    )
    assert clipped.candidates[0].frame_bounds == (0, 20, 30, 50)
    assert clipped.candidates[0].desktop_bounds == (50, 70, 80, 100)


def test_annotation_is_typed_read_only_and_bound_to_the_same_observation():
    snapshot = _snapshot(uia=[_uia()])
    frame = np.zeros((120, 200, 3), dtype=np.uint8)
    annotated = annotate_snapshot(
        frame, snapshot, expected_identity=snapshot.identity,
    )

    assert isinstance(annotated, AnnotatedFrame)
    assert annotated.identity == snapshot.identity
    assert annotated.shape == frame.shape
    assert annotated.image.flags.writeable is False
    assert np.array_equal(frame, np.zeros_like(frame))
    assert np.any(annotated.image != frame)
    with pytest.raises(ValueError):
        annotated.image[0, 0, 0] = 1
    with pytest.raises(ValueError):
        annotated.image.setflags(write=True)


def test_annotation_rejects_stale_evidence_wrong_identity_and_bad_frames():
    snapshot = _snapshot(uia=[_uia()], now=lambda: 10.0, ttl=1.0)
    frame = np.zeros((120, 200, 3), dtype=np.uint8)

    with pytest.raises(GroundingError, match="expired"):
        annotate_snapshot(frame, snapshot, now=11.0)

    fresh = _snapshot(uia=[_uia()], now=lambda: 10.0)
    other = _snapshot(uia=[_uia()], scope="123:457", now=lambda: 10.0)
    with pytest.raises(GroundingError, match="different observation"):
        annotate_snapshot(
            frame, other, expected_identity=_identity(fresh), now=10.1,
        )

    invalid_frames = [
        b"not an image",
        np.zeros((120, 200), dtype=np.uint8),
        np.zeros((120, 200, 4), dtype=np.uint8),
        np.zeros((120, 200, 3), dtype=np.float32),
        np.zeros((0, 200, 3), dtype=np.uint8),
        np.zeros((119, 200, 3), dtype=np.uint8),
    ]
    for invalid in invalid_frames:
        with pytest.raises(GroundingError):
            annotate_snapshot(invalid, fresh, now=10.1)


@pytest.mark.parametrize(
    "ocr_bounds",
    [
        [99, 30, 130, 60],  # one-pixel-wide positive-area intersection
        [30, 30, 80, 60],   # fully contained by the protected region
    ],
)
def test_any_ocr_intersection_with_protected_region_is_suppressed(ocr_bounds):
    protected = _uia(
        "Password",
        bounds=(20, 20, 100, 70),
        automation_id="password",
        control_type="Edit",
        sensitive=True,
    )
    snapshot = _snapshot(
        uia=[protected],
        ocr=[{"text": "secret fragment", "confidence": 0.99, "bounds": ocr_bounds}],
    )

    assert snapshot.candidates == ()


def test_any_geometry_intersection_with_protected_region_is_suppressed():
    protected = _uia(
        "Sensitive field",
        bounds=(20, 20, 100, 70),
        automation_id="sensitive-field",
        control_type="Edit",
        sensitive=True,
    )
    snapshot = _snapshot(
        uia=[protected],
        geometry=[{"heuristic_score": 0.99, "bounds": [99, 30, 130, 60]}],
    )

    assert snapshot.candidates == ()


@pytest.mark.parametrize(
    "protection_flags",
    [
        {"sensitive": True},
        {"sensitive": None},
        {"sensitive": False, "is_password": True},
    ],
)
@pytest.mark.parametrize(
    "protected_bounds",
    [
        None,
        [20, 20, 20, 70],
        [20, "20", 100, 70],
        [190, 90, 210, 110],  # valid rectangle, but not mappable to this capture
    ],
)
def test_protected_region_with_missing_invalid_or_unmappable_bounds_rejects_observation(
    protection_flags,
    protected_bounds,
):
    protected = _uia(
        "Protected field",
        bounds=(20, 20, 100, 70),
        automation_id="protected-field",
        control_type="Edit",
        **protection_flags,
    )
    protected["bounds"] = protected_bounds

    with pytest.raises(GroundingError, match="Protected UIA region"):
        _snapshot(
            uia=[protected],
            ocr=[{"text": "possible secret", "confidence": 0.9, "bounds": [25, 25, 60, 50]}],
        )


def test_unknown_sensitivity_visible_control_protects_its_region():
    unknown = _uia(
        "Unknown sensitivity",
        bounds=(20, 20, 100, 70),
        automation_id="unknown-sensitive",
        control_type="Edit",
        sensitive=None,
    )
    snapshot = _snapshot(
        uia=[unknown],
        ocr=[{"text": "private content", "confidence": 0.95, "bounds": [30, 30, 80, 60]}],
    )

    assert snapshot.candidates == ()


def test_non_overlapping_safe_ocr_remains_a_read_only_visual_hint():
    protected = _uia(
        "Sensitive field",
        bounds=(20, 20, 100, 70),
        automation_id="sensitive-field",
        control_type="Edit",
        sensitive=True,
    )
    snapshot = _snapshot(
        uia=[protected],
        ocr=[{"text": "Public heading", "confidence": 0.92, "bounds": [110, 20, 170, 50]}],
    )

    assert len(snapshot.candidates) == 1
    assert isinstance(snapshot.candidates[0], VisualHint)
    assert snapshot.candidates[0].source == "ocr"
    assert snapshot.candidates[0].actionable is False


def test_locate_target_cannot_turn_unique_ocr_or_geometry_hints_into_actions():
    ocr_snapshot = _snapshot(ocr=[
        {"text": "Continue", "confidence": 0.99, "bounds": [110, 20, 170, 50]},
    ])
    ocr_match = locate_target(ocr_snapshot, "Continue")
    assert isinstance(ocr_match.candidate, VisualHint)
    assert ocr_match.candidate.source == "ocr"
    assert ocr_match.candidate.actionable is False

    geometry_snapshot = _snapshot(geometry=[
        {"heuristic_score": 0.99, "bounds": [110, 20, 170, 50]},
    ])
    with pytest.raises(GroundingError, match="No exact candidate label"):
        locate_target(geometry_snapshot, "Continue")
    assert all(
        not candidate.actionable
        for candidate in geometry_snapshot.candidates
    )


def test_annotation_rejects_expected_identity_with_wrong_fingerprint():
    snapshot = _snapshot(uia=[_uia()], now=lambda: 10.0)
    frame = np.zeros((120, 200, 3), dtype=np.uint8)
    wrong_identity = replace(_identity(snapshot), fingerprint="0" * 64)

    with pytest.raises(GroundingError, match="different observation"):
        annotate_snapshot(
            frame, snapshot, expected_identity=wrong_identity, now=10.1,
        )


def test_password_flag_protects_region_even_when_sensitivity_is_false():
    password = _uia(
        "Password",
        bounds=(20, 20, 100, 70),
        automation_id="password",
        control_type="Edit",
        sensitive=False,
        is_password=True,
    )
    snapshot = _snapshot(
        uia=[password],
        ocr=[{"text": "secret", "confidence": 0.99, "bounds": [30, 30, 80, 60]}],
    )

    assert snapshot.candidates == ()
