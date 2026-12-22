# Skyfall V4 foundation plan and implementation status

**Branch:** v4-foundation  
**Status:** experimental implementation through M20; not a release and not merged into main.

## Product and safety invariants

- Skyfall is a local-first desktop work agent for Windows 11. Default operating cost is zero; optional paid APIs are not required by this branch.
- The planner proposes structured data only. The frozen skill registry, validator, PolicyGate and deterministic executor own permissions and execution.
- No arbitrary shell, eval/exec, or planner-controlled commands. Each skill has typed parameters/outputs, risk, side-effect and verification contracts.
- Sequential execution only. No desktop, microphone, GPU or subprocess parallelism is enabled by the V4 host.
- Every workspace write is task-confined, size-limited, hashed and registered. Sensitive parameters and outputs are omitted from durable history; a resume that needs a redacted dependency is rejected.
- The user sees the complete proposal, types RUN to begin, and supplies typed just-in-time approvals. L3 is never approved by voice.
- Startup recovery is inspection-only. Interrupted work is never automatically replayed; non-idempotent outcomes become outcome_unknown and require human reconciliation.
- Local Ollama is the only planner provider in the guided V4 entry point. There is no implicit cloud fallback.

## Implemented milestones

| Milestone | Status | Delivered |
|---|---|---|
| M0 | Complete | V3 stabilization, cancellation and Windows CI baseline |
| M1 | Complete | Typed contracts, frozen registry, strict JSON plan validation, stable schema digest |
| M2 | Complete | Confined task workspaces, atomic no-overwrite writes, quotas, hashes, verification |
| M3 | Complete | Namespaced V4 SQLite state, versioned migration, plans/nodes/events/approvals/artifacts |
| M4 | Complete | PolicyGate, monotonic risk floors, typed approvals, single-use approval hashes, taint ledger |
| M5 | Complete | Sequential DAG executor, typed ParamRef dataflow, cancellation and post-condition verification |
| M6 | Complete | Startup recovery scan, interrupted/outcome_unknown classification, safe retry constraints |
| M7 | Complete | Single-slot GPU lease and reservation validation |
| M8a | Complete | Offline HTML page and thumbnail-layout creator skills |
| M8b | Complete | UIA active-window inspection and exact fresh-snapshot click, with taint-aware typed approval |
| M8c | Complete | Explicit L3 local-file import, streaming size/hash checks, creator artifact dataflow |
| M9 | Complete | Bounded local-Ollama plan proposer; malformed proposals rejected, never repaired or executed directly |
| M10 | Complete | Offline editable PowerPoint generator with fixed layouts and themes |
| M11 | Complete | Guided CLI, proposal preview, RUN gate, typed approvals, single-instance lock and recovery report |
| M12 | Complete | Manual opt-in local FTS5 memory, off by default, no automatic capture or prompt injection |
| M13 | Complete; Windows CI passed | One-URL public HTTPS research capture with pinned DNS/IP, TLS validation, no redirects and bounded sanitized text |
| M14 | Complete; Windows CI passed | Local-only two-source synthesis draft with strict JSON, verbatim quote validation, source hashes and mandatory human-review warning |
| M15 | Complete; covered by M17 Windows CI | Exact UIA Edit text entry with fresh-snapshot matching, password-field rejection, typed L3 approval and in-memory read-back verification |
| M16 | Complete; covered by M17 Windows CI | Optional one-shot local voice task dictation with explicit microphone opt-in and confidence gating; all action approvals remain typed |
| M17 | Complete; Windows CI passed | Local-only code edit proposal builder for explicitly imported text/code files; emits candidate and unified diff to workspace only, without editing originals or running code |
| M18 | Complete; Windows CI passed | Coordinated two-file local code proposal with exact source mapping, strict JSON output, per-file hashes and combined diff; review-only, no patch application or code execution |
| M19 | Complete; Windows CI passed | Fixed-provider public search discovery, pinned HTTPS request, five-result cap, credential screening, untrusted result artifact; no automatic fetching or crawling |
| M20 | Complete; Windows CI passed | Guided CLI prints registered artifact paths after task execution, with workspace-confinement checks and no automatic file opening |

## Windows CI evidence

