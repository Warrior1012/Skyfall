"""M8a tests for workspace-confined V3 creator adapters."""
from pathlib import Path

import creator
import creator_common

from orchestrator.contracts import SkillSpec
from orchestrator.skills.base import CancellationToken, ExecutionContext, SkillRuntimeRegistry
from orchestrator.skills.creator_skill import (
    build_creator_skill_specs, register_creator_skills,
)
from orchestrator.registry import SkillRegistry
from orchestrator.workspace import Workspace


def runtime_bundle():
    registry=SkillRegistry(build_creator_skill_specs())
    registry.freeze()
    runtime=SkillRuntimeRegistry(registry)
    register_creator_skills(runtime)
    runtime.freeze()
    return registry,runtime


def context(tmp_path, name="creator-task"):
    workspace=Workspace(tmp_path/"workspaces",name,min_free_disk_bytes=0)
    return ExecutionContext(
        plan_id=name,node_id="make",workspace=workspace,
        cancellation=CancellationToken(),policy_receipt=object(),
    )


def test_creator_specs_are_registered_with_safe_output_contracts():
    specs=build_creator_skill_specs()
    names={spec.name for spec in specs}
    assert len(names)==9
    assert "creator_html_page" in names
    assert "creator_blender_character" in names
    assert all(spec.outputs for spec in specs)
    assert next(s for s in specs if s.name=="creator_html_page").side_effect.value=="workspace_write"
    assert next(s for s in specs if s.name=="creator_blender_character").side_effect.value=="process_exec"


def test_html_creator_output_is_confined_to_task_workspace(tmp_path,monkeypatch):
    registry,runtime=runtime_bundle()
    ctx=context(tmp_path)
    observed={}
    def fake_run(action,args,*,stop_check=None,opener=None):
        assert action=="html_page"
        assert args["preview"] is False
        stop_check()
        root=creator_common.creator_root()
        observed["root"]=root
        output=root/"html"/"index.html"
        output.parent.mkdir(parents=True,exist_ok=True)
        output.write_text("<h1>offline</h1>",encoding="utf-8")
        return {"result":"Created offline page.","verification":"passed","details":{"output":str(output)}}
    monkeypatch.setattr(creator,"run",fake_run)
    binding=runtime.get("creator_html_page")
    outputs=binding.execute(ctx,{"template":"landing","title":"Test","tagline":"Hello","accent":"#ff3b30"})
    assert outputs["artifact"]=="creator/html/index.html"
    assert outputs["summary"]=="Created offline page."
    assert observed["root"]==ctx.workspace.root/"creator"
    assert binding.verify(ctx,{},outputs) is True
    assert ctx.workspace.read_bytes(outputs["artifact"])==b"<h1>offline</h1>"


def test_video_adapter_accepts_only_workspace_artifacts(tmp_path,monkeypatch):
    registry,runtime=runtime_bundle()
    ctx=context(tmp_path)
    source=ctx.workspace.write_bytes("input/video.mp4",b"fake video")
    seen={}
    def fake_run(action,args,*,stop_check=None,opener=None):
        assert action=="video_trim"
        assert Path(args["path"]).resolve()==source.absolute_path.resolve()
        stop_check()
        target=creator_common.creator_root()/"video"/"trim.mp4"
        target.parent.mkdir(parents=True,exist_ok=True)
        target.write_bytes(b"fake output")
        return {"result":"Trim complete","verification":"passed","details":{"output":str(target)}}
    monkeypatch.setattr(creator,"run",fake_run)
    binding=runtime.get("creator_video_trim")
    outputs=binding.execute(ctx,{"source":"input/video.mp4","start":"0","end":"1"})
    assert outputs["artifact"]=="creator/video/trim.mp4"
    assert binding.verify(ctx,{},outputs) is True


def test_blender_adapter_returns_three_verified_workspace_artifacts(tmp_path,monkeypatch):
    registry,runtime=runtime_bundle()
    ctx=context(tmp_path)
    def fake_run(action,args,*,stop_check=None,opener=None):
        assert action=="blender_character"
        assert args["open"] is False
        folder=creator_common.creator_root()/"blender"/"Bolt"
        folder.mkdir(parents=True,exist_ok=True)
        outputs={}
        for name,content in [("Bolt.blend",b"blend"),("Bolt.glb",b"glTFdata"),("Bolt_preview.png",b"png")]:
            p=folder/name
            p.write_bytes(content)
            outputs[name]=p
        return {"result":"Built Bolt.","verification":"passed","details":{"folder":str(folder)}}
    monkeypatch.setattr(creator,"run",fake_run)
    binding=runtime.get("creator_blender_character")
    outputs=binding.execute(ctx,{"template":"robot","name":"Bolt","color":"blue"})
    assert set(outputs)=={"blend","glb","preview","summary"}
    assert binding.verify(ctx,{},outputs) is True
    assert ctx.workspace.describe(outputs["blend"]).size_bytes==5


