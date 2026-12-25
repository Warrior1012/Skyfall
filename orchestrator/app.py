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
from .upgrade import UpgradeSafetyError, backup_sqlite_database
from .workspace import Workspace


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

    def propose(
        self, objective: str, *, cancellation: CancellationToken | None = None,
    ) -> TaskProposal:
        """Ask local Ollama for a proposal and validate it; no state or action yet."""
        plan_id = uuid4().hex
        token = cancellation or CancellationToken()
        validated = self.planner.propose(
            objective, task_id=plan_id, stop_check=token.check,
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
            self.executor.clear_plan_secrets(proposal.plan_id)
            raise
        if result.status != "paused":
            self.executor.clear_plan_secrets(proposal.plan_id)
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
) -> V4Session:
    """Build the default session with local Ollama and no cloud provider path.

    ollama_generate is a test injection point. Production uses
    LLMProvider.ollama_generate and its localhost-only endpoint validation.
    Existing SQLite data is backed up and verified before Database/StateStore
    constructors can apply schema migrations.
    """
    config = validate_app_config(config or load_config())
    resolved_database_path = Path(database_path or DB_PATH).expanduser().absolute()
    db = database
    if db is None:
        try:
            backup_sqlite_database(resolved_database_path)
        except UpgradeSafetyError:
            raise V4AppError(
                "The existing database could not be backed up safely; no migration was started."
            ) from None
        db = Database(
            resolved_database_path, retention_days=config.retention_days,
        )
    safety_gate = SafetyGate(db, config.privacy_mode)
    if ollama_generate is None:
        provider = LLMProvider(config, safety_gate, db=db)
        local_generator = provider.ollama_generate
    else:
        local_generator = ollama_generate

    skill_system = build_skill_system(safety_gate, ollama_generate=local_generator)
    state_store = StateStore(db, save_history=config.save_history)
    policy = PolicyGate(
        skill_system.registry, state_store, blocklist_provider=db.get_blocklist,
    )
    executor = Executor(skill_system.registry, state_store, policy, skill_system.runtime)
    planner = ConstrainedPlanner(skill_system.registry, local_generator)
    recovery = RecoveryManager(state_store, skill_system.registry)
    return V4Session(
        config=config, database=db, state_store=state_store,
        skill_system=skill_system, policy=policy, executor=executor,
        planner=planner, recovery=recovery,
        workspace_root=workspace_root or (DATA_DIR / "v4_workspaces"),
    )


__all__ = [
    "V4AppError", "TaskProposal", "SkillSystem", "V4Session",
    "build_skill_system", "build_v4_session",
]
