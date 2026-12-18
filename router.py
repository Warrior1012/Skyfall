"""Deterministic local router for Skyfall V2. Unknown instructions are never executed."""
import re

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
    if low in {"stop", "cancel", "abort", "emergency stop"}:
        return {"action": "stop", "args": {}}
    if low in {"list windows", "show windows", "list open windows"}:
        return {"action": "list_windows", "args": {}}
    match = re.match(r"^(?:inspect|observe)\s+app\s+(.+)$", raw, flags=re.IGNORECASE)
    if match:
        return {"action": "inspect_app", "args": {"app": _strip_quotes(match.group(1))}}
    match = re.match(r"^focus\s+app\s+(.+)$", raw, flags=re.IGNORECASE)
    if match:
        return {"action": "focus_app", "args": {"app": _strip_quotes(match.group(1))}}
    match = re.match(r"^analyze\s+screen\s+for\s+(.+)$", raw, flags=re.IGNORECASE)
    if match:
        return {"action": "analyze_screen_for_app", "args": {"app": _strip_quotes(match.group(1))}}
    if low in {"analyze screen", "read screen", "understand screen"}:
        return {"action": "analyze_screen", "args": {}}
    match = re.match(r"^capture\s+screen\s+for\s+(.+)$", raw, flags=re.IGNORECASE)
    if match:
        return {"action": "capture_screen_for_app", "args": {"app": _strip_quotes(match.group(1))}}

    # New generic input actions. Text must be quoted to avoid ambiguous parsing.
    match = re.match(r'^type text "([^"]*)" in (.+)$', raw, flags=re.IGNORECASE)
    if match:
        return {"action": "type_text", "args": {"text": match.group(1), "app": _strip_quotes(match.group(2))}}
    match = re.match(r"^press keys ([A-Za-z0-9+ ]+) in (.+)$", raw, flags=re.IGNORECASE)
    if match:
        return {"action": "press_keys", "args": {"keys": match.group(1).strip(), "app": _strip_quotes(match.group(2))}}
    match = re.match(r"^scroll (up|down)(?: (\d+))? in (.+)$", raw, flags=re.IGNORECASE)
    if match:
        return {"action": "scroll", "args": {"direction": match.group(1).casefold(), "amount": int(match.group(2) or 3), "app": _strip_quotes(match.group(3))}}
    match = re.match(r'^click text "([^"]*)" in (.+)    if match:
        return {"action": "click_point", "args": {"x": int(match.group(1)), "y": int(match.group(2)), "app": _strip_quotes(match.group(3))}}

    # Quoted control names may themselves contain the word "in".
    match = re.match(
        r"""^click\s+control\s+(?P<quote>["'])(?P<target>.*?)(?P=quote)\s+in\s+(?P<app>.+?)\s+expect(?:ing)?\s+text\s+(?P<expected>.+)$""",
        raw, flags=re.IGNORECASE,
    )
    if match:
        return {
            "action": "click_control_expect_text",
            "args": {
                "target": match.group("target").strip(),
                "app": _strip_quotes(match.group("app")),
                "expected_text": _strip_quotes(match.group("expected")),
            },
        }
    match = re.match(
        r"""^click\s+control\s+(?P<quote>["'])(?P<target>.*?)(?P=quote)\s+in\s+(?P<app>.+)$""",
        raw, flags=re.IGNORECASE,
    )
    if match:
        return {
            "action": "click_control_in_app",
            "args": {
                "target": match.group("target").strip(),
                "app": _strip_quotes(match.group("app")),
            },
        }
    match = re.match(r"^click\s+control\s+(.+?)\s+in\s+(.+)$", raw, flags=re.IGNORECASE)
    if match:
        return {
            "action": "click_control_in_app",
            "args": {"target": _strip_quotes(match.group(1)), "app": _strip_quotes(match.group(2))},
        }
    if low in {"inspect window", "observe window", "inspect active window"}:
        return {"action": "inspect_window", "args": {}}
    if low in {"capture screen", "take screen capture", "observe screen"}:
        return {"action": "capture_screen", "args": {}}
    match = re.match(r"^click control\s+(.+)$", raw, flags=re.IGNORECASE)
    if match:
        return {"action": "click_control", "args": {"target": _strip_quotes(match.group(1))}}
    match = re.match(
        r"^(?:open|show)\s+(?:(?:a|the)\s+)?(folder|file)(?:\s+(?:named|called))?\s+(.+)$",
        raw, flags=re.IGNORECASE,
    )
    if match:
        kind = match.group(1).casefold()
        target = _strip_quotes(match.group(2))
        if not target.endswith(("\\", "/")):
            target = target.rstrip(" \t;,")
        return {"action": "open_path", "args": {"target": target, "expected_kind": kind}}
    match = re.match(r"^(?:open|visit)\s+(https?://\S+)\s*$", raw, flags=re.IGNORECASE)
    if match:
        url = _strip_quotes(match.group(1)).rstrip(".,;:!?")
        return {"action": "open_url", "args": {"target": url}}
    match = re.match(r"^(?:search files for|find files named)\s+(.+)$", raw, flags=re.IGNORECASE)
    if match:
        query = _strip_trailing_punct(_strip_quotes(match.group(1)))
        return {"action": "search_files", "args": {"target": query}}
    match = re.match(r"^(?:open|launch|start)\s+(?:the\s+)?(.+)$", raw, flags=re.IGNORECASE)
    if match:
        app = _strip_trailing_punct(_strip_quotes(match.group(1)))
        return {"action": "open_app", "args": {"target": app}}
    return {"action": "unknown", "args": {}}
, raw, flags=re.IGNORECASE)
    if match:
        return {"action": "click_ocr_text", "args": {"text": match.group(1), "app": _strip_quotes(match.group(2))}}
    match = re.match(r"^click point (\d+)\s*,\s*(\d+) in (.+)$", raw, flags=re.IGNORECASE)
    if match:
        return {"action": "click_point", "args": {"x": int(match.group(1)), "y": int(match.group(2)), "app": _strip_quotes(match.group(3))}}

    # Quoted control names may themselves contain the word "in".
    match = re.match(
        r"""^click\s+control\s+(?P<quote>["'])(?P<target>.*?)(?P=quote)\s+in\s+(?P<app>.+?)\s+expect(?:ing)?\s+text\s+(?P<expected>.+)$""",
        raw, flags=re.IGNORECASE,
    )
    if match:
        return {
            "action": "click_control_expect_text",
            "args": {
                "target": match.group("target").strip(),
                "app": _strip_quotes(match.group("app")),
                "expected_text": _strip_quotes(match.group("expected")),
            },
        }
    match = re.match(
        r"""^click\s+control\s+(?P<quote>["'])(?P<target>.*?)(?P=quote)\s+in\s+(?P<app>.+)$""",
        raw, flags=re.IGNORECASE,
    )
    if match:
        return {
            "action": "click_control_in_app",
            "args": {
                "target": match.group("target").strip(),
                "app": _strip_quotes(match.group("app")),
            },
        }
    match = re.match(r"^click\s+control\s+(.+?)\s+in\s+(.+)$", raw, flags=re.IGNORECASE)
    if match:
        return {
            "action": "click_control_in_app",
            "args": {"target": _strip_quotes(match.group(1)), "app": _strip_quotes(match.group(2))},
        }
    if low in {"inspect window", "observe window", "inspect active window"}:
        return {"action": "inspect_window", "args": {}}
    if low in {"capture screen", "take screen capture", "observe screen"}:
        return {"action": "capture_screen", "args": {}}
    match = re.match(r"^click control\s+(.+)$", raw, flags=re.IGNORECASE)
    if match:
        return {"action": "click_control", "args": {"target": _strip_quotes(match.group(1))}}
    match = re.match(
        r"^(?:open|show)\s+(?:(?:a|the)\s+)?(folder|file)(?:\s+(?:named|called))?\s+(.+)$",
        raw, flags=re.IGNORECASE,
    )
    if match:
        kind = match.group(1).casefold()
        target = _strip_quotes(match.group(2))
        if not target.endswith(("\\", "/")):
            target = target.rstrip(" \t;,")
        return {"action": "open_path", "args": {"target": target, "expected_kind": kind}}
    match = re.match(r"^(?:open|visit)\s+(https?://\S+)\s*$", raw, flags=re.IGNORECASE)
    if match:
        url = _strip_quotes(match.group(1)).rstrip(".,;:!?")
        return {"action": "open_url", "args": {"target": url}}
    match = re.match(r"^(?:search files for|find files named)\s+(.+)$", raw, flags=re.IGNORECASE)
    if match:
        query = _strip_trailing_punct(_strip_quotes(match.group(1)))
        return {"action": "search_files", "args": {"target": query}}
    match = re.match(r"^(?:open|launch|start)\s+(?:the\s+)?(.+)$", raw, flags=re.IGNORECASE)
    if match:
        app = _strip_trailing_punct(_strip_quotes(match.group(1)))
        return {"action": "open_app", "args": {"target": app}}
    return {"action": "unknown", "args": {}}
