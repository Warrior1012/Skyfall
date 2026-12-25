import numpy as np
import pytest

from orchestrator.perception.coordinate_transform import (
    CoordinateTransform,
    CoordinateTransformError,
)
from orchestrator.perception.som import (
    GroundingError,
    build_som_snapshot,
    render_som_overlay,
)


def test_coordinate_transform_maps_frame_pixels_to_negative_monitor_origin():
    transform = CoordinateTransform(
        crop_origin=(-1800, 100),
        crop_size=(400, 300),
        window_rect=(-1800, 100, -1400, 400),
        virtual_screen_rect=(-1920, 0, 1920, 1080),
    )

    assert transform.frame_point_to_desktop((10, 20)) == (-1790, 120)
    assert transform.frame_rect_to_desktop((10, 20, 80, 60)) == (-1790, 120, -1720, 160)
    assert transform.desktop_rect_to_frame((-1790, 120, -1720, 160)) == (10, 20, 80, 60)


def test_coordinate_transform_applies_explicit_dpi_scale():
    transform = CoordinateTransform(
        crop_origin=(0, 0),
        crop_size=(100, 100),
        window_rect=(0, 0, 150, 150),
        virtual_screen_rect=(0, 0, 200, 200),
        dpi_scale=(1.5, 1.5),
    )
    assert transform.frame_point_to_desktop((20, 10)) == (30, 15)
    assert transform.frame_rect_to_desktop((10, 10, 20, 20)) == (15, 15, 30, 30)
    assert transform.desktop_rect_to_frame((15, 15, 30, 30)) == (10, 10, 20, 20)


def test_coordinate_transform_fails_closed_outside_crop_window_or_virtual_desktop():
    transform = CoordinateTransform(
        crop_origin=(100, 100),
        crop_size=(100, 100),
        window_rect=(100, 100, 200, 200),
        virtual_screen_rect=(0, 0, 500, 500),
    )
    with pytest.raises(CoordinateTransformError, match="outside the captured crop"):
        transform.frame_point_to_desktop((100, 100))
    with pytest.raises(CoordinateTransformError, match="outside the captured crop"):
        transform.frame_rect_to_desktop((0, 0, 110, 20))
    with pytest.raises(CoordinateTransformError, match="contained"):
        CoordinateTransform(
            crop_origin=(100, 100),
            crop_size=(100, 100),
            window_rect=(100, 100, 200, 200),
            virtual_screen_rect=(120, 120, 300, 300),
        )


def test_coordinate_transform_from_capture_metadata_is_explicit():
    transform = CoordinateTransform.from_capture({
        "frame_origin": [-500, 100],
        "width": 200,
        "height": 100,
        "window_bounds": [-500, 100, -300, 200],
        "virtual_screen_bounds": [-1920, 0, 1920, 1080],
        "dpi_scale": [1.0, 1.0],
    })
    assert transform.as_dict()["coordinate_space"] == "physical_virtual_desktop"


def _transform():
    return CoordinateTransform(
        crop_origin=(-100, 50),
        crop_size=(400, 300),
        window_rect=(-100, 50, 300, 350),
        virtual_screen_rect=(-1920, 0, 1920, 1080),
    )


def test_som_candidates_prioritize_uia_and_keep_visual_hints_non_actionable():
    snapshot = build_som_snapshot(
        observation_id="obs-current",
        scope="123:456",
        transform=_transform(),
        uia_elements=[
            {"name": "Save", "control_type": "Button", "visible": True,
             "enabled": True, "sensitive": False, "bounds": [-80, 70, -30, 100]},
            {"name": "Password", "control_type": "Edit", "visible": True,
             "enabled": True, "sensitive": True, "bounds": [-80, 120, -20, 150]},
            {"name": "Hidden", "control_type": "Button", "visible": False,
             "enabled": True, "sensitive": False, "bounds": [-80, 160, -20, 190]},
            {"name": "Unknown sensitivity", "control_type": "Button", "visible": True,
             "enabled": True, "bounds": [-80, 200, -20, 230]},
        ],
        ocr_texts=[
            {"text": "Save", "confidence": 0.99, "bounds": [-80, 70, -30, 100]},
            {"text": "Customer email", "confidence": 0.94, "bounds": [20, 100, 130, 125]},
        ],
        visual_candidates=[
            {"kind": "button_shape", "heuristic_score": 0.8, "bounds": [40, 140, 160, 185]},
            {"kind": "same-as-ocr", "heuristic_score": 0.7, "bounds": [20, 100, 130, 125]},
        ],
    )

    assert [item.candidate_id for item in snapshot.candidates] == [1, 2, 3]
    assert snapshot.candidates[0].source == "uia"
    assert snapshot.candidates[0].actionable is True
    assert snapshot.candidates[1].source == "ocr"
    assert snapshot.candidates[1].actionable is False
    assert snapshot.candidates[2].source == "geometry"
    assert snapshot.candidates[2].actionable is False
    assert snapshot.candidates[0].frame_bounds == (20, 20, 70, 50)


