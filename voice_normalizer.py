"""Turn spoken English / Hindi / Hinglish into the router's canonical commands.

Pure Python with no side effects, so it is easy to test. It never executes anything:
unknown phrases are returned unchanged and the deterministic router then rejects them.
"""
from __future__ import annotations

import difflib
import re
import unicodedata

WAKE_WORD = "skyfall"
EXIT_VOICE_COMMAND = "exit voice session"

_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")
_TRAILING = " \t\r\n.,;:!?\u0964\"'`"

_PREFIX_FILLERS = re.compile(
    r"^(?:(?:hey|hi|hello|ok|okay|please|kindly|kripya|zara|mujhe|meri|mere|"
    r"can you|could you|would you|will you|i want you to|i want to|i would like to|"
    r"go ahead and|ab)\s+)+",
    re.IGNORECASE,
)
_SUFFIX_FILLERS = re.compile(r"(?:\s+(?:please|kripya|for me|thanks|thank you|na|yaar))+$", re.IGNORECASE)

_SPOKEN_APP_FIXES = {
    "note pad": "notepad", "note-pad": "notepad", "windows explorer": "file explorer",
    "files": "file explorer", "v s code": "vs code", "vscode": "vs code",
    "visual studio": "visual studio code", "calc": "calculator", "chrome browser": "chrome",
    "google chrome": "chrome", "microsoft edge": "edge",
}
_APP_HINDI = {
    "नोटपैड": "notepad", "क्रोम": "chrome", "गूगल क्रोम": "chrome", "कैलकुलेटर": "calculator",
    "पेंट": "paint", "एज": "edge", "डिस्कॉर्ड": "discord", "स्पॉटिफाई": "spotify",
    "ब्लेंडर": "blender", "फाइल एक्सप्लोरर": "file explorer", "वीएस कोड": "vs code",
    "डाउनलोड्स": "downloads", "डाउनलोड": "downloads", "डॉक्यूमेंट्स": "documents",
    "डेस्कटॉप": "desktop",
}

_OPEN_ROMAN = (r"(?:kholo|kholiye|kholie|khol do|khol dijiye|khol dijie|kholna|chalu karo|chalu kijiye|"
               r"chalao|chalayein|shuru karo|start karo|launch karo|open karo|open kar do)")
_OPEN_DEVA = r"(?:खोलो|खोलिए|खोल दो|खोल दीजिए|चालू करो|चलाओ|शुरू करो|ओपन करो)"
_SEARCH_ROMAN = (r"(?:dhundo|dhoondo|dhundho|dhundh do|dhoondh do|khojo|khoj do|talash karo|"
                 r"search karo|search kar do|find karo)")
_SEARCH_DEVA = r"(?:ढूंढो|ढूँढो|ढूंढ दो|खोजो|सर्च करो)"

_STOP_WORDS = {
    "stop", "halt", "abort", "cancel", "emergency", "ruko", "rukiye", "ruk", "roko", "bas",
    "रुको", "रुकिए", "रोको", "बस",
}
_STOP_PHRASES = ("band karo", "band kar do", "बंद करो", "stop it", "stop stop")
_NO_WORDS = {"no", "nope", "nah", "dont", "don't", "never", "nahi", "nahin", "nai", "mat", "na",
             "नहीं", "नही", "मत"}
_YES_WORDS = {"yes", "yeah", "yep", "yup", "sure", "confirm", "confirmed", "okay", "ok", "affirmative",
              "haan", "han", "haa", "ha", "haanji", "theek", "thik", "ji", "हाँ", "हां", "जी", "ठीक"}
_YES_PHRASES = ("go ahead", "do it", "theek hai", "thik hai", "ठीक है", "ji haan", "जी हाँ", "जी हां")
_APPROVE_WORDS = {"approve", "approved", "manzoor", "manjoor", "मंज़ूर", "मंजूर"}

_WAKE_VARIANTS = {"skyfell", "skyfal", "skyfel", "skyfull", "skifall", "scifall", "skyfoul",
                  "स्काईफॉल", "स्काईफाल", "स्काइफॉल"}

_NUMBER_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "to": 2, "too": 2, "for": 4, "won": 1, "ate": 8,
    "shunya": 0, "ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5,
    "chhe": 6, "chhah": 6, "che": 6, "saat": 7, "aath": 8, "nau": 9,
    "शून्य": 0, "एक": 1, "दो": 2, "तीन": 3, "चार": 4, "पांच": 5, "पाँच": 5, "छह": 6, "छः": 6,
    "सात": 7, "आठ": 8, "नौ": 9,
}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
         "eighty": 80, "ninety": 90}


def clean_text(text: str) -> str:
    value = unicodedata.normalize("NFKC", text or "").translate(_DEVANAGARI_DIGITS)
    value = " ".join(value.split()).strip(_TRAILING)
    return value


