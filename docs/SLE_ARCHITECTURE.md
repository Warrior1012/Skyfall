# Skyfall Learning Engine (SLE)

**Status:** SLE-01 foundation and opt-in V4 outcome hook implemented on `agent/sle-foundation`; local reflection drafts implemented. CI and integration review are pending. Learning remains disabled by default.

## Design boundary

SLE is deployment-time learning through external memory and validated reusable skills. It does not fine-tune model weights, rewrite Skyfall code, or bypass V4 policy. The V4 `StateStore` remains the database owner; SLE adds isolated `sle_*` tables to the same SQLite file and does not create a second database.

## Initial software foundation

- Explicit opt-in. Learning is disabled by default and requires the exact typed confirmation `ENABLE SKYFALL LEARNING`.
- Structured episodic summaries only: task kind, app identifier, outcome, bounded summary, optional failure reason, tags and provenance.
- Semantic facts carry confidence, provenance and an explicit verified flag.
- Procedural skills begin as drafts. Promotion requires a passing regression result and exact typed confirmation.
- Explicit erase operation deletes SLE episodes, facts and skills, and disables learning.
- Bounded identifiers and payload sizes; credential-material screening; conservative sensitive-source identifier blocklist.
- No screenshots, raw OCR, raw audio, transcripts, typed secrets, arbitrary workspace contents or full prompt histories are stored.
- No model, embedding package, network call or cloud API is required by the storage layer.

## Remaining follow-on stages

1. **SLE-03 — Retrieval quality:** add FTS5 indexing and optional local embeddings behind a provider interface. Current retrieval is bounded SQLite filtering/LIKE matching; no embedding model is downloaded.
2. **SLE-05 — Skill validation:** connect draft specifications to a deterministic, sandboxed regression harness with real app/version scope and rollback. Current validation is a trusted callback contract, not a full app-level harness.
3. **SLE-06 — Policy integration:** learned skills must be reviewed and explicitly registered through the existing frozen registry update process. Retrieval may suggest knowledge; it never grants permission. Every action still passes the existing PolicyGate, current evidence checks and normal approval flow.

## Safety invariants

- Consent is separate from PRIVATE mode; PRIVATE does not implicitly mean learning is enabled.
- Sensitive-source blocklisting happens before content is accepted. Unknown or ambiguous source classification must be rejected by the future collector.
- No raw screen recording or screenshots are used as persistent memory.
- Model-generated facts and skills are untrusted drafts, not executable permissions.
- A skill is not active solely because a model says it worked. Promotion requires deterministic tests and user confirmation.
- No automatic skill execution, auto-retry, or policy bypass is introduced.
- Retention/erase must cover all SLE tables and future derived indexes.

## Hardware and model

The storage layer is model-independent and works without downloading anything. Later optional local inference can reuse Ollama and the existing model/VRAM lifecycle. Candidate initial models are Qwen2.5 3B Instruct for reflection and Nomic Embed Text only if semantic embeddings prove useful. Neither is a dependency of SLE-01; do not auto-download either model.

## Acceptance boundary

SLE-01 is not complete until the tests pass on the supported Windows/Python 3.11 workflow and code review confirms the SLE schema coexists safely with StateStore migrations, WAL use and host lifecycle. This initial branch has not yet been run through CI or integrated with the task executor.
