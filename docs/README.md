# Skyfall documentation

This directory contains architecture notes, feature guides, operational instructions and acceptance procedures.

Start here, then use [PROJECT_STATUS.md](PROJECT_STATUS.md) as the current M21–M34 implementation tracker.

## Current project status

- [PROJECT_STATUS.md](PROJECT_STATUS.md) — authoritative M21–M29 integration tracker plus explicit dependent-branch status for M30–M32.
- [M30_CORE_IMPLEMENTATION.md](M30_CORE_IMPLEMENTATION.md) — typed realtime session/provider contract, consent, bounded media and M28 frame handoff.
- [M31_M32_REALTIME_OPERATOR.md](M31_M32_REALTIME_OPERATOR.md) — grounded realtime context and V4-approved realtime action/feedback integration; foundational implementation on draft PR [#32](https://github.com/Warrior1012/Skyfall/pull/32), with live same-frame M31 context completion on draft PR [#34](https://github.com/Warrior1012/Skyfall/pull/34).
- [M33_M34_REALTIME_HOST_BUDGET.md](M33_M34_REALTIME_HOST_BUDGET.md) — supervised Windows host, same-frame M31/M28 connection and persistent SQLite budget; dependent draft PR [#33](https://github.com/Warrior1012/Skyfall/pull/33).
- [CLAUDE_INDEPENDENT_REVIEW.md](CLAUDE_INDEPENDENT_REVIEW.md) — adversarial Claude review charter, scope, safety constraints and report format.
- [M21_SECRET_FLOW_AUDIT.md](M21_SECRET_FLOW_AUDIT.md) — M21 sensitive-data source-to-sink audit.
- [M22_CAPTURE_PRIVACY_AUDIT.md](M22_CAPTURE_PRIVACY_AUDIT.md) — M22 capture privacy, browser restrictions, process identity and DPI audit.
- [M25_POSTCONDITIONS.md](M25_POSTCONDITIONS.md) — typed LIVE action postconditions, exact-target UIA evidence, complete-tree requirements, fail-closed verification and recovery.
- [M27_CENTRAL_HOST_MCP.md](M27_CENTRAL_HOST_MCP.md) — persistent Windows Central Host, secure Named Pipe IPC and official MCP SDK v2 Gateway.
- [hybrid_integration.md](hybrid_integration.md) — current hybrid runtime architecture, module responsibilities, authority boundaries and limitations.
- [V4_FOUNDATION_PLAN.md](V4_FOUNDATION_PLAN.md) — V4 M0–M20 foundation history and original roadmap.
- [V4_REFERENCE_FEATURES.md](V4_REFERENCE_FEATURES.md) — native Skyfall implementations inspired by Open Skydive and Freefall patterns; documents what is and is not actionable.

## Architecture and security

- [V4_POLICY_MODEL.md](V4_POLICY_MODEL.md) — V4 DAG PolicyGate, monotonic risk floors, approvals and taint/provenance.
- [V4_GPU_RESOURCES.md](V4_GPU_RESOURCES.md) — GPU lease/reservation behavior and optional local vision model limits.
- [V4_MCP_HOST.md](V4_MCP_HOST.md) — historical in-process MCP Host notes.
- [V3_AUDIT.md](V3_AUDIT.md) — historical V3 stabilization record and audit findings.

## Usage and feature guides

- [M28_VOICE_LIVE_INTERACTION.md](M28_VOICE_LIVE_INTERACTION.md) — local voice session, explicit microphone consent, voice approval limits, Stop commands and bounded exact-HWND live observation.
- [V4_GUIDED_CLI.md](V4_GUIDED_CLI.md) — guided task proposal, RUN gate, approvals, recovery, memory and existing V4 skill families.
- [V4_DESKTOP_SKILLS.md](V4_DESKTOP_SKILLS.md) — V4 desktop inspection and interaction contracts.
- [V4_FILE_IMPORT.md](V4_FILE_IMPORT.md) — explicit task-workspace file import.
- [V4_CODING_PROPOSALS.md](V4_CODING_PROPOSALS.md) — review-only code-edit proposal workflow.
- [V4_CREATOR_SKILLS.md](V4_CREATOR_SKILLS.md) — creator skill catalog.
- [V4_CREATOR_ADAPTERS.md](V4_CREATOR_ADAPTERS.md) — creator adapter boundaries.
- [V4_PRESENTATION_ENGINE.md](V4_PRESENTATION_ENGINE.md) — editable PowerPoint generation.
- [V4_RESEARCH_CAPTURE.md](V4_RESEARCH_CAPTURE.md) — bounded public-source capture and research flow.
- [V4_MEMORY.md](V4_MEMORY.md) — explicit opt-in local notes.
- [V4_PLANNER.md](V4_PLANNER.md) — local planner and structured proposal behavior.

## Acceptance procedures

These are separate from implementation status. A feature being marked implemented does not mean its physical acceptance has been completed.

- [V4_PHYSICAL_ACCEPTANCE.md](V4_PHYSICAL_ACCEPTANCE.md) — existing V4 Windows acceptance procedure.
- [HYBRID_PHYSICAL_ACCEPTANCE.md](HYBRID_PHYSICAL_ACCEPTANCE.md) — hybrid runtime, input hooks, takeover, Stop, approval, privacy and MCP procedure.

## Documentation rules

1. `README.md` describes the current branch accurately and links here for details.
2. `PROJECT_STATUS.md` is the single status checklist; `CLAUDE_INDEPENDENT_REVIEW.md` is a review procedure, not a second status tracker.
3. Historical audit documents retain their original evidence and dates. Do not rewrite old CI results as current results.
4. Clearly distinguish implemented, partial, unverified, and not-started capabilities.
5. Do not claim universal app support, secure memory zeroization, hardware VRAM ceilings, or physical Windows acceptance without direct evidence.