def _tokens(text: str):
    return re.findall(r"[\w\u0900-\u097F']+", clean_text(text).casefold())


def _strip_fillers(text: str) -> str:
    previous = None
    while previous != text:
        previous = text
        text = _PREFIX_FILLERS.sub("", text).strip()
        text = _SUFFIX_FILLERS.sub("", text).strip(_TRAILING)
    return text


# --------------------------------------------------------------------------- wake word
def strip_wake_word(text: str, wake: str = WAKE_WORD):
    """Return (heard_wake_word, remaining_text). Tolerates 'sky fall', 'skyfell', 'स्काईफॉल'."""
    cleaned = clean_text(text)
    words = cleaned.split()
    if not words:
        return False, ""
    candidates = [(1, words[0]), (2, "".join(words[:2]) if len(words) >= 2 else "")]
    for count, joined in candidates:
        if not joined:
            continue
        probe = re.sub(r"[^\w\u0900-\u097F]", "", joined.casefold())
        ratio = difflib.SequenceMatcher(None, probe, wake).ratio()
        if probe in _WAKE_VARIANTS or probe == wake or ratio >= 0.80:
            rest = " ".join(words[count:]).lstrip(",:- ").strip()
            return True, rest
    return False, cleaned


# --------------------------------------------------------------------------- yes / no / stop
def classify_reply(text: str) -> str:
    """'stop' | 'no' | 'yes' | 'unknown'. Stop and no always beat yes (fail closed)."""
    cleaned = clean_text(text).casefold()
    tokens = set(_tokens(cleaned))
    if tokens & _STOP_WORDS or any(phrase in cleaned for phrase in _STOP_PHRASES):
        return "stop"
    if tokens & _NO_WORDS:
        return "no"
    if tokens & _YES_WORDS or any(phrase in cleaned for phrase in _YES_PHRASES):
        return "yes"
    return "unknown"


def is_stop_phrase(text: str) -> bool:
    return classify_reply(text) == "stop"


def has_approve_word(text: str) -> bool:
    return bool(set(_tokens(text)) & _APPROVE_WORDS)


def _digits_from_tokens(tokens, limit: int):
    digits, index = "", 0
    while index < len(tokens) and len(digits) < limit:
        token = tokens[index]
        if token.isdigit():
            digits += token
        elif token in _TENS:
            value = _TENS[token]
            if index + 1 < len(tokens) and _NUMBER_WORDS.get(tokens[index + 1], 99) < 10:
                value += _NUMBER_WORDS[tokens[index + 1]]
                index += 1
            digits += str(value)
        elif token in _NUMBER_WORDS and _NUMBER_WORDS[token] <= 10:
            digits += str(_NUMBER_WORDS[token])
        index += 1
    return digits


def extract_code(text: str, length: int = 2):
    """Pull a spoken digit code ('four seven', '47', 'forty seven', 'char saat') out of text."""
    tokens = [t for t in _tokens(text) if t not in {"approve", "approved", "code", "is"}]
    digits = _digits_from_tokens(tokens, length)
    return digits if len(digits) == length else None


def extract_choice(text: str, maximum: int):
    """Parse 'two', '2', 'number three', 'दो'. Returns 1..maximum or None; 'cancel' -> 0."""
    cleaned = clean_text(text).casefold()
    if classify_reply(cleaned) in {"stop", "no"} or "cancel" in cleaned:
        return 0
    tokens = _tokens(cleaned)
    digits = _digits_from_tokens(tokens, 2)
    if digits and 1 <= int(digits) <= maximum:
        return int(digits)
    return None


# --------------------------------------------------------------------------- commands
_ENGLISH_ROOTS = re.compile(
    r"^(?:open|launch|start|visit|show|search files for|find files named|list|inspect|observe|focus|"
    r"analy[sz]e|capture|click|type|press|scroll|detect|voice|stop|make|video|exit|quit|read)\b",
    re.IGNORECASE,
)


def _fix_app(name: str) -> str:
    key = name.strip().casefold()
    return _SPOKEN_APP_FIXES.get(key, name.strip())


def _open_command(subject: str) -> str:
    subject = subject.strip()
    subject = _APP_HINDI.get(subject, subject)
    match = re.match(r"^(?:the\s+)?(.+?)\s+(?:folder|directory)$", subject, re.IGNORECASE)
    if match:
        return f"open folder {_APP_HINDI.get(match.group(1), match.group(1)).strip()}"
    if re.match(r"^(?:downloads|documents|desktop|pictures|videos|music)$", subject, re.IGNORECASE):
        return f"open folder {subject}"
    return f"open {_fix_app(subject)}"


