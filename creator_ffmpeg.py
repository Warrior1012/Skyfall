"""FFmpeg workflows: info, trim, extract audio, vertical (Reels/Shorts), compress, still frame.

Every operation reads one validated media file and writes one NEW file under the Skyfall
creator folder. FFmpeg runs without a shell, with a fixed argument list, no overwrite (-n),
a timeout, and a cooperative stop. Results are verified by probing the output.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from creator_common import (
    CreatorError, find_executable, format_timestamp, parse_timestamp, png_dimensions,
    run_bounded, run_bounded_output, unique_output, validate_input_file,
)

MEDIA_EXTS = frozenset({".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v",
                        ".mp3", ".wav", ".m4a", ".flac", ".aac", ".ogg"})
VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"})
MAX_INPUT_BYTES = 8 * 1024 ** 3
ENCODE_TIMEOUT = 1800
_WINDOWS_CANDIDATES = (
    r"%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe",
    r"%ProgramFiles%\ffmpeg\bin\ffmpeg.exe",
    r"C:\ffmpeg\bin\ffmpeg.exe",
    r"%ProgramData%\chocolatey\bin\ffmpeg.exe",
    r"%USERPROFILE%\scoop\shims\ffmpeg.exe",
)
_BASE = ["-nostdin", "-hide_banner", "-loglevel", "error", "-n"]


def find_ffmpeg() -> str:
    found = find_executable("SKYFALL_FFMPEG", ("ffmpeg",), _WINDOWS_CANDIDATES)
    if not found:
        raise CreatorError(
            "FFmpeg was not found. Install it (winget install Gyan.FFmpeg) and restart Skyfall, "
            "or set SKYFALL_FFMPEG to ffmpeg.exe."
        )
    return found


_ENCODER_CACHE: dict[str, str] = {}
# A real encoder row looks like " V....D h264_nvenc   NVIDIA NVENC H.264 encoder (codec h264)".
_NVENC_ROW = re.compile(r"^\s*V\S*\s+h264_nvenc\b", re.MULTILINE)


def _encoders(ffmpeg: str) -> str:
    """FFmpeg prints `-encoders` on STDOUT (not stderr). Failures are never cached."""
    cached = _ENCODER_CACHE.get(ffmpeg)
    if cached is not None:
        return cached
    try:
        code, stdout, _stderr = run_bounded_output([ffmpeg, "-hide_banner", "-encoders"], timeout=30)
    except CreatorError:
        return ""
    if code != 0 or not stdout.strip():
        return ""
    _ENCODER_CACHE[ffmpeg] = stdout
    return stdout


def has_nvenc(ffmpeg: str) -> bool:
    return bool(_NVENC_ROW.search(_encoders(ffmpeg)))


def probe(ffmpeg: str, path: Path, stop_check=None) -> dict:
    """Read duration / size / streams by parsing `ffmpeg -i` output (no ffprobe needed)."""
    _code, text = run_bounded([ffmpeg, "-hide_banner", "-nostdin", "-i", str(path)], timeout=60, stop_check=stop_check)
    duration = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    video = re.search(r"Video:.*?\b(\d{2,5})x(\d{2,5})\b", text)
    audio = "Audio:" in text
    if not duration and not video and not audio:
        raise CreatorError("FFmpeg could not read that file as media.")
    seconds = None
    if duration:
        seconds = int(duration.group(1)) * 3600 + int(duration.group(2)) * 60 + float(duration.group(3))
    return {
        "duration": seconds,
        "width": int(video.group(1)) if video else None,
        "height": int(video.group(2)) if video else None,
        "has_video": bool(video),
        "has_audio": audio,
    }


def _video_attempts(ffmpeg: str, crf: int, cq: int):
    """Preferred encoder first (NVENC if present and allowed), then libx264 as a safe fallback."""
    choice = (os.environ.get("SKYFALL_VIDEO_ENCODER") or "auto").strip().casefold()
    x264 = ("libx264", ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p"])
    nvenc = ("h264_nvenc", ["-c:v", "h264_nvenc", "-preset", "p5", "-cq", str(cq), "-b:v", "0", "-pix_fmt", "yuv420p"])
    if choice == "libx264":
        return [x264]
    if choice == "h264_nvenc":
        return [nvenc, x264]
    return [nvenc, x264] if has_nvenc(ffmpeg) else [x264]


def _remove_partial_output(out: Path, *, retries: int = 30, delay_s: float = 0.1) -> bool:
    """Remove a cancelled encoder's output, retrying transient Windows file locks."""
    for attempt in range(retries):
        try:
            out.unlink(missing_ok=True)
            return True
        except PermissionError:
            if attempt + 1 == retries:
                return False
            time.sleep(delay_s)
    return False