The M12 branch head (commit 506d79ff) passed the hosted Windows suite: **654 passed, 19 skipped**. The M13 branch head (commit 3a8b9352) passed the hosted Windows suite: **663 passed, 19 skipped**. M14 (commit 073f521a) passed: **667 passed, 19 skipped**. The combined M15/M16 branch (commit e2c76f7f) passed: **682 passed, 19 skipped**. The M17 branch head (commit 3a6888d4) passed: **689 passed, 19 skipped**. An earlier M15 commit accidentally dropped M14 files due to an old tree base; the failure was caught by CI, the M14 files were restored, and the final M17 run passed with the combined feature set. The skips include POSIX-only and explicitly opt-in interactive-desktop tests. The combined M18–M20 branch head (commit 65f0821c, run 51121875169) passed the hosted Windows suite: **709 passed, 19 skipped**. This is not proof of physical microphone, Edge, Blender, FFmpeg, SAPI or interactive UIA acceptance on the user's laptop.

## Current architecture

- orchestrator/contracts.py: versioned SkillSpec, ParamSpec, OutputSpec, TaskNode, Plan and ParamRef.
- orchestrator/registry.py and planning.py: immutable catalog, schema digest and strict plan parser/validator.
- orchestrator/policy.py: deterministic risk/approval decisions, typed approval receipts and provenance/taint.
- orchestrator/state.py and recovery.py: durable SQLite lifecycle, approvals, artifact ledger and startup recovery.
- orchestrator/executor.py: sequential dependency resolution, policy checks, verification and conservative interruption handling.
- orchestrator/workspace.py: confined local artifacts, safe imports, hashing and quotas.
- orchestrator/skills: narrowly scoped creator, desktop, import and research adapters.
- orchestrator/app.py and skyfall_v4.py: composition root and guided local-only CLI.
- orchestrator/memory.py: separate plaintext local FTS5 notes, explicitly opt-in.

## Important limitations still open

1. **Desktop breadth:** V4 supports UIA inspect, exact-control click and exact UIA Edit text entry. Keyboard shortcuts, app launching, browser navigation and richer cross-app Observe–Act–Verify workflows remain deferred.
2. **Voice:** M16 adds optional one-shot local push-to-talk task dictation to V4. It requires typed microphone opt-in and confidence-gates the transcript. It cannot approve or execute anything. Wake-word/hands-free sessions and V4 TTS remain deferred.
3. **Research:** M13 fetches one provided/proposed public HTTPS URL per node. M14 can pass exactly two captured sources to local Ollama for a draft synthesis; every finding must include an exact quote from its named source. Exact quote matching does not prove entailment, so all findings require human review. Search discovery is implemented through one fixed DuckDuckGo HTML endpoint, one query per task and at most five results. Queries are sent to DuckDuckGo after typed L2 approval; result links are not fetched automatically. Multi-query search, crawling and automatic source collection remain unimplemented.
4. **Coding agent:** M17 adds a review-only local code edit proposal for one imported file; M18 extends this to exactly two imported files with per-file hashes and exact diff verification. Neither applies changes to a repository or runs tests/commands. Full repository indexing, changes spanning more than two imported files, repository patch application, isolated test execution and rollback are still deferred until stronger workspace/process isolation and explicit diff-review gates are implemented.
5. **Physical acceptance:** hosted CI does not validate the user's actual desktop, foreground window, microphone, SAPI voice, Edge profile, FFmpeg/Blender installation or hardware resource behavior.

## Next sequence

- Re-run the full Windows workflow after any further code changes; review CI skips and physical acceptance separately.
- Continue desktop action contracts one at a time; no arbitrary keyboard or shell actions. M15 text entry and M16 microphone capture still need live Windows acceptance.
- M14 adds a user-planned local-only synthesis step after two fetch nodes; keep quote verification strict and require human review.
- M18 adds exactly two explicitly imported files to the coding proposal flow. The next coding milestone remains deferred: isolated repository worktrees, explicit diff approval, bounded test runners and rollback. Never let the agent modify Skyfall's own orchestrator by default.
- M19 adds DuckDuckGo search discovery with a pinned HTTPS request, but results are only leads: the user must review each result and request a separate source fetch.
- M20 makes generated research and coding artifacts discoverable by printing only registered paths that resolve inside the task workspace.
- Before calling V4 release-ready, complete the manual checklist in docs/V4_PHYSICAL_ACCEPTANCE.md on the target Windows laptop; hosted CI does not perform these interactive checks.

The branch remains experimental throughout. No milestone authorizes merging into main without a separate review and explicit user decision.
