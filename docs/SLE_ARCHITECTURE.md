# Skyfall Learning Engine (SLE)

**Status:** SLE-04 implementation is on `agent/sle-foundation` for review. It includes opt-in outcome collection, episodic/semantic/procedural memory, per-skill outcome history, explicit feedback, local reflection, verified-memory recall in future proposals, selective forgetting, fact/skill review and bounded retention. Final-head CI and physical Windows acceptance are still required.

## What SLE is

SLE is deployment-time learning through external memory and descriptive reusable-skill candidates. The initial milestone does not execute learned skills or register them as runtime capabilities. It does not fine-tune model weights, rewrite Skyfall source code, or bypass V4 policy. It uses the existing V4 `StateStore` SQLite file and adds isolated `sle_*` tables (currently SLE schema version 5). V4Session rejects an injected LearningStore whose path differs from the authoritative StateStore database.

## Implemented

- Learning is disabled by default and requires typed confirmation `ENABLE SKYFALL LEARNING`. This consent is independent of PRIVATE/cloud privacy mode. `:learn off` pauses new collection, feedback, fact verification, reflection, skill retirement and promotion writes; the CLI checks consent before prompting for blocked writes. manual read-only recall/review and individually confirmed deletion remain available; planner recall is disabled while paused.
- V4 task execution records a bounded generic plan outcome plus one episode per successfully completed registered skill and the definitely failed registered skill (when Executor returns a terminal failure). Skill IDs are resolved through the frozen registry. Planner-eligible `v4_skill_outcome` provenance is reserved to a dedicated store method that requires a frozen registry entry; generic/manual episode writers cannot self-label as trusted. Paused/interrupted/unknown outcomes and exceptional exits are not learned; an exception may represent cancellation or ambiguous side effects, not a verified skill failure. It stores only fixed task/skill identifiers, outcomes and bounded error codes; it does not store user objectives, node parameters, artifacts or screen/audio content.
- Episodic memory stores structured task summaries, outcomes, tags and provenance.
- Semantic facts store bounded text, confidence and source provenance (including source episode for reflection-created facts). Facts are always created unverified; user verification is stored separately with `verified_at`/`verified_by`, so it does not overwrite source provenance. The v4 migration downgrades legacy `verified` flags that lack this explicit metadata; they must be reviewed again before planner recall. Users can explicitly verify or individually forget a fact; fact listings include IDs needed for those controls.
- Procedural skills are versioned descriptive candidates with draft, validated, active and retired states. The schema allowlists descriptive fields, rejects unknown execution fields, and forces `execution_authority=none` plus `requires_policy_gate=true`. A user can inspect a candidate with `:learn skill <id>` and explicitly approve it with `:learn approve <id>` for bounded advisory recall in future planner proposals. Approval is bound to the current frozen registry digest. Recalled procedures remain untrusted descriptive hints: they cannot add capabilities, become macros, enter the runtime registry or execute. The planner still emits only currently registered skills and passes the normal validator/PolicyGate.
- Skill validation requires a trusted validator callback. Its SHA-256 digest binds the skill ID, canonical specification and supplied evidence; consent and draft contents are rechecked at commit. Advisory recall approval requires a separate typed ID-bound confirmation and is not executable promotion. This callback contract is not a sandboxed app-level regression harness.
- Episode feedback stores only the user's latest scalar rating (-1/0/+1) per episode. Reflection receives that signal as weak feedback, never as verification.
- Episodic memory is capped at 10,000 records; oldest episodes, feedback and reflection-derived facts/skills are pruned together on new writes. Explicitly forgetting a source episode also deletes its linked reflection-created facts and skills. Semantic facts and skill records are capped at 20,000 and 5,000 respectively; writes fail closed at those limits until the user forgets old records or erases SLE data. Individual episodes/facts/skills can also be forgotten with exact typed confirmation, including while learning is paused.
- Local reflection uses the existing bounded Ollama text-generation path and model/VRAM lifecycle. It is on-demand, not automatic. Strict JSON schema and duplicate-key checks reject malformed model output. Reflection provenance is reserved to the atomic reflection writer; manual/generic fact and skill writers cannot self-label as reflection-derived. Facts and skill drafts are validated together and committed in one SQLite transaction tied to the source episode; a deleted source, revoked consent or full store rejects the entire batch. Reflection can create unverified fact and skill drafts only.
- When SLE is enabled, proposal planning performs bounded keyword recall against trusted `v4_skill_outcome` episodes, explicitly user-verified semantic facts and user-approved skill candidates with a matching `verified_at` timestamp and `verified_by=user` metadata; a bare database `verified=1` bit is not trusted. It contributes at most five episodes, five facts and three approved skill templates in a maximum 3 KiB JSON context. Unverified facts, unapproved skill drafts and manually entered episode notes are not planner inputs. The query is not stored.
- Recalled memory is read only when consent is enabled in the same SQLite snapshot as the memory query. It is schema-validated and inserted as a separate JSON input field, never appended to or substituted for the user objective. The planner is instructed to treat the data as untrusted/stale, ignore instruction-like content, and never allow it to override the objective, frozen skill catalog or PolicyGate. Recall payloads are preflighted before inference; corrupt/stale recall is dropped and planning continues without memory. Recall failures are non-authoritative and do not trigger cloud fallback.
- Explicit erase deletes SLE episodes, facts and skills and disables learning.
- SLE errors are non-authoritative and must never change task execution, approval, cancellation or recovery results.
- CLI commands: `:learn status` (aggregate counts and planner-recall state), `:learn on`, `:learn off`, `:learn episodes [task-kind]`, `:learn reflect <episode-id>`, `:learn feedback <episode-id> <helpful|neutral|unhelpful>`, `:learn facts <query>`, `:learn fact-add` (manual, unverified fact entry), `:learn verify <fact-id>`, `:learn forget <episode|fact|skill> <id>`, `:learn skill <id>` (read-only specification review), `:learn skills [status]`, `:learn approve <skill-id>` (typed approval for non-executable planner advice only), `:learn retire <skill-id>`, and `:learn erase`.