def _encode(ffmpeg, build_args, out: Path, attempts, stop_check):
    last_error = ""
    for name, vargs in attempts:
        try:
            code, err = run_bounded([ffmpeg, *build_args(vargs), str(out)], timeout=ENCODE_TIMEOUT, stop_check=stop_check)
        except BaseException as original:
            # On Windows the OS can keep an encoder's output handle alive briefly
            # after process-tree termination. Retry cleanup without masking Ctrl+C
            # or the caller's cancellation exception.
            if not _remove_partial_output(out):
                try:
                    original.add_note("Skyfall could not remove the partial FFmpeg output because it remained locked.")
                except Exception:
                    pass
            raise
        if code == 0 and out.exists() and out.stat().st_size > 0:
            return name
        if not _remove_partial_output(out):
            raise CreatorError("FFmpeg failed and its partial output remained locked; no new encode was started.")
        last_error = (err.strip().splitlines() or ["unknown error"])[-1][:200]
    raise CreatorError(f"FFmpeg could not create the file ({last_error}).")


def _done(message: str, out: Path, verification: str, **details) -> dict:
    return {"result": f"{message}\nSaved: {out}", "verification": verification,
            "details": {"output": str(out), **details}}


def video_info(path_text: str, *, stop_check=None) -> dict:
    ffmpeg = find_ffmpeg()
    source = validate_input_file(path_text, MEDIA_EXTS, kind="media file", max_bytes=MAX_INPUT_BYTES)
    info = probe(ffmpeg, source, stop_check)
    parts = [f"{source.name}: {info['duration']:.1f} s" if info["duration"] else source.name]
    if info["has_video"]:
        parts.append(f"{info['width']}x{info['height']}")
    parts.append("with audio" if info["has_audio"] else "no audio")
    return {"result": ", ".join(parts), "verification": "passed", "details": {k: v for k, v in info.items()}}


def video_trim(path_text: str, start_text: str, end_text: str, *, stop_check=None) -> dict:
    ffmpeg = find_ffmpeg()
    source = validate_input_file(path_text, VIDEO_EXTS, kind="video", max_bytes=MAX_INPUT_BYTES)
    start, end = parse_timestamp(start_text), parse_timestamp(end_text)
    if end <= start:
        raise CreatorError("The end time must be after the start time.")
    info = probe(ffmpeg, source, stop_check)
    if info["duration"] is not None:
        if start >= info["duration"]:
            raise CreatorError("The start time is after the end of the video.")
        end = min(end, info["duration"])
    length = end - start
    out = unique_output("video", source.stem + "_trim", ".mp4")

    def build(vargs):
        return [*_BASE, "-ss", format_timestamp(start), "-i", str(source), "-t", format_timestamp(length),
                *vargs, "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"]

    encoder = _encode(ffmpeg, build, out, _video_attempts(ffmpeg, 20, 23), stop_check)
    got = probe(ffmpeg, out, stop_check)["duration"]
    ok = got is not None and abs(got - length) <= 0.75
    return _done(f"Trimmed {format_timestamp(start)} to {format_timestamp(end)} ({length:.1f} s, {encoder}).", out,
                 "passed" if ok else "failed", requested_seconds=round(length, 3), actual_seconds=got, encoder=encoder)


