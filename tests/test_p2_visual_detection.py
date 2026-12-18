import numpy as np
import cv2
import pytest

from desktop_automation import DesktopAutomationError
from router import route_instruction
from visual_control_detection import detect_visual_controls


def test_detects_bordered_control_region_and_applies_desktop_origin():
    frame = np.zeros((180, 320, 3), dtype=np.uint8)
    cv2.rectangle(frame, (70, 55), (230, 105), (245, 245, 245), 2)
    result = detect_visual_controls(frame, origin=(100, 200), max_candidates=40)

    assert result["engine"] == "OpenCV geometry heuristic"
    assert result["score_type"] == "heuristic_not_probability"
    assert result["candidate_count"] > 0
    assert any(
        item["bounds"][0] >= 100 and item["bounds"][1] >= 200
        for item in result["candidates"]
    )
    assert all(0.0 <= item["heuristic_score"] <= 1.0 for item in result["candidates"])


def test_blank_frame_returns_no_visual_candidates():
    frame = np.zeros((120, 240, 3), dtype=np.uint8)
    result = detect_visual_controls(frame)
    assert result["candidate_count"] == 0
    assert result["candidates"] == []


def test_detector_rejects_invalid_frames_and_candidate_limits():
    with pytest.raises(DesktopAutomationError):
        detect_visual_controls(None)
    with pytest.raises(DesktopAutomationError):
        detect_visual_controls(np.zeros((20, 20), dtype=np.uint8))
    with pytest.raises(DesktopAutomationError):
        detect_visual_controls(np.zeros((30, 30, 3), dtype=np.uint8), max_candidates=0)


def test_visual_detection_routes_are_local_observation_actions():
    assert route_instruction("detect visual controls") == {
        "action": "detect_visual_controls", "args": {}
    }
    assert route_instruction("detect visual controls for Brave") == {
        "action": "detect_visual_controls_for_app", "args": {"app": "Brave"}
    }


def test_visual_detector_does_not_claim_semantic_understanding():
    frame = np.zeros((100, 180, 3), dtype=np.uint8)
    cv2.rectangle(frame, (30, 30), (150, 70), (255, 255, 255), 2)
    result = detect_visual_controls(frame)
    assert result["score_type"] == "heuristic_not_probability"
    assert "not confirmed buttons or icons" in " ".join(result["limitations"])