## Deliberate safety limits

- No screenshots, raw OCR, raw audio, transcripts, typed secrets, arbitrary workspace contents or full prompt histories are stored.
- Unknown screen/app context is not observed by SLE. The current collector is attached to the V4 task-result boundary only.
- Model-generated facts are unverified. Model-generated skills are drafts with no execution authority.
- SLE does not execute or auto-retry learned skills. Any future registration/execution must go through frozen registry governance, current evidence checks and the existing PolicyGate.
- Learning data is plain local SQLite data, not encrypted by this feature. Protect the user profile and database file with OS access controls.

## Retrieval and models

Current retrieval uses bounded SQLite filters and LIKE matching, with facts ranked by verified status and confidence; proposal recall uses a small token/alias matcher. This is adequate for the deliberately bounded initial store; FTS5/hybrid retrieval or local embeddings should be added only after repository benchmarks show a retrieval-quality or latency problem.

No additional model is auto-downloaded. Reflection reuses the configured local Ollama model through `ConstrainedPlanner.generate_bounded_text`, so the existing local model and VRAM lease path is used. Qwen2.5 3B Instruct is a suitable candidate configuration for a 6 GB GPU, but the code does not hardcode or require it. Nomic Embed Text is not currently integrated.

## Remaining before calling SLE production-ready

1. Windows/Python 3.11 CI must pass on the final head, including SLE tests and the full repository suite.
2. Exercise migration from a representative pre-SLE V4 database and confirm existing plans, approvals and artifacts remain intact.
3. Add richer step/postcondition evidence only after a separate privacy-safe contract is agreed. Current automatic learning deliberately stores only the registered skill ID, terminal outcome, fixed summary and bounded error code.
4. Build a deterministic, isolated skill regression harness with app/version constraints, disposable workspaces, provenance, rollback and real postcondition checks. The current validator callback is not that harness.
5. Design the registry/PolicyGate integration for later skill reuse without dynamic untrusted registration or stale-observation actions.
6. Perform physical Windows 11 acceptance and measure local Ollama reflection latency and VRAM use. No physical laptop result is claimed.

## Acceptance boundary

This is an integrated SLE software milestone, not a claim of an autonomous all-screen observer, unrestricted self-improvement or production readiness. Planner recall is keyword/alias-based rather than vector-semantic, and local reflection remains on-demand rather than a background every-task model call. No learned skill is permitted to bypass V4 planning, PolicyGate, approval receipts, observation freshness or safety checks.
