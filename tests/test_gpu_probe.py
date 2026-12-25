import subprocess

import pytest

from orchestrator.gpu import GpuUnavailableError
from orchestrator.gpu_probe import nvidia_smi_free_vram_mb, optional_nvidia_smi_probe


def test_optional_probe_is_disabled_when_nvidia_smi_is_missing(monkeypatch):
    monkeypatch.setattr("orchestrator.gpu_probe.shutil.which", lambda name: None)
    assert optional_nvidia_smi_probe() is None


def test_nvidia_smi_probe_runs_without_shell_and_parses_free_vram(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout="4096\n", stderr="")

    monkeypatch.setattr("orchestrator.gpu_probe.subprocess.run", run)
    assert nvidia_smi_free_vram_mb("C:/Windows/System32/nvidia-smi.exe") == 4096
    command, kwargs = calls[0]
    assert command[0].endswith("nvidia-smi.exe")
    assert kwargs["shell"] is False
    assert kwargs["timeout"] == 3
    assert "--query-gpu=memory.free" in command


@pytest.mark.parametrize(
    "result",
    [
        subprocess.CompletedProcess([], 1, stdout="", stderr="failed"),
        subprocess.CompletedProcess([], 0, stdout="N/A\n", stderr=""),
        subprocess.CompletedProcess([], 0, stdout="", stderr=""),
    ],
)
def test_nvidia_smi_probe_fails_closed_on_invalid_output(monkeypatch, result):
    monkeypatch.setattr("orchestrator.gpu_probe.subprocess.run", lambda *a, **k: result)
    with pytest.raises(GpuUnavailableError):
        nvidia_smi_free_vram_mb("nvidia-smi")


def test_nvidia_smi_probe_fails_closed_on_timeout(monkeypatch):
    def run(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])
    monkeypatch.setattr("orchestrator.gpu_probe.subprocess.run", run)
    with pytest.raises(GpuUnavailableError, match="timed out"):
        nvidia_smi_free_vram_mb("nvidia-smi")
