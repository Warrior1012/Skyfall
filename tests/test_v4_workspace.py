"""M2 tests for confined workspaces and atomic artifact storage."""
import os

import pytest

from orchestrator.workspace import Workspace, WorkspaceError, _relative_parts


def workspace(tmp_path, **kwargs):
    return Workspace(tmp_path / "workspaces", "task-001", min_free_disk_bytes=0, **kwargs)


@pytest.mark.parametrize("bad", [
    "", "../secret.txt", r"..\secret.txt", "/etc/passwd", r"C:\Windows\win.ini",
    r"\\server\share\secret.txt", "notes.txt:secret", "CON.txt", "folder/../secret.txt",
    "trailing.", "trailing ", "NUL", "COM1.txt",
])
def test_relative_paths_reject_traversal_and_windows_special_names(bad):
    with pytest.raises(WorkspaceError):
        _relative_parts(bad)


def test_write_read_and_describe_artifact(tmp_path):
    ws = workspace(tmp_path)
    artifact = ws.write_bytes("notes/output.txt", b"Skyfall V4")
    assert artifact.size_bytes == len(b"Skyfall V4")
    assert len(artifact.sha256) == 64
    assert ws.read_bytes("notes/output.txt") == b"Skyfall V4"
    assert ws.describe("notes/output.txt").sha256 == artifact.sha256
    assert [item.relative_path for item in ws.list_artifacts()] == ["notes/output.txt"]


def test_artifact_write_never_overwrites_without_explicit_flag(tmp_path):
    ws = workspace(tmp_path)
    ws.write_bytes("result.txt", b"first")
    with pytest.raises(WorkspaceError, match="already exists"):
        ws.write_bytes("result.txt", b"second")
    assert ws.read_bytes("result.txt") == b"first"
    updated = ws.write_bytes("result.txt", b"second", overwrite=True)
    assert ws.read_bytes("result.txt") == b"second"
    assert updated.size_bytes == 6


def test_workspace_quota_and_per_file_limit(tmp_path):
    ws = workspace(tmp_path, quota_bytes=10, max_artifact_bytes=8)
    ws.write_bytes("one.bin", b"12345678")
    with pytest.raises(WorkspaceError, match="quota"):
        ws.write_bytes("two.bin", b"123")
    with pytest.raises(WorkspaceError, match="per-file"):
        ws.write_bytes("large.bin", b"123456789")


def test_free_disk_floor_is_enforced(tmp_path, monkeypatch):
    ws = Workspace(
        tmp_path / "workspaces", "task-002",
        min_free_disk_bytes=1000, quota_bytes=4096, max_artifact_bytes=2048,
    )
    monkeypatch.setattr("orchestrator.workspace.shutil.disk_usage", lambda _path: type("Usage", (), {"free": 500})())
    with pytest.raises(WorkspaceError, match="Insufficient free disk"):
        ws.write_bytes("artifact.bin", b"content")


def test_existing_or_created_symlink_inside_workspace_is_rejected(tmp_path):
    ws = workspace(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (ws.root / "linked").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable in this environment.")
    with pytest.raises(WorkspaceError, match="symlinks|reparse"):
        ws.safe_path("linked/secret.txt")


def test_workspace_isolated_by_task_id(tmp_path):
    first = Workspace(tmp_path / "workspaces", "task-001", min_free_disk_bytes=0)
    second = Workspace(tmp_path / "workspaces", "task-002", min_free_disk_bytes=0)
    first.write_bytes("same.txt", b"one")
    second.write_bytes("same.txt", b"two")
    assert first.read_bytes("same.txt") == b"one"
    assert second.read_bytes("same.txt") == b"two"


def test_read_size_limit_is_enforced(tmp_path):
    ws = workspace(tmp_path, max_artifact_bytes=100)
    ws.write_bytes("file.bin", b"12345")
    with pytest.raises(WorkspaceError, match="read size"):
        ws.read_bytes("file.bin", max_bytes=2)


def test_existing_task_workspace_requires_explicit_reuse(tmp_path):
    base = tmp_path / "workspaces"
    Workspace(base, "task-001", min_free_disk_bytes=0)
    with pytest.raises(WorkspaceError, match="reuse must be explicit"):
        Workspace(base, "task-001", min_free_disk_bytes=0)
    resumed = Workspace(base, "task-001", min_free_disk_bytes=0, reuse_existing=True)
    assert resumed.root.name == "task-001"


def test_read_size_limit_type_is_validated(tmp_path):
    ws = workspace(tmp_path)
    ws.write_bytes("file.txt", b"hello")
    with pytest.raises(WorkspaceError, match="non-negative integer"):
        ws.read_bytes("file.txt", max_bytes="2")
