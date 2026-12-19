"""Deterministic local router for Skyfall. Unknown instructions are never executed."""
import re

from creator_commands import parse_creator_command


def _strip_quotes(text: str) -> str:
    cleaned = text.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {'"', "'"}:
        return cleaned[1:-1].strip()
    return cleaned


def _strip_trailing_punct(text: str) -> str:
    return text.rstrip(" \t.,;:!?")


def route_instruction(text: str):
    raw = (text or "").strip()
    low = _strip_trailing_punct(raw).casefold()

    if low in {"voice", "start voice input", "listen for a command"}:
        return {"action": "voice_input", "args": {}}

    if low in {"voice session", "start voice session", "hands free", "hands-free", "start hands-free voice",
               "start hands free voice", "start voice control"}:
        return {"action": "voice_session", "args": {}}
    if low in {"exit voice session", "exit voice", "stop listening"}:
        return {"action": "exit_voice", "args": {}}

    creator_route = parse_creator_command(raw)
    if creator_route:
        return creator_route

    if low in {"stop", "cancel", "abort", "emergency stop"}:
        return {"action": "stop", "args": {}}
    if low in {"list windows", "show windows", "list open windows"}:
        return {"action": "list_windows", "args": {}}
    if low in {"detect visual controls", "find visual controls", "detect buttons and icons"}:
        return {"action": "detect_visual_controls", "args": {}}

    match = re.match(r"^(?:inspect|observe)\s+app\s+(.+)$", raw, re.I)
    if match:
        return {"action": "inspect_app", "args": {"app": _strip_quotes(match.group(1))}}
    match = re.match(r"^focus\s+app\s+(.+)$", raw, re.I)
    if match:
        return {"action": "focus_app", "args": {"app": _strip_quotes(match.group(1))}}
    match = re.match(r"^analyze\s+screen\s+for\s+(.+)$", raw, re.I)
    if match:
        return {"action": "analyze_screen_for_app", "args": {"app": _strip_quotes(match.group(1))}}
    match = re.match(r"^detect\s+visual\s+controls\s+for\s+(.+)$", raw, re.I)
    if match:
        return {"action": "detect_visual_controls_for_app", "args": {"app": _strip_quotes(match.group(1))}}
    if low in {"analyze screen", "read screen", "understand screen"}:
        return {"action": "analyze_screen", "args": {}}
    match = re.match(r"^capture\s+screen\s+for\s+(.+)$", raw, re.I)
    if match:
        return {"action": "capture_screen_for_app", "args": {"app": _strip_quotes(match.group(1))}}

    match = re.match(r'^type text "([^"]*)" in (.+)$', raw, re.I)
    if match:
        return {"action": "type_text", "args": {"text": match.group(1), "app": _strip_quotes(match.group(2))}}
    match = re.match(r"^press keys ([A-Za-z0-9+ ]+) in (.+)$", raw, re.I)
    if match:
        return {"action": "press_keys", "args": {"keys": match.group(1).strip(), "app": _strip_quotes(match.group(2))}}
    match = re.match(r"^scroll (up|down)(?: (\d+))? in (.+)$", raw, re.I)
    if match:
        return {"action": "scroll", "args": {"direction": match.group(1).casefold(), "amount": int(match.group(2) or 3), "app": _strip_quotes(match.group(3))}}
    match = re.match(r'^click text "([^"]*)" in (.+)$', raw, re.I)
    if match:
        return {"action": "click_ocr_text", "args": {"text": match.group(1), "app": _strip_quotes(match.group(2))}}
    match = re.match(r"^click point (\d+)\s*,\s*(\d+) in (.+)$", raw, re.I)
    if match:
        return {"action": "click_point", "args": {"x": int(match.group(1)), "y": int(match.group(2)), "app": _strip_quotes(match.group(3))}}

    match = re.match(r"""^click\s+control\s+(?P<q>["'])(?P<target>.*?)(?P=q)\s+in\s+(?P<app>.+?)\s+expect(?:ing)?\s+text\s+(?P<expected>.+)$""", raw, re.I)
    if match:
        return {"action": "click_control_expect_text", "args": {
            "target": match.group("target").strip(),
            "app": _strip_quotes(match.group("app")),
            "expected_text": _strip_quotes(match.group("expected")),
        }}
    match = re.match(r"""^click\s+control\s+(?P<q>["'])(?P<target>.*?)(?P=q)\s+in\s+(?P<app>.+)$""", raw, re.I)
    if match:
        return {"action": "click_control_in_app", "args": {
            "target": match.group("target").strip(), "app": _strip_quotes(match.group("app")),
        }}
    match = re.match(r"^click control (.+?) in (.+)$", raw, re.I)
    if match:
        return {"action": "click_control_in_app", "args": {
            "target": _strip_quotes(match.group(1)), "app": _strip_quotes(match.group(2)),
        }}
    if low in {"inspect window", "observe window", "inspect active window"}:
        return {"action": "inspect_window", "args": {}}
    if low in {"capture screen", "take screen capture", "observe screen"}:
        return {"action": "capture_screen", "args": {}}
    match = re.match(r"^click control\s+(.+)$", raw, re.I)
    if match:
        return {"action": "click_control", "args": {"target": _strip_quotes(match.group(1))}}

    # Resolve the well-known app alias before the generic "open file ..." pattern.
    if re.match(r"^(?:open|launch|start)\s+(?:the\s+)?file\s+explorer$", raw, re.I):
        return {"action": "open_app", "args": {"target": "file explorer"}}
    match = re.match(r"^(?:open|show)\s+(?:(?:a|the)\s+)?(folder|file)(?:\s+(?:named|called))?\s+(.+)$", raw, re.I)
    if match:
        kind = match.group(1).casefold()
        target = _strip_quotes(match.group(2))
        if not target.endswith(("\\", "/")):
            target = target.rstrip(" \t;,")
        return {"action": "open_path", "args": {"target": target, "expected_kind": kind}}
    match = re.match(r"^(?:open|visit)\s+(https?://\S+)\s*$", raw, re.I)
    if match:
        return {"action": "open_url", "args": {"target": _strip_quotes(match.group(1)).rstrip(".,;:!?")}}
    match = re.match(r"^(?:search files for|find files named)\s+(.+)$", raw, re.I)
    if match:
        return {"action": "search_files", "args": {"target": _strip_trailing_punct(_strip_quotes(match.group(1)))}}
    match = re.match(r"^(?:open|launch|start)\s+(?:the\s+)?(.+)$", raw, re.I)
    if match:
        return {"action": "open_app", "args": {"target": _strip_trailing_punct(_strip_quotes(match.group(1)))}}
    return {"action": "unknown", "args": {}}
