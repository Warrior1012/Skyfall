"""Real-FFmpeg cancellation and timeout behaviour (verified manually during the V3 audit; locked in here)."""
import os
import shutil
import subprocess

import pytest

import creator_common as common
import creator_ffmpeg as ffmpeg
from creator_common import CreatorError
from safety import SafetyError

FFMPEG = shutil.which("ffmpeg")
pytestmark = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg is not installed")


@pytest.fixture(scope="module")
def long_clip(tmp_path_factory):
    """60 s of noisy 1080p: long enough that an encode is still running when we cancel it."""
    path = tmp_path_factory.mktemp("clips") / "skyfall_cancel_probe_clip.mp4"
    subprocess.run([FFMPEG, "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30:duration=60",
                    "-f", "lavfi", "-i", "sine=frequency=330:duration=60", "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "aac", "-shortest", str(path)], check=True)
    return path


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYFALL_CREATOR_DIR", str(tmp_path / "creator"))
    monkeypatch.delenv("SKYFALL_FFMPEG", raising=False)
    monkeypatch.setenv("SKYFALL_VIDEO_ENCODER", "libx264")       # deterministic CPU encode even on NVIDIA machines
    return tmp_path / "creator"


def ffmpeg_processes_using(marker: str):
    """Details of every process (other than this test run) whose command line mentions `marker`."""
    psutil = pytest.importorskip("psutil")
    found = []
    for proc in psutil.process_iter(["pid", "ppid", "name", "status", "cmdline"]):
        try:
            cmdline = proc.info["cmdline"] or []
            if proc.pid != os.getpid() and any(marker in (arg or "") for arg in cmdline):
                found.append((proc.info["pid"], proc.info["ppid"], proc.info["name"], proc.info["status"], " ".join(cmdline)[:120]))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return found


def outputs(folder):
    video = folder / "video"
    return sorted(p.name for p in video.glob("*")) if video.exists() else []


def test_stop_request_in_the_middle_of_a_real_encode(long_clip, folder):
    polls = {"n": 0}

    def stop():
        polls["n"] += 1
        if polls["n"] > 8:                       # ~1.2 s into a much longer encode
            raise SafetyError("E_SEC_02", "stopped")

    with pytest.raises(SafetyError):
        ffmpeg.video_compress(str(long_clip), stop_check=stop)
    assert ffmpeg_processes_using(long_clip.name) == [] and outputs(folder) == []


def test_timeout_in_the_middle_of_a_real_encode(long_clip, folder, monkeypatch):
    monkeypatch.setattr(ffmpeg, "ENCODE_TIMEOUT", 1.2)
    with pytest.raises(CreatorError, match="too long"):
        ffmpeg.video_vertical(str(long_clip))
    assert ffmpeg_processes_using(long_clip.name) == [] and outputs(folder) == []


def test_ctrl_c_in_the_middle_of_a_real_encode(long_clip, folder):
    polls = {"n": 0}

    def interrupt():
        polls["n"] += 1
        if polls["n"] > 8:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        ffmpeg.video_compress(str(long_clip), stop_check=interrupt)
    assert ffmpeg_processes_using(long_clip.name) == [] and outputs(folder) == []


def test_a_normal_job_still_works_after_cancelled_ones(long_clip, folder):
    result = ffmpeg.video_trim(str(long_clip), "0", "2")
    assert result["verification"] == "passed" and len(outputs(folder)) == 1


def test_run_bounded_cancels_real_ffmpeg_within_a_couple_of_seconds(long_clip):
    import time
    started = time.monotonic()
    ticks = {"n": 0}

    def stop():
        ticks["n"] += 1
        if ticks["n"] > 3:
            raise SafetyError("E_SEC_02", "stopped")

    with pytest.raises(SafetyError):
        common.run_bounded([FFMPEG, "-nostdin", "-loglevel", "error", "-i", str(long_clip), "-f", "null", "-"], timeout=60, stop_check=stop)
    assert time.monotonic() - started < 6.0