def test_creator_output_root_override_is_context_local_and_restored(tmp_path):
    original=creator_common._CREATOR_ROOT_OVERRIDE.get()
    first=tmp_path/"one"
    second=tmp_path/"two"
    with creator_common.scoped_creator_root(first):
        assert creator_common.creator_root()==first.resolve()
        with creator_common.scoped_creator_root(second):
            assert creator_common.creator_root()==second.resolve()
        assert creator_common.creator_root()==first.resolve()
    assert creator_common._CREATOR_ROOT_OVERRIDE.get() is original


def test_video_info_returns_summary_without_artifact_output(tmp_path,monkeypatch):
    registry,runtime=runtime_bundle()
    ctx=context(tmp_path)
    def fake_run(action,args,*,stop_check=None,opener=None):
        assert action=="video_info"
        stop_check()
        return {"result":"clip.mp4: 4.0 s, 1280x720, with audio",
                "verification":"passed","details":{"duration":4.0,"width":1280,"height":720}}
    monkeypatch.setattr(creator,"run",fake_run)
    binding=runtime.get("creator_video_info")
    # A real workspace artifact is required even for read-only media inspection.
    source=ctx.workspace.write_bytes("input/clip.mp4",b"small input")
    outputs=binding.execute(ctx,{"source":"input/clip.mp4"})
    assert outputs["summary"].startswith("clip.mp4")
    assert set(outputs)=={"summary"}
    assert binding.verify(ctx,{},outputs) is True


def test_creator_output_that_exceeds_workspace_quota_is_removed(tmp_path,monkeypatch):
    registry,runtime=runtime_bundle()
    workspace=Workspace(
        tmp_path/"workspaces","creator-task",min_free_disk_bytes=0,
        quota_bytes=8,max_artifact_bytes=8,
    )
    ctx=ExecutionContext(
        plan_id="creator-task",node_id="make",workspace=workspace,
        cancellation=CancellationToken(),policy_receipt=object(),
    )
    def fake_run(action,args,*,stop_check=None,opener=None):
        target=creator_common.creator_root()/"html"/"oversized.html"
        target.parent.mkdir(parents=True,exist_ok=True)
        target.write_text("this is longer than quota",encoding="utf-8")
        return {"result":"Created page","verification":"passed","details":{"output":str(target)}}
    monkeypatch.setattr(creator,"run",fake_run)
    binding=runtime.get("creator_html_page")
    import pytest
    with pytest.raises(Exception,match="workspace per-artifact limit"):
        binding.execute(ctx,{"template":"landing","title":"Test"})
    assert workspace.list_artifacts()==()


def test_v4_scoped_executable_override_must_match_expected_name(tmp_path,monkeypatch):
    from creator_common import CreatorError
    valid=tmp_path/"ffmpeg.exe"
    valid.write_bytes(b"not executed by this test")
    wrong=tmp_path/"not_ffmpeg.exe"
    wrong.write_bytes(b"not executed by this test")
    monkeypatch.setenv("SKYFALL_FFMPEG",str(valid))
    with creator_common.scoped_creator_root(tmp_path/"workspace"):
        assert Path(creator_common.find_executable("SKYFALL_FFMPEG",("ffmpeg",))) == valid.resolve()
        monkeypatch.setenv("SKYFALL_FFMPEG",str(wrong))
        import pytest
        with pytest.raises(CreatorError,match="approved executable names"):
            creator_common.find_executable("SKYFALL_FFMPEG",("ffmpeg",))


def test_creator_quota_failure_does_not_delete_preexisting_artifacts(tmp_path,monkeypatch):
    registry,runtime=runtime_bundle()
    workspace=Workspace(
        tmp_path/"workspaces","creator-task",min_free_disk_bytes=0,
        quota_bytes=32,max_artifact_bytes=16,
    )
    ctx=ExecutionContext(
        plan_id="creator-task",node_id="make",workspace=workspace,
        cancellation=CancellationToken(),policy_receipt=object(),
    )
    existing=workspace.write_bytes("creator/keep.txt",b"kept")
    def fake_run(action,args,*,stop_check=None,opener=None):
        target=creator_common.creator_root()/"html"/"oversized.html"
        target.parent.mkdir(parents=True,exist_ok=True)
        target.write_bytes(b"x"*20)
        return {"result":"Created page","verification":"passed","details":{"output":str(target)}}
    monkeypatch.setattr(creator,"run",fake_run)
    binding=runtime.get("creator_html_page")
    import pytest
    with pytest.raises(Exception,match="per-artifact limit"):
        binding.execute(ctx,{"template":"landing","title":"Test"})
    assert workspace.read_bytes(existing.relative_path)==b"kept"
    assert [a.relative_path for a in workspace.list_artifacts()]==["creator/keep.txt"]
