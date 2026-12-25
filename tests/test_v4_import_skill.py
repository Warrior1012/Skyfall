"""M8c tests for safe local file import and typed artifact dataflow."""
import json

import pytest

from orchestrator.contracts import ParamRef, RiskLevel, SideEffect
from orchestrator.planning import validate_plan_json
from orchestrator.registry import SkillRegistry
from orchestrator.skills.base import CancellationToken, ExecutionContext, SkillRuntimeRegistry
from orchestrator.skills.creator_skill import build_creator_skill_specs
from orchestrator.skills.imports import ImportSkillError, import_skill_specs, register_import_skill
from orchestrator.workspace import Workspace, WorkspaceError
from tests.sensitive_helpers import bind_sensitive_values


def _runtime():
    registry = SkillRegistry(import_skill_specs())
    registry.freeze()
    runtime = SkillRuntimeRegistry(registry)
    register_import_skill(runtime)
    runtime.freeze()
    return registry, runtime


def _context(tmp_path, *, cancelled=False):
    workspace = Workspace(tmp_path / "workspaces", "import-task", min_free_disk_bytes=0)
    token = CancellationToken()
    if cancelled:
        token.cancel()
    return ExecutionContext(
        plan_id="import-task", node_id="import", workspace=workspace,
        cancellation=token, policy_receipt=object(),
    )


def test_workspace_import_streams_hashes_and_never_overwrites(tmp_path):
    source = tmp_path / "sample.mp4"
    source.write_bytes(b"video bytes" * 1000)
    workspace = Workspace(
        tmp_path / "workspaces", "stream-test",
        quota_bytes=100_000, max_artifact_bytes=50_000, min_free_disk_bytes=0,
    )
    artifact = workspace.import_file(source, "imports/source/source.mp4")
    assert artifact.size_bytes == source.stat().st_size
    assert artifact.sha256 == workspace.describe("imports/source/source.mp4").sha256
    assert workspace.read_bytes("imports/source/source.mp4") == source.read_bytes()
    with pytest.raises(WorkspaceError, match="already exists"):
        workspace.import_file(source, "imports/source/source.mp4")


def test_workspace_import_rejects_size_limit_before_copy(tmp_path):
    source = tmp_path / "large.mp4"
    source.write_bytes(b"123456")
    workspace = Workspace(
        tmp_path / "workspaces", "size-test",
        quota_bytes=100, max_artifact_bytes=5, min_free_disk_bytes=0,
    )
    with pytest.raises(WorkspaceError, match="size limit"):
        workspace.import_file(source, "large.mp4")


def test_workspace_import_rejects_relative_unc_and_directory_sources(tmp_path):
    workspace = Workspace(tmp_path / "workspaces", "bad-source", min_free_disk_bytes=0)
    with pytest.raises(WorkspaceError, match="absolute"):
        workspace.import_file("relative.mp4", "relative.mp4")
    with pytest.raises(WorkspaceError, match="Network"):
        workspace.import_file(r"\\server\share\movie.mp4", "movie.mp4")
    with pytest.raises(WorkspaceError, match="regular"):
        workspace.import_file(tmp_path, "directory.mp4")


def test_workspace_import_rejects_symlink_source(tmp_path):
    real = tmp_path / "real.mp4"
    real.write_bytes(b"video")
    link = tmp_path / "link.mp4"
    try:
        link.symlink_to(real)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable.")
    workspace = Workspace(tmp_path / "workspaces", "symlink-test", min_free_disk_bytes=0)
    with pytest.raises(WorkspaceError, match="symlinks|reparse"):
        workspace.import_file(link, "link.mp4")


def test_import_skill_creates_sensitive_artifact_and_is_explicit_l3(tmp_path, monkeypatch):
    from orchestrator.skills import imports as import_module
    monkeypatch.setattr(import_module, "_BLOCKED_PATH_PARTS", import_module._BLOCKED_PATH_PARTS - {"appdata"})
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"untrusted media content")
    registry, runtime = _runtime()
    spec = registry.get("workspace_import_file")
    assert spec.base_risk == RiskLevel.L3_EXPLICIT
    assert spec.side_effect == SideEffect.WORKSPACE_WRITE
    assert spec.reads_untrusted is True
    assert spec.idempotent is False
    assert spec.outputs[0].sensitive is True
    context = _context(tmp_path)
    secret_params = bind_sensitive_values(
        context, "workspace_import_file", source_path=str(source),
    )
    result = runtime.get("workspace_import_file").execute(context, secret_params)
    assert result["artifact"] == "imports/import/source.mp4"
    assert result["size_bytes"] == source.stat().st_size
    assert runtime.get("workspace_import_file").verify(context, {"source_path": str(source)}, result)


@pytest.mark.parametrize("name", [
    "C:/Users/test/.ssh/id_rsa",
    "C:/Users/test/AppData/Roaming/data.json",
    "C:/Windows/System32/drivers/etc/hosts.txt",
    "C:/Users/test/Downloads/passwords.txt",
])
def test_import_skill_blocks_protected_or_credential_paths(name):
    from orchestrator.skills.imports import _validate_source_path
    with pytest.raises(ImportSkillError):
        _validate_source_path(name)


def test_import_then_creator_plan_has_typed_artifact_reference():
    registry = SkillRegistry((*import_skill_specs(), *build_creator_skill_specs()))
    registry.freeze()
    raw = json.dumps({
        "version": 1,
        "objective": "Import a clip and create a vertical video",
        "nodes": [
            {"id": "import", "skill": "workspace_import_file",
             "params": {"source_path": "/safe/media/clip.mp4"}},
            {"id": "vertical", "skill": "creator_video_vertical",
             "depends_on": ["import"],
             "params": {"source": {"$ref": {"node": "import", "output": "artifact"}}}},
        ],
    })
    plan = validate_plan_json(raw, registry)
    reference = plan.ordered_nodes[1].params["source"]
    assert isinstance(reference, ParamRef)
    assert reference.from_node == "import"
    assert reference.output_name == "artifact"


def test_cancelled_import_does_not_copy(tmp_path):
    source = tmp_path / "clip.mp4"
    source.write_bytes(b"video")
    _, runtime = _runtime()
    context = _context(tmp_path, cancelled=True)
    secret_params = bind_sensitive_values(
        context, "workspace_import_file", source_path=str(source),
    )
    with pytest.raises(Exception):
        runtime.get("workspace_import_file").execute(context, secret_params)
    assert context.workspace.list_artifacts() == ()


def test_import_source_path_is_redacted_from_persisted_plan_history(tmp_path):
    source_path = str((tmp_path / "user" / "Downloads" / "clip.mp4").resolve())
    raw = json.dumps({
        "version": 1,
        "objective": "Import a local clip",
        "nodes": [{"id": "import", "skill": "workspace_import_file",
                   "params": {"source_path": source_path}}],
    })
    registry = SkillRegistry(import_skill_specs())
    registry.freeze()
    from orchestrator.state import StateStore
    plan = validate_plan_json(raw, registry)
    store = StateStore(tmp_path / "state.db", save_history=True)
    store.create_plan(plan, plan_id="import-path-redaction", registry=registry)
    params = json.loads(store.list_nodes("import-path-redaction")[0]["params_json"])
    assert params["source_path"] == "[redacted]"
    assert store.get_plan("import-path-redaction")["objective"] == "[redacted]"


