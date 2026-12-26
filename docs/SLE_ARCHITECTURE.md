# Skyfall Learning Engine (SLE)

**Status:** SLE-01 software implementation is in progress on `agent/sle-foundation`. It includes opt-in outcome collection, local reflection drafts, SQLite memory, CLI controls and skill draft lifecycle. CI is pending; physical Windows acceptance is not claimed.

## What SLE is

SLE is deployment-time learning through external memory and validated reusable skills. It does not fine-tune model weights, rewrite Skyfall source code, or bypass V4 policy. It uses the existing V4 `StateStore` SQLite file and adds isolated `sle_*` tables.

## Implemented

- Learning is disabled by default and requires typed confirmation `ENABLE SKYFALL LEARNING`. This consent is independent of PRIVATE/cloud privacy mode.
- V4 task execution records a bounded generic outcome only when SLE is enabled: outcome, completed-node count, fixed task/app identifiers and error code/type. It does not store user objectives, node parameters, artifacts or screen/audio content.
- Episodic memory stores structured task summaries, outcomes, tags and provenance.
- Semantic facts store bounded text, confidence, provenance and explicit verification state.
- Procedural skills are versioned descriptive records with draft, validated, active and retired states. They are not executable code and are not dynamically registered.
- Skill validation requires a trusted validator callback and stores a SHA-256 digest of supplied evidence. Promotion requires a separate typed confirmation.
- Local reflection uses the existing bounded Ollama text-generation path and model/VRAM lifecycle. It is on-demand, not automatic. Strict JSON schema and duplicate-key checks reject malformed model output. Reflection can create unverified fact and skill drafts only.
- Explicit erase deletes SLE episodes, facts and skills and disables learning.
- SLE errors are non-authoritative and must never change task execution, approval, cancellation or recovery results.
- CLI commands: `:learn status`, `:learn on`, `:learn off`, `:learn episodes`, `:learn reflect <episode-id>`, `:learn facts <query>`, `:learn skills [status]`, `:learn erase`.

## Deliberate safety limits

- No screenshots, raw OCR, raw audio, transcripts, typed secrets, arbitrary workspace contents or full prompt histories are stored.
- Unknown screen/app context is not observed by SLE. The current collector is attached to the V4 task-result boundary only.
- Model-generated facts are unverified. Model-generated skills are drafts with no execution authority.
- SLE does not execute or auto-retry learned skills. Any future registration/execution must go through frozen registry governance, current evidence checks and the existing PolicyGate.
- Learning data is plain local SQLite data, not encrypted by this feature. Protect the user profile and database file with OS access controls.

## Retrieval and models

Current retrieval uses bounded SQLite filters and LIKE matching, with facts ranked by verified status and confidence. FTS5/hybrid retrieval and optional local embeddings are future quality improvements.

No additional model is auto-downloaded. Reflection reuses the configured local Ollama model through `ConstrainedPlanner.generate_bounded_text`, so the existing local model and VRAM lease path is used. Qwen2.5 3B Instruct is a suitable candidate configuration for a 6 GB GPU, but the code does not hardcode or require it. Nomic Embed Text is not currently integrated.

## Remaining before calling SLE production-ready

1. Windows/Python 3.11 CI must pass on the final head, including new SLE tests and the full repository suite.
2. Review SLE migration coexistence with StateStore and test upgrade from an existing V4 database.
3. Replace the generic outcome summary with carefully minimized, per-skill outcome evidence if a concrete safe contract is agreed.
4. Add FTS5 and optional local embedding retrieval only after measuring whether LIKE retrieval is insufficient.
5. Build a deterministic sandboxed skill regression harness with app/version constraints, provenance, rollback and real postcondition checks. The current validator callback is a contract, not that harness.
6. Add a user-facing review workflow for fact verification and skill promotion.
7. Perform physical Windows 11 acceptance and inspect actual local Ollama reflection latency/VRAM use.

## Acceptance boundary

This is an integrated SLE software milestone, not a claim of autonomous self-improvement or production readiness. No learned skill is permitted to bypass V4 planning, PolicyGate, approval receipts, observation freshness or safety checks.
