"""M7 tests for the one-slot GPU reservation and model cleanup lifecycle."""
import pytest

from orchestrator.contracts import RiskLevel, SideEffect, SkillSpec
from orchestrator.executor import Executor
from orchestrator.gpu import (
    GpuBudgetError, GpuBusyError, GpuCleanupError,
    GpuCleanupPendingError, GpuLeaseManager, GpuUnavailableError,
)
from orchestrator.policy import PolicyGate
from orchestrator.planning import validate_plan_json
from orchestrator.registry import SkillRegistry, RegistryError
from orchestrator.skills.base import SkillRuntimeRegistry
from orchestrator.state import StateStore
from orchestrator.workspace import Workspace


def test_gpu_lease_is_single_slot_and_released_on_context_exit():
    manager=GpuLeaseManager(max_reserved_vram_mb=4608)
    with manager.acquire("task-1","node-1",requested_vram_mb=4096) as lease:
        assert manager.active_lease == lease.info
        with pytest.raises(GpuBusyError):
            manager.acquire("task-2","node-2",requested_vram_mb=512)
    assert manager.active_lease is None
    assert lease.released
    with manager.acquire("task-2","node-2",requested_vram_mb=512):
        assert manager.active_lease is not None


def test_gpu_budget_and_runtime_probe_are_enforced():
    manager=GpuLeaseManager(max_reserved_vram_mb=4096,vram_probe=lambda:2048)
    with pytest.raises(GpuBudgetError,match="configured reservation"):
        manager.acquire("task","node",requested_vram_mb=4608)
    with pytest.raises(GpuBudgetError,match="currently reported"):
        manager.acquire("task","node",requested_vram_mb=3072)


def test_gpu_probe_errors_fail_closed():
    manager=GpuLeaseManager(vram_probe=lambda: (_ for _ in ()).throw(OSError("no driver")))
    with pytest.raises(GpuUnavailableError,match="probe failed"):
        manager.acquire("task","node",requested_vram_mb=512)


def test_model_unloaders_run_in_reverse_order_on_release():
    calls=[]
    manager=GpuLeaseManager()
    manager.register_unloader("ollama",lambda:calls.append("ollama"))
    manager.register_unloader("whisper",lambda:calls.append("whisper"))
    manager.acquire("task","node",requested_vram_mb=1024).release()
    assert calls==["whisper","ollama"]


def test_failed_unload_blocks_new_gpu_work_until_cleanup_retry():
    calls={"attempts":0}
    def unload():
        calls["attempts"]+=1
        if calls["attempts"]==1:
            raise OSError("model still busy")
    manager=GpuLeaseManager()
    manager.register_unloader("local_model",unload)
    lease=manager.acquire("task","node",requested_vram_mb=512)
    with pytest.raises(GpuCleanupError):
        lease.release()
    assert lease.released
    assert manager.active_lease is None
    assert manager.cleanup_errors
    with pytest.raises(GpuCleanupPendingError):
        manager.acquire("next","node",requested_vram_mb=512)
    manager.retry_cleanup()
    assert manager.cleanup_errors==()
    with manager.acquire("next","node",requested_vram_mb=512):
        pass


def test_gpu_skill_requires_manager_and_receives_lease(tmp_path):
    registry=SkillRegistry([
        SkillSpec(
            "gpu_task",1,"GPU task.",outputs=(),base_risk=RiskLevel.L1_AUTO,
            side_effect=SideEffect.NONE,requires_gpu=True,gpu_memory_mb=512,
        )
    ])
    registry.freeze()
    plan=validate_plan_json(
        '{"version":1,"nodes":[{"id":"gpu","skill":"gpu_task","params":{}}]}',registry
    )
    store=StateStore(tmp_path/"state.db")
    store.create_plan(plan,plan_id="gpu-plan",registry=registry)
    policy=PolicyGate(registry,store)
    runtime=SkillRuntimeRegistry(registry)
    seen=[]
    runtime.register(
        "gpu_task",1,
        execute=lambda ctx,params:(seen.append(ctx.gpu_lease is not None) or {}),
    )
    runtime.freeze()
    workspace=Workspace(tmp_path/"workspaces","gpu-plan",min_free_disk_bytes=0)
    blocked=Executor(registry,store,policy,runtime).run(
        plan,plan_id="gpu-plan",workspace=workspace,
    )
    assert blocked.status=="blocked"
    assert not seen

    plan2=validate_plan_json(
        '{"version":1,"nodes":[{"id":"gpu","skill":"gpu_task","params":{}}]}',registry
    )
    store2=StateStore(tmp_path/"state2.db")
    store2.create_plan(plan2,plan_id="gpu-plan-2",registry=registry)
    manager=GpuLeaseManager(max_reserved_vram_mb=1024)
    executor=Executor(registry,store2,PolicyGate(registry,store2),runtime,gpu_manager=manager)
    workspace2=Workspace(tmp_path/"workspaces2","gpu-plan-2",min_free_disk_bytes=0)
    result=executor.run(plan2,plan_id="gpu-plan-2",workspace=workspace2)
    assert result.status=="completed"
    assert seen==[True]
    assert manager.active_lease is None


def test_gpu_memory_contract_is_versioned_and_required_for_gpu_skills():
    bad_spec=SkillSpec("bad_gpu",1,"Bad",requires_gpu=True,gpu_memory_mb=0)
    assert bad_spec.requires_gpu is True and bad_spec.gpu_memory_mb == 0
    with pytest.raises(RegistryError,match="at least 128 MiB"):
        SkillRegistry([bad_spec])
    first=SkillRegistry([SkillSpec("gpu_task",1,"GPU",requires_gpu=True,gpu_memory_mb=512)])
    second=SkillRegistry([SkillSpec("gpu_task",1,"GPU",requires_gpu=True,gpu_memory_mb=1024)])
    first.freeze(); second.freeze()
    assert first.digest != second.digest


def test_sensitive_output_flag_changes_registry_digest():
    from orchestrator.contracts import OutputSpec, ValueType
    plain=SkillRegistry([SkillSpec("read_item",1,"Read",outputs=(OutputSpec("text",ValueType.STRING,sensitive=False),))])
    private=SkillRegistry([SkillSpec("read_item",1,"Read",outputs=(OutputSpec("text",ValueType.STRING,sensitive=True),))])
    plain.freeze(); private.freeze()
    assert plain.digest != private.digest
