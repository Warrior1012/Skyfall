"""Composition root for the guided, local-first Skyfall V4 runtime."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from uuid import uuid4

from config import DB_PATH, DATA_DIR, load_config, validate_app_config
from db import Database
from llm_provider import LLMProvider
from safety import SafetyGate

from .contracts import ValidatedPlan
from .executor import ExecutionResult, Executor
from .gpu import GpuLeaseManager
from .gpu_probe import optional_nvidia_smi_measurement_probe
from .planner_llm import ConstrainedPlanner
from .policy import PolicyGate
from .recovery import RecoveryManager, RecoveryScan
from .registry import SkillRegistry
from .skills.base import CancellationToken, SkillRuntimeRegistry
from .skills.creator_skill import build_creator_skill_specs, register_creator_skills
from .skills.coding import coding_skill_specs, register_coding_skills
from .skills.deck import deck_skill_specs, register_deck_skill_bindings
from .skills.desktop import desktop_skill_specs, register_desktop_skills
from .skills.imports import import_skill_specs, register_import_skill
from .skills.research import research_skill_specs, register_research_skill
from .state import StateStore
from .workspace import Workspace
from .learning import LearningStore, LearningError
from .learning_reflection import LocalReflectionEngine


class V4AppError(RuntimeError):
    """The guided V4 runtime could not be configured or used safely."""


@dataclass(frozen=True)
class TaskProposal:
    """A validated proposal not yet persisted or executed."""
    plan_id: str
    validated_plan: ValidatedPlan

    @property
    def objective(self) -> str:
        return self.validated_plan.plan.objective


@dataclass(frozen=True)
class SkillSystem:
    registry: SkillRegistry
    runtime: SkillRuntimeRegistry


def build_skill_system(safety_gate, *, ollama_generate: Callable[..., str] | None = None) -> SkillSystem:
    """Build and freeze the registered creator, desktop and presentation bindings."""
    specs = (*import_skill_specs(), *build_creator_skill_specs(), *deck_skill_specs(), *desktop_skill_specs(), *research_skill_specs(), *coding_skill_specs())
    registry = SkillRegistry(specs)
    registry.freeze()
    runtime = SkillRuntimeRegistry(registry)
    register_creator_skills(runtime)
    register_deck_skill_bindings(runtime)
    register_desktop_skills(runtime, safety_gate)
    register_import_skill(runtime)
    register_research_skill(runtime, local_generator=ollama_generate)
    register_coding_skills(runtime, local_generator=ollama_generate)
    runtime.freeze()
    return SkillSystem(registry=registry, runtime=runtime)


class V4Session:
    """A single-user, local-first proposal and execution session."""

    def __init__(
        self, *, config, database: Database, state_store: StateStore,
        skill_system: SkillSystem, policy: PolicyGate, executor: Executor,
        planner: ConstrainedPlanner, recovery: RecoveryManager,
        workspace_root: str | Path,
        gpu_manager: GpuLeaseManager | None = None,
        learning_store: LearningStore | None = None,
    ):
        self.config = config
        self.database = database
        self.state_store = state_store
        self.registry = skill_system.registry
        self.runtime = skill_system.runtime
        self.policy = policy
        self.executor = executor
        self.planner = planner
        self.recovery = recovery
        self.workspace_root = Path(workspace_root).expanduser().absolute()
        self.gpu_manager = gpu_manager
        if learning_store is not None and not isinstance(learning_store, LearningStore):
            raise V4AppError("learning_store must be a LearningStore.")
        expected_learning_path = Path(state_store.path).expanduser().absolute()
        if learning_store is not None and learning_store.path != expected_learning_path:
            raise V4AppError("LearningStore must share the authoritative V4 StateStore database.")
        self.learning = learning_store or LearningStore(state_store)
        self.learning.bind_trusted_registry(self.registry)

    def set_learning_enabled(self, enabled: bool, *, confirmation: str) -> None:
        """Explicitly enable/disable SLE collection; disabled by default."""
        self.learning.set_enabled(enabled, confirmation=confirmation)

    def search_learning(self, *, task_kind: str | None = None, limit: int = 10):
        """Read existing structured episodes; new collection still requires opt-in."""
        return self.learning.search_episodes(task_kind=task_kind, limit=limit)

    def reflect_learning_episode(self, episode_id: str):
        """Run optional local-only reflection; results remain untrusted drafts."""
        engine = LocalReflectionEngine(self.learning, self.planner.generate_bounded_text)
        return engine.reflect_episode(episode_id)

    def record_hybrid_learning_outcome(self, result: object, *, execution_mode) -> bool:
        """Record only a host-confirmed successful LIVE hybrid UIA task, as metadata."""
        from .action_contract import ExecutionMode
        from .bounded_loop import LoopResult

        if execution_mode is not ExecutionMode.LIVE:
            return False
        if not isinstance(result, LoopResult) or result.status != "completed":
            return False
        try:
            metrics = result.metrics
            counters = (result.steps, metrics.dispatched, metrics.replans)
            if any(type(value) is not int for value in counters):
                return False
            steps, dispatches, replans = counters
            if not (0 <= steps <= 20 and 0 <= dispatches <= 20 and 0 <= replans <= 3):
                return False
            if not self.learning.enabled:
                return False
            self.learning.record_episode(
                task_kind="hybrid_task", app_id="skyfall.hybrid", outcome="success",
                summary=(
                    "Host-confirmed hybrid UIA completion; "
                    f"steps={steps}; dispatches={dispatches}; replans={replans}."
                ),
                tags=("v4", "hybrid", "host_verified"),
                provenance="v4_hybrid_result",
            )
            return True
        except Exception:
            # SLE is non-authoritative: storage errors never change task results.
            return False

    def _record_learning_outcome(
        self, proposal: TaskProposal, *, outcome: str,
        completed_nodes: tuple[str, ...], failed_node: str | None = None,
        failure_reason: str | None = None,
    ) -> None:
        """Store only fixed registry skill IDs and terminal outcomes, never task payloads."""
        try:
            if not self.learning.enabled:
                return
        except Exception:
            return

        nodes = tuple(getattr(proposal.validated_plan.plan, "nodes", ()))
        completed_ids = {
            node_id for node_id in completed_nodes
            if isinstance(node_id, str) and len(node_id) <= 128
        }

        # Convert proven node outcomes into per-skill episodes. A skill name is
        # stored only if it still resolves through the frozen trusted registry.
        def record_skill(node, skill_outcome: str, reason: str | None = None) -> None:
            try:
                spec = self.registry.get(node.skill_name)
                if spec.name != node.skill_name:
                    return
                self.learning.record_registered_skill_outcome(
                    registry=self.registry, skill_name=spec.name,
                    outcome=skill_outcome, failure_reason=reason,
                )
            except Exception:
                # A blocked/sensitive skill identifier or persistence error must
                # not prevent recording the overall generic task outcome.
                return

        for node in nodes:
            if node.node_id in completed_ids:
                record_skill(node, "success")
        if outcome == "failure" and failed_node is not None:
            failed = next((node for node in nodes if node.node_id == failed_node), None)
            if failed is not None:
                record_skill(failed, "failure", failure_reason)

        try:
            self.learning.record_episode(
                task_kind="v4_plan", app_id="skyfall.v4", outcome=outcome,
                summary=f"V4 plan outcome={outcome}; completed_nodes={len(completed_ids)}.",
                failure_reason=failure_reason, tags=("v4", outcome),
                provenance="v4_executor_result",
            )
        except Exception:
            # Learning is strictly non-authoritative: persistence failure must
            # never alter task execution, approval, or cancellation outcomes.
            return

    def propose(
        self, objective: str, *, cancellation: CancellationToken | None = None,
    ) -> TaskProposal:
        """Ask local Ollama for a proposal and validate it; no state or action yet."""
        plan_id = uuid4().hex
        token = cancellation or CancellationToken()
        memory_context = None
        try:
            if self.learning.enabled:
                memory_context = self.learning.build_recall_context(objective)
        except Exception:
            # Recall is advisory only. A database/search failure must never
            # prevent planning or cause a network/cloud fallback.
            memory_context = None
        if memory_context is not None:
            try:
                # Preflight the advisory payload before starting local inference.
                # A stale/corrupt record is dropped, not treated as a task error.
                self.planner.build_prompt(objective, memory_context=memory_context)
            except Exception:
                memory_context = None
        validated = self.planner.propose(
            objective, task_id=plan_id, stop_check=token.check,
            memory_context=memory_context,
        )
        return TaskProposal(plan_id=plan_id, validated_plan=validated)

    def execute(
        self, proposal: TaskProposal, *, approval_handler: Callable | None = None,
        cancellation: CancellationToken | None = None,
    ) -> ExecutionResult:
        """Persist and execute a proposal after the host has shown it to the user."""
        if not isinstance(proposal, TaskProposal):
            raise V4AppError("Execution requires a TaskProposal returned by this session.")
        if proposal.validated_plan.registry_digest != self.registry.digest:
            raise V4AppError("Proposal is stale because the registered skill catalog changed.")
        if self.state_store.get_plan(proposal.plan_id) is not None:
            raise V4AppError("This proposal ID has already been used; create a fresh proposal.")
        self.state_store.create_plan(
            proposal.validated_plan, plan_id=proposal.plan_id,
            registry=self.registry, privacy_mode=self.config.privacy_mode,
            save_history=self.config.save_history,
        )
        workspace = Workspace(
            self.workspace_root,
            proposal.plan_id,
            quota_bytes=4 * 1024 ** 3,
            max_artifact_bytes=2 * 1024 ** 3,
        )
        try:
            result = self.executor.run(
                proposal.validated_plan, plan_id=proposal.plan_id, workspace=workspace,
                approval_handler=approval_handler, cancellation=cancellation,
            )
        except Exception:
            # An exception can represent cooperative cancellation, a provider/
            # device interruption, or an ambiguous side effect. It is not a
            # verified skill failure, so do not convert it into learning data.
            self.executor.clear_plan_secrets(proposal.plan_id)
            raise
        if result.status != "paused":
            self.executor.clear_plan_secrets(proposal.plan_id)
        # A paused or interrupted result is not a terminal observation.
        # In particular, interrupted/unknown side effects must never be learned
        # as either a success or a failure.
        if result.status in {"paused", "interrupted"}:
            return result
        outcome = ("success" if result.status == "completed" else
                   "failure" if result.status == "failed" else "partial")
        self._record_learning_outcome(
            proposal, outcome=outcome, completed_nodes=result.completed_nodes,
            failed_node=result.failed_node if result.status == "failed" else None,
            failure_reason=result.error_code,
        )
        return result

    def close(self) -> None:
        """Wipe ephemeral sensitive task payloads when the V4 session closes."""
        self.executor.clear_all_secrets()

    def scan_recovery(self) -> RecoveryScan:
        """Inspect interrupted and paused work. This method never resumes execution."""
        return self.recovery.scan_startup()


def build_v4_session(
    *, config=None, database: Database | None = None,
    database_path: str | Path | None = None,
    workspace_root: str | Path | None = None,
    ollama_generate: Callable[..., str] | None = None,
    gpu_manager: GpuLeaseManager | None = None,
    readiness_probe: Callable[..., bool] | None = None,
    unloader: Callable[[str], object] | None = None,
    learning_store: LearningStore | None = None,
) -> V4Session:
    """Build the default session with local Ollama and no cloud provider path.

    ollama_generate is a test injection point. Production uses
    LLMProvider.ollama_generate and its localhost-only endpoint validation.
    A single shared GpuLeaseManager owns all local planner/vision GPU leases.
    """
    config = validate_app_config(config or load_config())
    db = database or Database(
        database_path or DB_PATH, retention_days=config.retention_days,
    )
    safety_gate = SafetyGate(db, config.privacy_mode)
    if ollama_generate is None:
        provider = LLMProvider(config, safety_gate, db=db)
        local_generator = provider.ollama_generate
        planner_readiness_probe = readiness_probe or provider.ollama_probe_ready
        planner_unloader = unloader or provider.ollama_unload_model
    else:
        local_generator = ollama_generate
        planner_readiness_probe = readiness_probe
        planner_unloader = unloader

    shared_gpu_manager = gpu_manager if gpu_manager is not None else GpuLeaseManager(
        max_reserved_vram_mb=4608,
        vram_probe=optional_nvidia_smi_measurement_probe(),
    )
    if not isinstance(shared_gpu_manager, GpuLeaseManager):
        raise V4AppError("gpu_manager must be a GpuLeaseManager.")

    planner_model = str(getattr(config, "ollama_model", "") or "").strip()
    planner_gpu_manager = shared_gpu_manager if planner_readiness_probe is not None else None
    if ollama_generate is None and not planner_model:
        raise V4AppError("Configured ollama_model is required for local planning.")

    skill_system = build_skill_system(safety_gate, ollama_generate=local_generator)
    state_store = StateStore(db, save_history=config.save_history)
    policy = PolicyGate(
        skill_system.registry, state_store, blocklist_provider=db.get_blocklist,
    )
    executor = Executor(
        skill_system.registry, state_store, policy, skill_system.runtime,
        gpu_manager=shared_gpu_manager,
    )
    planner = ConstrainedPlanner(
        skill_system.registry,
        local_generator,
        gpu_manager=planner_gpu_manager,
        model_name=planner_model if planner_gpu_manager is not None else None,
        reserved_vram_mb=min(
            int(getattr(config, "ollama_planner_reserved_vram_mb", 4096)),
            shared_gpu_manager.max_reserved_vram_mb,
        ),
        readiness_probe=planner_readiness_probe,
        unloader=planner_unloader,
    )
    recovery = RecoveryManager(state_store, skill_system.registry)
    return V4Session(
        config=config, database=db, state_store=state_store,
        skill_system=skill_system, policy=policy, executor=executor,
        planner=planner, recovery=recovery,
        workspace_root=workspace_root or (DATA_DIR / "v4_workspaces"),
        gpu_manager=shared_gpu_manager,
        learning_store=learning_store,
    )


__all__ = [
    "V4AppError", "TaskProposal", "SkillSystem", "V4Session",
    "build_skill_system", "build_v4_session",
]