def test_som_selection_is_bound_to_the_exact_fresh_observation():
    snapshot = build_som_snapshot(
        observation_id="observation-A",
        scope="123:456",
        transform=_transform(),
        uia_elements=[{
            "name": "Continue", "control_type": "Button", "visible": True,
            "enabled": True, "sensitive": False, "bounds": [-50, 80, 10, 110],
        }],
    )
    chosen = snapshot.resolve_selection(
        1, observation_id="observation-A", fingerprint=snapshot.fingerprint,
    )
    assert chosen.label == "Continue"
    with pytest.raises(GroundingError, match="different observation"):
        snapshot.resolve_selection(
            1, observation_id="observation-B", fingerprint=snapshot.fingerprint,
        )
    with pytest.raises(GroundingError, match="different observation"):
        snapshot.resolve_selection(
            1, observation_id="observation-A", fingerprint="0" * 64,
        )


def test_som_snapshot_expires_and_does_not_restore_old_candidate_ids():
    snapshot = build_som_snapshot(
        observation_id="observation-A",
        scope="123:456",
        transform=_transform(),
        uia_elements=[{
            "name": "Continue", "control_type": "Button", "visible": True,
            "enabled": True, "sensitive": False, "bounds": [-50, 80, 10, 110],
        }],
        ttl_seconds=1.0,
        now=lambda: 10.0,
    )
    assert snapshot.get_candidate(1, now=10.5).label == "Continue"
    with pytest.raises(GroundingError, match="expired"):
        snapshot.get_candidate(1, now=11.0)


def test_som_prompt_payload_contains_observation_binding_not_coordinates():
    snapshot = build_som_snapshot(
        observation_id="observation-A",
        scope="123:456",
        transform=_transform(),
        ocr_texts=[{"text": "Continue", "confidence": 0.9, "bounds": [-50, 80, 10, 110]}],
    )
    payload = snapshot.prompt_payload()
    assert payload["observation_id"] == "observation-A"
    assert payload["fingerprint"] == snapshot.fingerprint
    assert payload["candidates"][0]["candidate_id"] == 1
    assert "desktop_bounds" not in payload["candidates"][0]
    assert "frame_bounds" not in payload["candidates"][0]


def test_som_overlay_draws_on_a_copy_and_preserves_source_frame():
    frame = np.zeros((300, 400, 3), dtype=np.uint8)
    snapshot = build_som_snapshot(
        observation_id="observation-A",
        scope="123:456",
        transform=_transform(),
        uia_elements=[{
            "name": "Save", "control_type": "Button", "visible": True,
            "enabled": True, "sensitive": False, "bounds": [-80, 70, -30, 100],
        }],
    )

    overlay = render_som_overlay(frame, snapshot)
    assert overlay is not frame
    assert np.array_equal(frame, np.zeros_like(frame))
    assert np.any(overlay != frame)


def test_som_builder_rejects_sensitive_unknown_and_noninteractive_uia_controls():
    snapshot = build_som_snapshot(
        observation_id="observation-A",
        scope="123:456",
        transform=_transform(),
        uia_elements=[
            {"name": "Password", "control_type": "Edit", "visible": True,
             "enabled": True, "sensitive": True, "bounds": [-80, 70, -30, 100]},
            {"name": "Unknown", "control_type": "Button", "visible": True,
             "enabled": True, "bounds": [-80, 110, -30, 140]},
            {"name": "Label", "control_type": "Text", "visible": True,
             "enabled": True, "sensitive": False, "bounds": [-80, 150, -30, 180]},
        ],
    )
    assert snapshot.candidates == ()


def test_som_returns_an_empty_snapshot_when_no_candidates_are_grounded():
    snapshot = build_som_snapshot(
        observation_id="observation-empty",
        scope="123:456",
        transform=_transform(),
    )
    assert snapshot.candidates == ()
