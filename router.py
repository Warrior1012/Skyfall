"""Deterministic local router for Skydive-Lite V1.1. Unknown instructions are not executed."""
import re


def _strip_quotes(text: str) -> str:
    cleaned = text.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {'"', "'"}:
        return cleaned[1:-1].strip()
    return cleaned


def _strip_trailing_punct(text: str) -> str:
    # Preserve trailing backslash for drive roots such as C:\
    return text.rstrip(" \\t.,;:!?")


def route_instruction(text: str):
    raw = (text or "").strip()
    low = _strip_trailing_punct(raw).casefold()

    if low in {"stop", "cancel", "abort", "emergency stop"}:
        return {"action": "stop", "args": {}}

    match = re.match(
        r"^(?:open|show)\\s+(?:(?:a|the)\\s+)?(folder|file)(?:\\s+(?:named|called))?\\s+(.+)$",
        raw,
        flags=re.IGNORECASE,
    )
    if match:
        kind = match.group(1).casefold()
        target = _strip_quotes(match.group(2))
        if not target.endswith(("\\\\", "/")):
            target = target.rstrip(" \\t;,")
        return {"action": "open_path", "args": {"target": target, "expected_kind": kind}}

    match = re.match(r"^(?:open|visit)\\s+(https?://\\S+)\\s*$", raw, flags=re.IGNORECASE)
    if match:
        url = _strip_quotes(match.group(1)).rstrip(".,;:!?")
        return {"action": "open_url", "args": {"target": url}}

    match = re.match(r"^(?:search files for|find files named)\\s+(.+)$", raw, flags=re.IGNORECASE)
    if match:
        query = _strip_trailing_punct(_strip_quotes(match.group(1)))
        return {"action": "search_files", "args": {"target": query}}

    match = re.match(r"^(?:open|launch|start)\\s+(?:the\\s+)?(.+)$", raw, flags=re.IGNORECASE)
    if match:
        app = _strip_trailing_punct(_strip_quotes(match.group(1)))
        return {"action": "open_app", "args": {"target": app}}
    return {"action": "unknown", "args": {}}