def video_audio(path_text: str, *, stop_check=None) -> dict:
    ffmpeg = find_ffmpeg()
    source = validate_input_file(path_text, MEDIA_EXTS, kind="media file", max_bytes=MAX_INPUT_BYTES)
    if not probe(ffmpeg, source, stop_check)["has_audio"]:
        raise CreatorError("That file has no audio track.")
    out = unique_output("video", source.stem + "_audio", ".m4a")
    _encode(ffmpeg, lambda _v: [*_BASE, "-i", str(source), "-vn", "-c:a", "aac", "-b:a", "192k"],
            out, [("aac", [])], stop_check)
    info = probe(ffmpeg, out, stop_check)
    ok = info["has_audio"] and not info["has_video"]
    return _done("Extracted the audio track.", out, "passed" if ok else "failed", duration=info["duration"])


def video_vertical(path_text: str, *, stop_check=None) -> dict:
    ffmpeg = find_ffmpeg()
    source = validate_input_file(path_text, VIDEO_EXTS, kind="video", max_bytes=MAX_INPUT_BYTES)
    out = unique_output("video", source.stem + "_vertical", ".mp4")
    vf = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1"

    def build(vargs):
        return [*_BASE, "-i", str(source), "-vf", vf, *vargs, "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"]

    encoder = _encode(ffmpeg, build, out, _video_attempts(ffmpeg, 21, 24), stop_check)
    info = probe(ffmpeg, out, stop_check)
    ok = (info["width"], info["height"]) == (1080, 1920)
    return _done(f"Converted to 1080x1920 vertical, centre-cropped ({encoder}).", out,
                 "passed" if ok else "failed", width=info["width"], height=info["height"], encoder=encoder)


def video_compress(path_text: str, *, stop_check=None) -> dict:
    ffmpeg = find_ffmpeg()
    source = validate_input_file(path_text, VIDEO_EXTS, kind="video", max_bytes=MAX_INPUT_BYTES)
    before = probe(ffmpeg, source, stop_check)
    out = unique_output("video", source.stem + "_small", ".mp4")

    def build(vargs):
        return [*_BASE, "-i", str(source), "-vf", "scale=-2:'min(1080,ih)'", *vargs,
                "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart"]

    encoder = _encode(ffmpeg, build, out, _video_attempts(ffmpeg, 28, 30), stop_check)
    after = probe(ffmpeg, out, stop_check)
    same_length = (before["duration"] is None or after["duration"] is None
                   or abs(before["duration"] - after["duration"]) <= 1.0)
    old_size, new_size = source.stat().st_size, out.stat().st_size
    saved = round(100 * (1 - new_size / old_size)) if old_size else 0
    return _done(f"Compressed: {old_size / 1e6:.1f} MB to {new_size / 1e6:.1f} MB ({saved}% smaller, {encoder}).", out,
                 "passed" if same_length else "failed", old_bytes=old_size, new_bytes=new_size, encoder=encoder)


def video_frame(path_text: str, at_text: str, *, stop_check=None) -> dict:
    ffmpeg = find_ffmpeg()
    source = validate_input_file(path_text, VIDEO_EXTS, kind="video", max_bytes=MAX_INPUT_BYTES)
    at = parse_timestamp(at_text)
    info = probe(ffmpeg, source, stop_check)
    if info["duration"] is not None and at >= info["duration"]:
        raise CreatorError("That time is after the end of the video.")
    out = unique_output("video", f"{source.stem}_frame", ".png")
    _encode(ffmpeg, lambda _v: [*_BASE, "-ss", format_timestamp(at), "-i", str(source), "-frames:v", "1"],
            out, [("png", [])], stop_check)
    dims = png_dimensions(out)
    return _done(f"Saved the frame at {format_timestamp(at)}.", out, "passed" if dims else "failed",
                 width=dims[0] if dims else None, height=dims[1] if dims else None)
