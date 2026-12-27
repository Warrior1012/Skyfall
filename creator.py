"""Dispatcher for the V3 creator tools. Each handler returns {"result", "verification", "details"}."""
from __future__ import annotations

import os
import webbrowser

import creator_blender
import creator_ffmpeg
import creator_html
from creator_common import CreatorError

CREATOR_ACTIONS = frozenset({
    "video_info", "video_trim", "video_audio", "video_vertical", "video_compress", "video_frame",
    "html_page", "make_thumbnail", "blender_character",
})


def _open_with_default_app(path: str):
    starter = getattr(os, "startfile", None)
    if starter:
        starter(path)
    else:  # non-Windows (tests, future ports)
        webbrowser.open(path)


def run(action: str, args: dict, *, stop_check=None, opener=_open_with_default_app) -> dict:
    path = args.get("path", "")
    if action == "video_info":
        return creator_ffmpeg.video_info(path, stop_check=stop_check)
    if action == "video_trim":
        return creator_ffmpeg.video_trim(path, args.get("start", ""), args.get("end", ""), stop_check=stop_check)
    if action == "video_audio":
        return creator_ffmpeg.video_audio(path, stop_check=stop_check)
    if action == "video_vertical":
        return creator_ffmpeg.video_vertical(path, stop_check=stop_check)
    if action == "video_compress":
        return creator_ffmpeg.video_compress(path, stop_check=stop_check)
    if action == "video_frame":
        return creator_ffmpeg.video_frame(path, args.get("at", ""), stop_check=stop_check)
    if action == "html_page":
        return creator_html.make_html(args, stop_check=stop_check)
    if action == "make_thumbnail":
        return creator_html.render_thumbnail(args, stop_check=stop_check)
    if action == "blender_character":
        return creator_blender.build_character(args, stop_check=stop_check, opener=opener if args.get("open") else None)
    raise CreatorError("Unsupported creator action.")
