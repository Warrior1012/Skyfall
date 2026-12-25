"""Optional NVIDIA-SMI VRAM probe for the single-slot GPU manager.

Supports both free-only integer probes (legacy) and validated free/total
VramMeasurement probes. When nvidia-smi is absent, optional_* returns None so
the GPU manager enforces only its configured reservation ceiling and never
reports a reservation ceiling as a real VRAM measurement.
"""

from __future__ import annotations

import shutil
import subprocess

from .gpu import GpuUnavailableError, MAX_SUPPORTED_VRAM_MB, VramMeasurement


def nvidia_smi_vram_measurement(executable: str | None = None) -> VramMeasurement:
    """Return validated free and total MiB on GPU 0 using a bounded no-shell call."""
    command = executable or shutil.which("nvidia-smi")
    if not command:
        raise GpuUnavailableError("nvidia-smi is not installed or not available on PATH.")
    try:
        completed = subprocess.run(
            [
                command,
                "--id=0",
                "--query-gpu=memory.free,memory.total",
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
    if not lines:
        raise GpuUnavailableError("nvidia-smi returned an empty VRAM measurement.")
    parts = [part.strip() for part in lines[0].split(",")]
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise GpuUnavailableError("nvidia-smi returned an invalid free/total VRAM value.")
    free_mb = int(parts[0])
    total_mb = int(parts[1])
    return VramMeasurement(free_mb=free_mb, total_mb=total_mb, measured=True)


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
    if value < 0 or value > MAX_SUPPORTED_VRAM_MB:
        raise GpuUnavailableError("nvidia-smi free-VRAM value is outside the supported range.")
    return value


def optional_nvidia_smi_measurement_probe():
    """Return a live free/total VramMeasurement probe when nvidia-smi exists, else None."""
    executable = shutil.which("nvidia-smi")
    if not executable:
        return None

    def probe() -> VramMeasurement:
        return nvidia_smi_vram_measurement(executable)

    return probe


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


__all__ = [
    "nvidia_smi_free_vram_mb",
    "nvidia_smi_vram_measurement",
    "optional_nvidia_smi_measurement_probe",
    "optional_nvidia_smi_probe",
]
