# SLE Physical Acceptance (Windows 11)

**Purpose:** verify the SLE software on a real Windows 11 installation with the user's existing V4 database and local Ollama setup. Hosted CI does not replace this procedure.

## Safety and test setup

- Use a non-sensitive test task and synthetic content. Do not use personal documents, credentials, account data, private screens or confidential workspaces.
- Run from a disposable test Windows profile or a backed-up copy of the existing Skyfall data directory.
- Confirm Skyfall is in PRIVATE mode and Ollama is bound to loopback only. Do not enable cloud providers for this test.
- Record the Git commit, Windows build, Python version, configured Ollama model, GPU driver version and available VRAM.
- Do not run database migration checks against the only copy of the user's database. Copy it first and verify the backup.

## 1. Disabled-by-default and status

1. Start the V4 CLI using the reviewed SLE branch build.
2. Run `:learn status`.
3. Expected: SLE is disabled; planner memory recall is paused; counts are displayed; no task history has been imported.
4. Confirm the database has only the SLE schema/settings rows and no automatically collected episodes, facts or skills.

## 2. Explicit opt-in and task outcome collection

1. Run `:learn on` and enter the exact phrase `ENABLE SKYFALL LEARNING`.
2. Run a small, non-sensitive V4 task that completes one registered skill. Example: create a simple synthetic presentation in the test workspace.
3. Run `:learn status` and `:learn episodes presentation_create`.
4. Expected: a generic plan episode and a terminal skill outcome episode exist. The skill episode names the registered skill and its result, not the user's natural-language objective, node parameters, artifact contents or screen data.
5. Run one deliberately invalid/non-sensitive task that produces a terminal skill failure. Confirm only the definitely failed registered skill is recorded as failed.
6. Cancel another task or interrupt the test runtime. Expected: cancellation, paused, interrupted and exceptional exits do not create a success/failure learning episode.
7. In a disposable, non-sensitive test application, exercise `:hybrid <task>` in DRY_RUN. Expected: no hybrid success episode is created.
8. Exercise one harmless LIVE hybrid action with the target app visible, Stop controls active and the required approval flow followed. Type `DONE` only after independently checking the requested result. Expected: exactly one `hybrid_task` success episode is added, containing only step/dispatch/replan counters and fixed identifiers.
9. Repeat with a stopped, failed, pending or outcome-unknown run. Expected: no additional hybrid success episode is recorded. Never use a secret-bearing or confidential window for this test.

## 3. Feedback and local reflection

1. Copy a test episode ID from `:learn episodes`.
2. Run `:learn feedback <episode-id> helpful` and confirm the rating appears in the episode review.
3. Run `:learn reflect <episode-id>`. Confirm reflection uses the already configured local Ollama model and does not download another model.
4. Review facts with `:learn facts <query>`; every new fact must show `verified=False`.
5. Review any skill candidate with `:learn skill <skill-id>`. It must be descriptive metadata only, must declare no execution authority, and must not appear in the frozen runtime registry.
6. Measure Ollama reflection latency and VRAM use. Record model name, elapsed time, peak VRAM, and whether the model was unloaded/released after use.

## 4. Fact verification and future proposal recall

1. Choose one non-sensitive fact that can be independently checked.
2. Verify it with `:learn verify <fact-id>` and enter the exact ID-bound confirmation phrase shown by the CLI.
3. The CLI must display the exact fact fields before asking for the ID-bound confirmation. Confirm the fact now has `verified=True`, `verified_by=user`, a non-empty verification timestamp and a SHA-256 digest. A bare `verified=1` bit or missing/mismatched digest must not be trusted.
4. In a disposable test database, edit the fact's subject/object/confidence after verification. Confirm `:learn facts` reports it as unverified and planner recall excludes it.
5. Review a descriptive skill candidate with `:learn skill <id>`. Run `:learn approve <id>`; the CLI displays the full canonical procedure specification and registry binding before asking for the typed confirmation. Approve only after checking the displayed steps and postconditions.
6. Confirm the approval write compares the stored specification to the exact specification previewed before the prompt; a concurrent edit must reject approval and require a fresh review. Confirm the candidate remains a draft/validated descriptive record with separate user approval metadata; it must not become a runtime-active/executable skill or enter the frozen registry.
7. Submit a related new V4 proposal. Confirm the planner receives only relevant verified facts, current-registry skill outcomes and explicitly approved descriptive templates as bounded, separate untrusted context.
8. Confirm the user objective and registered skill catalog are unchanged, and the proposal still passes the normal deterministic validator, PolicyGate, approval and observation-freshness requirements. The final plan must use registered skills only.
9. Change the frozen registry in a test build. Confirm old skill outcomes and procedure approvals are revoked and no longer recalled.

## 5. Pause, selective deletion and erase

1. Run `:learn off` and enter `DISABLE SKYFALL LEARNING`.
2. Confirm `:learn status` shows planner recall paused. Manual read-only inspection must still work.
3. Try `:learn fact-add`, `:learn verify <id>`, `:learn reflect <id>`, `:learn approve <id>` and `:learn retire <id>`. Each must refuse before collecting new text or prompting for a blocked write.
4. Use exact typed confirmation to forget one source episode. Confirm its feedback and reflection-derived facts/skills disappear too.
5. Forget one standalone fact and one skill candidate while paused. Confirm all three deletions are reflected in status counts.
6. Re-enable learning, then run `:learn erase` and enter `ERASE SKYFALL LEARNING`.
7. Expected: episodes, feedback, facts and skills are gone; learning is disabled; counts are zero.

## 6. Existing database upgrade

1. Copy a representative pre-SLE V4 database to a disposable path.
2. Record counts and sample IDs for existing plans, approvals, artifacts, task scopes and other V4 tables.
3. Start the new build against the copy and allow the SLE v1→v8 migration.
4. Confirm the SLE tables are added, legacy fact verification flags without explicit user/timestamp metadata are downgraded to unverified, and all pre-existing V4 rows/counts/IDs remain unchanged.
5. Restart the application and confirm migration is idempotent.
6. Confirm v7 revokes any pre-filter advisory approvals and that approved procedure text must be re-reviewed under the descriptive-only validator.
7. Do not point the test build at the user's only live database until this copy-based test passes.

## Acceptance record

Fill this record during the physical test:

| Field | Result |
|---|---|
| Git commit | |
| Windows build | |
| Python version | |
| Ollama model | |
| GPU / driver | |
| Baseline / peak VRAM | |
| Reflection latency | |
| Database upgrade check | |
| Opt-in / pause / erase | |
| Recall / verification | |
| Cancellation / interruption | |
| Overall result | PASS / FAIL / BLOCKED |
| Notes / logs path | |

A successful CI run is necessary but not sufficient. SLE is not production-ready until this physical acceptance is completed and any failures are fixed.