def is_exit_voice(text: str) -> bool:
    cleaned = clean_text(text).casefold()
    if cleaned == EXIT_VOICE_COMMAND:
        return True
    return bool(re.search(
        r"\b(?:exit|leave|end|quit|stop)\s+(?:the\s+)?(?:voice|listening)(?:\s+(?:session|mode|control))?\b"
        r"|\bstop\s+listening\b|\bgo\s+to\s+sleep\b|\bvoice\s+band\s+kar(?:o|\s+do)\b"
        r"|\bsunna\s+band\s+kar(?:o|\s+do)\b|वॉइस\s+बंद\s+करो|सुनना\s+बंद\s+करो",
        cleaned,
    ))


def to_command(text: str) -> str:
    """Best-effort rewrite into a router command. Unknown text is returned cleaned, not guessed."""
    cleaned = _strip_fillers(clean_text(text))
    if not cleaned:
        return ""
    low = cleaned.casefold()

    if is_exit_voice(low):
        return EXIT_VOICE_COMMAND

    # Stop phrases (single words handled exactly so "stop the video" is not a stop command).
    if low in {"ruko", "rukiye", "ruk jao", "ruk ja", "roko", "rok do", "bas", "bas karo", "band karo",
               "band kar do", "stop karo", "emergency stop", "रुको", "रुकिए", "रोको", "बस", "बंद करो"}:
        return "stop"

    # Hindi (Devanagari) and Hinglish
    match = re.match(rf"^(?P<x>.+?)\s+(?:को\s+)?{_OPEN_DEVA}$", cleaned)
    if match:
        return _open_command(match.group("x"))
    match = re.match(rf"^(?P<x>.+?)\s+(?:को\s+)?{_SEARCH_DEVA}$", cleaned)
    if match:
        return f"search files for {match.group('x').strip()}"
    match = re.match(rf"^(?P<x>.+?)\s+(?:ko\s+)?{_OPEN_ROMAN}$", cleaned, re.IGNORECASE)
    if match:
        return _open_command(match.group("x"))
    match = re.match(rf"^(?P<x>.+?)\s+(?:file\s+)?(?:ko\s+)?{_SEARCH_ROMAN}$", cleaned, re.IGNORECASE)
    if match:
        return f"search files for {match.group('x').strip()}"
    if re.match(r"^(?:windows|khuli windows|open windows)\s+(?:dikhao|dikha do|dikhaiye|batao)$", low):
        return "list windows"
    if re.match(r"^screen\s+(?:padho|padh do|read karo)$", low):
        return "analyze screen"

    # Natural English rewrites (only when not already a canonical command)
    match = re.match(r"^(?:open|show)\s+(?:the\s+|my\s+)?(.+?)\s+(?:folder|directory)$", cleaned, re.IGNORECASE)
    if match:
        return f"open folder {match.group(1).strip()}"
    match = re.match(r"^(?:open|launch|start)\s+(?:the\s+)?(.+)$", cleaned, re.IGNORECASE)
    if match and not re.match(r"^(?:folder|file|https?://)", match.group(1), re.IGNORECASE):
        return f"open {_fix_app(match.group(1))}"
    if re.match(r"^(?:read|analy[sz]e)\s+(?:the\s+|my\s+)?screen$|^what(?:'s| is)\s+on\s+(?:my\s+|the\s+)?screen$", low):
        return "analyze screen"
    if re.match(r"^(?:what|which)\s+windows\s+are\s+open$|^list\s+(?:my\s+)?windows$", low):
        return "list windows"
    if not re.match(r"^(?:search files for|find files named)\b", low):
        match = re.match(r"^(?:search\s+for|look\s+for|find)\s+(?:my\s+|the\s+)?(.+?)(?:\s+files?)?$", cleaned, re.IGNORECASE)
        if match and not _ENGLISH_ROOTS.match(match.group(1)):
            return f"search files for {match.group(1).strip()}"
    return cleaned


def speakable_summary(action: str, result: str, max_chars: int = 220) -> str:
    """A short, privacy-safe sentence to read aloud. Never reads OCR/UI text back."""
    first = {
        "analyze_screen": "I read the screen. The details are in the console.",
        "analyze_screen_for_app": "I read that window. The details are in the console.",
        "inspect_window": "I inspected the window. The details are in the console.",
        "inspect_app": "I inspected that app. The details are in the console.",
        "list_windows": "I listed the open windows in the console.",
        "capture_screen": "I captured the window in memory only.",
        "capture_screen_for_app": "I captured that window in memory only.",
        "detect_visual_controls": "I looked for visual controls. The details are in the console.",
        "detect_visual_controls_for_app": "I looked for visual controls. The details are in the console.",
    }.get(action)
    if first:
        return first
    text = " ".join(str(result or "").split())
    text = re.sub(r"[A-Za-z]:\\[^\s]+", lambda m: m.group(0).rsplit("\\", 1)[-1], text)  # drop folders from paths
    return text[:max_chars] or "Done."
