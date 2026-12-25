# Changelog

## Repository documentation cleanup (2026-12-25)

### Changed
- Replaced the oversized, branch-mixed root README with a current project overview, setup/run instructions, accurate branch boundaries and explicit limitations.
- Added `docs/README.md` as the documentation index.
- Added `docs/PROJECT_STATUS.md` as the single M21–M29 implementation tracker. No milestone is marked complete merely because a design or partial implementation exists.
- Clarified that the V4 DAG PolicyGate and hybrid SafetyGate-based approval path are not yet unified.
- Expanded `.gitignore` for local Python caches, test output, build artifacts, SQLite files, logs and OS-generated files.
- Added `.editorconfig` and enabled pull-request CI triggers for `main`, `v3-*` and `v4-*` target branches.

### Not changed
- No application source files, test fixtures, historical audit documents or Git history were deleted.
- No feature was marked production-ready.
- No test or physical Windows acceptance result is claimed by this documentation-only cleanup.

## V4 foundation, milestone M0: V3 stabilization (branch `v4-foundation`)

### Fixed
- **Ctrl+C during a task ended the whole session** and left the task row `running`. It now cancels only that task (`cancelled`, `E_SEC_02`), records it, and keeps the session (typed and voice).
- **Dev setup was not self-sufficient:** `requirements-dev.txt` now includes `-r requirements.txt` (a dev-only install could not import `keyring`/`numpy`).

### Added
- `tests/test_packaging.py`: every third-party import must be declared; dev requirements must include runtime; CI must cover `v4-*` and print skip reasons.
- `tests/test_v3_cancellation_real.py`: real FFmpeg stop/timeout/Ctrl+C tests that also check for leftover processes and partial files.
- CI (`windows-tests.yml`) runs on pushes to `v3-*`/`v4-*`, installs FFmpeg best-effort and prints skip reasons.
- `docs/V3_AUDIT.md` (what was verified, fixed, not reproduced, or not verifiable) and `docs/V4_FOUNDATION_PLAN.md`.

### Investigated, no change
- Linux process-tree test race: not reproduced in 21 loaded and idle runs. FFmpeg timeout/cancellation: verified correct on real encodes.

## V3 review fixes (branch `v3-voice-creator`, second commit)

### Fixed
- **NVENC auto-detection never worked.** `run_bounded()` discarded stdout, but FFmpeg prints `-encoders` on stdout, so the encoder list was always empty. Added `run_bounded_output()` (separate stdout/stderr capture to temp files, bounded tails, optional `env`/`cwd`); `run_bounded()` keeps its `(exit_code, stderr)` contract. NVENC is detected from a real encoder row (`V... h264_nvenc`), failed listings are not cached, and a selected NVENC encode that fails still falls back to libx264.
- **Git bundle was unusable.** It had been created from a shallow clone, so history objects were missing. The repository is now unshallowed and the bundle is validated in a fresh empty repository (`git fetch`, `git log`, `git fsck --full`).
- **Cancellation left child processes running.** Stop requests, timeouts and Ctrl+C now terminate the entire process tree of FFmpeg, Blender and the headless browser: POSIX process group/session with SIGTERM then SIGKILL; Windows Job Object (kill-on-close) plus `taskkill /PID <pid> /T /F` fallback. Stragglers are also cleaned after a normal exit.
- **Blender validator could be bypassed.** The previous AST check missed `import bpy as b`, `from bpy import ops`, `ops = bpy.ops` aliasing, `sys.modules["os"]`, `bpy.data.images.load`, `libraries.load`, `texts.load`, script shader nodes and more. It is now an exact allow-list of the node types, attributes, module members, `bpy` chains, operators and file-path sources used by the shipped script, with no slack (a test enforces that). Blender also runs with `PYTHON*`/`BLENDER_USER_*`/`BLENDER_SYSTEM_*` removed from its environment and the output folder as working directory.

### Documentation
- README and this changelog now state that the Blender validator is an integrity tripwire, not a sandbox, and that `voice_normalizer.py` is a deterministic phrase normalizer, not NLU or a planner. The V3.1 NLU/planning layer is listed as planned, not implemented.

### Tests
- Added `tests/test_v3_review_fixes.py`: NVENC selection/fallback (including real-process wrappers that print the encoder list on stdout), `run_bounded_output`, real process-tree termination on Linux, mock-based coverage of the Windows branch, an opt-in `windows_real` test, validator attack/regression cases, environment/cwd hardening, and documentation-accuracy checks. Mutation checks confirmed each new test group fails when its original bug is re-introduced.

## V3 + V2.1 (branch `v3-voice-creator`)

