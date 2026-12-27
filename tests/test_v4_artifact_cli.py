from pathlib import Path

from skyfall_v4 import _print_artifacts


class _ArtifactState:
    def __init__(self, records):
        self.records = records

    def list_artifacts(self, _plan_id):
        return self.records


class _Session:
    def __init__(self, workspace_root, records):
        self.workspace_root = workspace_root
        self.state_store = _ArtifactState(records)


def test_print_artifacts_displays_registered_files_and_skips_paths_outside_workspace(tmp_path, capsys):
    plan_id = "artifact-task"
    plan_root = tmp_path / "workspaces" / plan_id
    plan_root.mkdir(parents=True)
    valid = plan_root / "research" / "search" / "results.md"
    valid.parent.mkdir(parents=True)
    valid.write_text("# Search results\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("do not disclose", encoding="utf-8")

    session = _Session(tmp_path / "workspaces", [
        {"relative_path": "research/search/results.md", "size_bytes": valid.stat().st_size},
        {"relative_path": "../outside.txt", "size_bytes": outside.stat().st_size},
        {"relative_path": "missing.txt", "size_bytes": 10},
    ])
    _print_artifacts(session, plan_id)
    output = capsys.readouterr().out
    assert str(valid.resolve()) in output
    assert "outside.txt" not in output
    assert "missing.txt" not in output


def test_print_artifacts_is_silent_when_no_artifacts_exist(tmp_path, capsys):
    session = _Session(tmp_path / "workspaces", [])
    _print_artifacts(session, "empty-task")
    assert capsys.readouterr().out == ""


def test_print_artifacts_handles_unavailable_state_store(tmp_path, capsys):
    class BrokenState:
        def list_artifacts(self, _plan_id):
            raise RuntimeError("database unavailable")
    session = _Session(tmp_path / "workspaces", [])
    session.state_store = BrokenState()
    _print_artifacts(session, "artifact-task")
    output = capsys.readouterr().out
    assert "Workspace artifact listing unavailable (RuntimeError)" in output


def test_print_artifacts_rejects_path_traversal_plan_id(tmp_path, capsys):
    session = _Session(tmp_path / "workspaces", [
        {"relative_path": "somewhere.txt", "size_bytes": 1},
    ])
    _print_artifacts(session, "../escape")
    assert "could not be resolved safely" in capsys.readouterr().out
