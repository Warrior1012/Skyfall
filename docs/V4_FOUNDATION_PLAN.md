# V4 foundation plan

Status: proposal. Only milestone M0 (stabilization) is implemented. Each later milestone is built, tested, committed and pushed on its own.

## Principles (fixed constraints)
- The LLM only produces a **structured plan** (data). Deterministic Python validates it, assigns risk, asks for approval and executes it.
  The LLM never runs commands, never sets risk levels, never bypasses `PolicyGate`.
- One orchestrator, not a society of agents. Skills are plain Python modules with typed inputs/outputs that never call each other freely.
- Reuse V1-V3 (router, `SafetyGate`, `db.py`, creator and desktop modules). New code wraps them as skills; it does not rewrite them.
- Windows 11, RTX 3050 6 GB, 16 GB RAM, $0 default (max about $1/month). Local first, cloud optional. One GPU-heavy model at a time.

## Proposed structure (new package; existing flat modules stay untouched)
```
orchestrator/
  contracts.py   typed dataclasses/enums: SkillSpec, ParamSpec, TaskNode, Plan, RiskLevel, NodeState, ArtifactRef
  registry.py    SkillRegistry: register/lookup skills; each skill declares params, risk, GPU need, resumability
  planning.py    parse + validate LLM plan JSON against the registry (unknown skill, bad params, cycles, size limits)
  policy.py      PolicyGate: risk from SkillSpec + parameters (never from the plan), approval pauses, bridge to safety.py
  dag.py         DAG executor: topological order, retries, pause/resume/stop, per-node verification
  state.py       SQLite persistence on top of db.py (plan, node states, checkpoints, approvals)
  recovery.py    startup scan: mark interrupted tasks, offer resume/abandon, never auto-run risky nodes
  workspace.py   per-task workspace + artifact registry (paths confined, hashes, size limits, retention)
  gpu.py         single-slot GPU scheduler with VRAM budget and fair queue
  skills/
    research.py  presentations.py  coding.py  desktop.py  creative.py     thin adapters over existing modules
```

## Milestones (each is pushed on its own after tests pass)
| # | Milestone | Notes |
|---|---|---|
| M0 | V3 stabilization (done locally) | packaging parity, Ctrl+C task cancel, real FFmpeg cancel tests, CI on `v4-*`, audit record |
| M1 | **Typed contracts + skill registry + plan validator** | pure Python, no I/O; first V4 code |
| M2 | SQLite task state and checkpoints | schema migration through `db.py` patterns |
| M3 | DAG executor + pause/resume/stop | uses M1/M2; fake skills first |
| M4 | Crash recovery and interrupted-task handling | `running` rows after a crash become `interrupted` |
| M5 | PolicyGate with approval pauses | maps to existing L1-L4 and spoken/typed confirmation |
| M6 | Workspace and artifact manager | confined paths, registry, retention |
| M7 | GPU scheduler | single heavy slot; unload before load |
| M8+ | Skills one at a time: desktop, creative, then research, coding, presentations | each independently testable, each with its own risk table |

## M1 in detail (the exact first V4 milestone)
Scope: `orchestrator/contracts.py`, `registry.py`, `planning.py` plus tests. No execution, no database, no model calls.
- `RiskLevel` (READ, REVERSIBLE, CONFIRM, EXPLICIT, FORBIDDEN) and a total mapping to the existing `PermissionLevel`.
- `SkillSpec`: name, typed `ParamSpec` list (type, required, bounds, allowed values, path/URL kinds), declared risk, `needs_gpu`, `resumable`, `verifies`.
- `Plan` / `TaskNode`: nodes with `id`, `skill`, `params`, `depends_on`. Free-form command fields do not exist in the schema.
- Validator rejects: unknown skills, unknown or missing parameters, wrong types, out-of-range values, paths outside the workspace, duplicate ids,
  missing dependencies, cycles, more than N nodes, plans that try to supply their own risk level.
- Acceptance: valid plans round-trip; each rejection class has a test; the validator is deterministic and has no side effects.

## Decisions and open questions
- Package name `orchestrator` is a working name; flat modules at repo root are kept to avoid breaking V1-V3.
- Plan generation (local LLM prompts and JSON repair) is deliberately **after** M5, so nothing unvalidated can run first.
- Open: which local model runs on 6 GB for planning (to be benchmarked, not assumed); whether research uses cloud search (optional, off by default).
