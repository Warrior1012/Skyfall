"""Opt-in real Windows desktop acceptance tests.

These tests are deliberately excluded from ordinary CI: they need an unlocked,
interactive Windows desktop with the named applications already open.
"""
import os
import sys
from urllib.parse import urlparse

import pytest

import desktop_automation
import visual_perception
from visual_control_detection import detect_visual_controls
from db import Database
from safety import SafetyGate

pytestmark = [
    pytest.mark.windows_integration,
    pytest.mark.skipif(
        sys.platform != "win32" or os.getenv("SKYFALL_RUN_WINDOWS_INTEGRATION") != "1",
        reason="requires an explicitly enabled interactive Windows desktop",
    ),
]


@pytest.fixture
def safety_gate(tmp_path):
    # Isolated temporary database: never read or modify the user's real blocklist.
    return SafetyGate(Database(tmp_path / "skyfall-integration-test.db"), "PRIVATE")


def _targets():
    raw = os.getenv("SKYFALL_TEST_APP_TARGETS", "notepad.exe,calc.exe")
    return [item.strip() for item in raw.split(",") if item.strip()]


@pytest.mark.parametrize("target", _targets())
def test_real_application_ui_automation_observation(target, safety_gate):
    observation = desktop_automation.observe_active_window(
        safety_gate, target=target, max_elements=120
    )
    assert observation["window"]["process_name"].casefold() == target.casefold()
    assert observation["window"]["hwnd"] > 0
    assert 0 <= observation["element_count"] <= 120
    assert observation["fingerprint"]


@pytest.mark.parametrize("target", _targets())
def test_real_application_capture_and_local_ocr(target, safety_gate):
    frame, metadata = desktop_automation.capture_screen(safety_gate, target=target)
    try:
        assert frame is not None and frame.size > 0
        assert metadata["stored"] is False
        assert metadata["cropped"] is True
        assert metadata["width"] == frame.shape[1]
        assert metadata["height"] == frame.shape[0]
        ocr = visual_perception.recognize_text(
            frame, origin=metadata["frame_origin"], max_regions=120
        )
        assert ocr["engine"] == "RapidOCR/ONNX Runtime CPU"
        assert 0 <= ocr["text_count"] <= 120
        visual = detect_visual_controls(
            frame, origin=metadata["frame_origin"], max_candidates=80
        )
        assert visual["engine"] == "OpenCV geometry heuristic"
        assert visual["score_type"] == "heuristic_not_probability"
        assert 0 <= visual["candidate_count"] <= 80
        for item in ocr["texts"]:
            assert len(item["bounds"]) == 4
            assert len(item["center"]) == 2
    finally:
        del frame


def test_real_browser_local_fixture_url_is_verified(safety_gate):
    target = os.getenv("SKYFALL_TEST_BROWSER_TARGET", "").strip()
    if not target:
        pytest.skip("set SKYFALL_TEST_BROWSER_TARGET to the local fixture browser window")
    observation = desktop_automation.observe_active_window(
        safety_gate, target=target, max_elements=120
    )
    # Chromium-based browsers may omit the scheme from the accessible address
    # value; Skyfall conservatively normalizes such values to HTTPS. Verify the
    # loopback host and fixture server port rather than treating that inferred
    # scheme as authoritative. The following OCR test verifies the fixture page.
    origin = urlparse(observation["window"]["url"])
    assert origin.hostname == "127.0.0.1" and origin.port == 8765, (
        "Browser URL was not verified as the local fixture origin "
        "(127.0.0.1:8765). Open the fixture on the local test server."
    )


def test_real_browser_local_fixture_observe_act_verify(safety_gate):
    """Exercise a harmless local UIA click and verify its visible OCR postcondition."""
    target = os.getenv("SKYFALL_TEST_BROWSER_TARGET", "").strip()
    if not target:
        pytest.skip("set SKYFALL_TEST_BROWSER_TARGET to the local fixture browser window")

    before = visual_perception.analyze_screen(
        safety_gate, target=target, max_text_regions=120, max_ui_elements=120
    )
    assert visual_perception.expected_text_present(
        before, "Waiting for preview."
    ), "The local fixture was not in its untouched pre-click state."
    assert visual_perception.expected_text_present(
        before, "Local Registration Demo"
    ), "The selected browser window does not show the expected local fixture."

    click_result = desktop_automation.click_control_exact(
        "Preview registration", safety_gate, window_target=target
    )
    assert click_result["control_name"] == "Preview registration"

    after = visual_perception.analyze_screen(
        safety_gate, target=target, max_text_regions=120, max_ui_elements=120
    )
    ocr_texts = [
        item.get("text", "") for item in after.get("ocr", {}).get("texts", [])
    ]
    postcondition_detected = visual_perception.expected_text_present(
        after, "Preview ready. Nothing was submitted."
    )
    assert postcondition_detected, (
        "The local preview button was clicked but its expected visible result "
        "was not detected. "
        f"OCR text regions ({len(ocr_texts)}): {ocr_texts!r}"
    )


def test_real_application_can_be_resolved_without_app_specific_adapter():
    for target in _targets():
        window, title, process_name, pid, hwnd = desktop_automation._resolve_window_target(target)
        assert window is not None
        assert title
        assert process_name.casefold() == target.casefold()
        assert pid > 0
        assert hwnd > 0
