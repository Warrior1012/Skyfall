"""Optional NVIDIA-SMI free-VRAM probe for the single-slot GPU manager."""

from __future__ import annotations

import shutil
import subprocess

from .gpu import GpuUnavailableError


def nvidia_smi_free_vram_mb(executable: str | None = None) -> int:
    """Return free MiB on GPU 0 using a bounded, no-shell nvidia-smi call."""
    command = executable or shutil.which("nvidia-smi")
    if not command:
        raise GpuUnavailableError("nvidia-smi is not installed or not available on PATH.")
    try:
        completed = subprocess.run(
            [
                command,
                "--id=0",
                "--query-gpu=memory.free",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise GpuUnavailableError("nvidia-smi VRAM probe failed or timed out.") from None
    if completed.returncode != 0:
        raise GpuUnavailableError("nvidia-smi returned a non-zero status.")
    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    if not lines or not lines[0].isdigit():
        raise GpuUnavailableError("nvidia-smi returned an invalid free-VRAM value.")
    value = int(lines[0])
    if value < 0 or value > 1024 * 1024:
        raise GpuUnavailableError("nvidia-smi free-VRAM value is outside the supported range.")
    return value


def optional_nvidia_smi_probe():
    """Return a live VRAM probe when nvidia-smi exists, otherwise None.

    None means the GPU manager enforces only its configured reservation ceiling
    and must not claim that actual free VRAM has been measured.
    """
    executable = shutil.which("nvidia-smi")
    if not executable:
        return None

    def probe() -> int:
        return nvidia_smi_free_vram_mb(executable)

    return probe


__all__ = ["nvidia_smi_free_vram_mb", "optional_nvidia_smi_probe"]
