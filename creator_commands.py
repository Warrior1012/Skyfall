"""Command grammar for the V3 creator tools. Pure parsing: nothing here touches disk or runs programs.

Examples (quotes are optional for titles, which makes these easy to speak):
    video info "C:\\clips\\a.mp4"
    video trim "C:\\clips\\a.mp4" from 00:00:05 to 00:00:20
    video audio "C:\\clips\\a.mp4"          video vertical "..."       video compress "..."
    video frame "C:\\clips\\a.mp4" at 00:00:03
    make html landing My Launch Page tagline Fast and private accent #ff3b30 and preview
    make thumbnail iPad mini vs Mac mini tagline Which one to buy accent #0a84ff image "C:\\pics\\cut.png"
    make blender character robot named Bolt color blue and open
Anything that does not match exactly is rejected (returns None), never guessed.
"""
from __future__ import annotations

import re

_QUOTES = str.maketrans({"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'"})
HTML_TEMPLATES = ("landing", "portfolio", "links")
BLENDER_TEMPLATES = {"robot": "robot", "hero": "hero", "knight": "hero", "creature": "creature", "slime": "creature"}
_VIDEO_SIMPLE = {"info": "video_info", "audio": "video_audio", "vertical": "video_vertical",
                 "compress": "video_compress"}


def _tokens(raw: str):
    found = re.findall(r'"[^"]*"|\'[^\']*\'|\S+', (raw or "").translate(_QUOTES))
    return [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t for t in found]


def _is_flag_at(tokens, index, flag_keywords):
    return (tokens[index].casefold() == "and" and index + 1 < len(tokens)
            and tokens[index + 1].casefold() in flag_keywords)


def _split_title(tokens, keywords, flag_keywords=()):
    """Title = every word up to the first option keyword (an 'and' only counts before a flag)."""
    for index, token in enumerate(tokens):
        if token.casefold() in keywords or _is_flag_at(tokens, index, flag_keywords):
            return " ".join(tokens[:index]), tokens[index:]
    return " ".join(tokens), []


def _options(tokens, value_keywords, flag_keywords):
    """Parse 'keyword value words...' pairs and 'and <flag>' suffixes; reject anything else."""
    options, flags, index = {}, set(), 0
    while index < len(tokens):
        word = tokens[index].casefold()
        if _is_flag_at(tokens, index, flag_keywords):
            flags.add(tokens[index + 1].casefold())
            index += 2
        elif word in value_keywords:
            index += 1
            collected = []
            while (index < len(tokens) and tokens[index].casefold() not in value_keywords
                   and not _is_flag_at(tokens, index, flag_keywords)):
                collected.append(tokens[index])
                index += 1
            if not collected:
                return None, None
            options[value_keywords[word]] = " ".join(collected)
        else:
            return None, None
    return options, flags


def parse_creator_command(raw: str):
    tokens = _tokens(raw)
    if len(tokens) < 2:
        return None
    head = tokens[0].casefold()

    if head == "video":
        sub = tokens[1].casefold()
        if sub == "extract" and len(tokens) == 4 and tokens[2].casefold() == "audio":
            return {"action": "video_audio", "args": {"target": tokens[3], "path": tokens[3]}}
        if sub in _VIDEO_SIMPLE and len(tokens) == 3:
            return {"action": _VIDEO_SIMPLE[sub], "args": {"target": tokens[2], "path": tokens[2]}}
        if sub == "trim" and len(tokens) == 7 and tokens[3].casefold() == "from" and tokens[5].casefold() == "to":
            return {"action": "video_trim", "args": {
                "target": tokens[2], "path": tokens[2], "start": tokens[4], "end": tokens[6]}}
        if sub == "frame" and len(tokens) == 5 and tokens[3].casefold() == "at":
            return {"action": "video_frame", "args": {"target": tokens[2], "path": tokens[2], "at": tokens[4]}}
        return None

    if head in {"make", "create", "build"}:
        kind = tokens[1].casefold()
        rest = tokens[2:]
        if kind == "html" and rest and rest[0].casefold() in HTML_TEMPLATES:
            template = rest[0].casefold()
            title, tail = _split_title(rest[1:], {"tagline", "accent"}, {"preview"})
            options, flags = _options(tail, {"tagline": "tagline", "accent": "accent"}, {"preview"})
            if options is None or not title:
                return None
            return {"action": "html_page", "args": {
                "target": title, "template": template, "title": title,
                "tagline": options.get("tagline", ""), "accent": options.get("accent", "#ff3b30"),
                "preview": "preview" in flags}}
        if kind == "thumbnail":
            title, tail = _split_title(rest, {"tagline", "accent", "image"})
            options, _flags = _options(tail, {"tagline": "tagline", "accent": "accent", "image": "image"}, set())
            if options is None or not title:
                return None
            return {"action": "make_thumbnail", "args": {
                "target": title, "title": title, "tagline": options.get("tagline", ""),
                "accent": options.get("accent", "#ff3b30"), "image": options.get("image", "")}}
        if kind == "blender":
            if rest and rest[0].casefold() == "character":
                rest = rest[1:]
            if not rest or rest[0].casefold() not in BLENDER_TEMPLATES:
                return None
            template = BLENDER_TEMPLATES[rest[0].casefold()]
            tail = rest[1:]
            if tail and tail[0].casefold() == "character":
                tail = tail[1:]
            options, flags = _options(
                tail, {"named": "name", "name": "name", "color": "color", "colour": "color"}, {"open"})
            if options is None:
                return None
            return {"action": "blender_character", "args": {
                "target": template, "template": template, "name": options.get("name", template.title()),
                "color": options.get("color", ""), "open": "open" in flags}}
    return None