### Fixed (V2.1 audit)
- Audit rows for P0 input, OCR click and voice actions silently failed to save (execution layer not allowed by the database). Schema v3 adds the layers and migrates existing databases.
- `update_task` no longer erases a saved checkpoint or error code on status-only updates.
- The monthly budget cap no longer forgets earlier spend after the 14-day cleanup.
- App targeting no longer lets a browser tab titled "notepad" shadow Notepad; confirmation prompts name the window.
- Clicking controls labelled delete/send/pay/submit/install/reset etc. needs explicit approval.
- More executable and macro-capable file types need approval.
- File search includes OneDrive-redirected Desktop/Documents/Downloads.

### Added (V3)
- Hands-free voice sessions: wake word, Hindi/Hinglish commands, spoken L2/L3 confirmations (L3 needs a spoken random code), numbered voice choices, spoken stop watcher, Windows SAPI text-to-speech, transcript confidence, cached Whisper model, opt-in CUDA.
- Creator tools: FFmpeg (info, trim, audio, vertical, compress, frame), HTML pages and 1280x720 thumbnails, Blender low-poly characters (robot, hero, creature) with a statically validated script.
- Tests: hardening, voice, creator (real FFmpeg) and end-to-end agent flows.

## V4 foundation (branch: v4-foundation)

### Added
- Versioned contracts, frozen skill registry and strict JSON plan validation.
- Confined task workspaces, atomic artifact writes, quotas and file verification.
- Namespaced V4 SQLite state, typed single-use approvals, output-level taint,
  sequential execution and startup-only crash recovery.
- Local-Ollama-only structured plan proposer; malformed plans are rejected.
- Workspace-scoped V3 creator adapters and offline editable PowerPoint output.
- Guided `skyfall_v4.py` CLI with plan preview, RUN gate, just-in-time typed
  approvals and startup recovery reporting without automatic replay.

### Not yet complete
- Voice-front-end integration into V4 natural-language planning.
- Richer desktop workflows: typed input, keyboard, app launching and cross-app
  Observe–Act–Verify loops. Current V4 desktop skills only inspect UIA and click
  an exact fresh-snapshot control.
- URL-first research and isolated coding agent (intentionally deferred).
- Physical Windows desktop, microphone, Edge, FFmpeg and Blender acceptance.


### M12: opt-in local memory
- Added a separate FTS5 note store, disabled by default, with explicit enable,
  save, recall, single-note delete and delete-all confirmations.
- No automatic capture and no memory injection into model prompts; notes are
  plain text on disk and credential-like strings are rejected conservatively.

### M13: bounded HTTPS research capture
- Added one-URL-per-node public HTTPS capture with DNS/IP pinning, TLS hostname validation,
  no redirects, no URL credentials, content-type checks and strict response limits.
- Scripts, styles, forms, frames, SVG and hidden HTML elements are excluded; captured
  source text remains untrusted and is not automatically inserted into model prompts.


### M14: local quote-grounded research synthesis
- Added a separate skill that accepts two M13 capture artifacts and uses only
  the configured local Ollama generator; cloud fallback is not available.
- Strict JSON validation rejects duplicate keys, extra fields and malformed findings.
- Every generated finding must include a verbatim quote that is an exact
  substring of the cited source. Reports include source URLs and text hashes.
- Reports are explicitly drafts: quote matching does not prove entailment, so
  users must review every paraphrase. Outputs retain untrusted taint.


### M15: exact UIA Edit text entry
- Added a dedicated text-entry skill requiring a fresh inspection snapshot and
  an exact visible, enabled UIA Edit control match.
- Typed L3 approval is required; the value parameter is sensitive and never
  appears in the skill result or durable parameter history.
- Password fields and unknown password-status providers fail closed.
- Uses UIA set_edit_text only; no keyboard, clipboard, coordinate or OCR fallback.
- Reads the value back in memory for verification without returning the value.


### M16: optional one-shot local voice task dictation
- Added an explicit `:voice` CLI command with a second typed `START VOICE`
  opt-in before opening the microphone.
- Captures exactly one utterance locally, discards audio after transcription,
  enforces a 15-second recording budget, a 500-character task limit and a
  minimum confidence threshold of 0.45.
- Voice only supplies task text. The normal plan preview, typed RUN gate and
  typed per-action YES/APPROVE approvals remain unchanged.
- Voice dependencies remain optional in requirements-voice.txt.


### M17: local review-only code edit proposals
- Added a local-Ollama code proposal skill for one explicitly imported UTF-8
  source file at a time.
- Produces a candidate file and unified diff in the task workspace. The original
  imported file is not overwritten; no repository path is written and no code
  or test command is executed.
- Rejects duplicate/invalid JSON, oversized content and common credential
  patterns; treats source content as untrusted data.
- Performs syntax-only validation for Python, JSON and TOML. All candidates
  remain untrusted and require human review and manual testing.
