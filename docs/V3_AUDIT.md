# V3 audit and stabilization record (milestone M0)

Baseline: `54c14cf` (GitHub `main`) + `9e5f002` (V3) + `42a2fc3` (V3 review fixes). Neither V3 commit was on GitHub when this
audit started (verified against the live remote). Audit environment: Linux sandbox, 1 CPU core, Python 3.12, real FFmpeg 6.1.
**This document was initially written before Windows CI.** GitHub Actions run [51038286670](https://github.com/Warrior1012/Skyfall/actions/runs/51038286670) subsequently completed successfully on 2026-12-22: **466 passed, 19 skipped**, on `windows-latest`, with FFmpeg 9.1 installed. The Windows-only real process-tree test is not listed among skips and therefore ran in that job. Interactive desktop acceptance remains skipped and is not claimed as verified.

| Area | Status | Evidence |
|---|---|---|
| V2 regression tests | Verified (Linux) | Existing V2/V2.1 tests unchanged except 2 lines that make two tests portable; full suite green. Windows-only tests are skipped here, not passed. |
| Voice / creator pipeline regressions | Verified (Linux, fakes + real FFmpeg) | Full suite green; no behaviour change in those modules during M0. |
| Dependency / packaging parity | **Fixed** | `keyring` was already in `requirements.txt` (CI installs it). The reproducible gap: `requirements-dev.txt` did **not** include runtime requirements, so a dev-only install could not import 6 test modules (`keyring`, `numpy` missing). Now `-r requirements.txt` is included and `tests/test_packaging.py` guards import-vs-requirements parity. In a clean venv with only declared requirements the suite passes. |
| Ctrl+C during a task | **Fixed** (was reproducible) | `KeyboardInterrupt` escaped `main()`: whole session ended, remaining commands unread, task row left `running`. Now the task is cancelled (`cancelled`, `E_SEC_02`), logged, and the session continues; voice watcher is stopped. Tests added (typed and voice session). |
| FFmpeg timeout / cancellation | Verified OK, no fix needed | Real 1080p encodes: stop ~2.2 s, timeout ~2.5 s, Ctrl+C ~2.0 s; zero leftover `ffmpeg` processes; no partial files; a normal job works afterwards. Locked in by `tests/test_v3_cancellation_real.py`. |
| Linux process-tree test race | **Not reproduced** | 10 idle runs, 6 runs with 3 CPU hogs on 1 core, 5 runs with 12 hogs on 1 core (all process-tree tests): 100 % pass. A structural exposure exists (the timeout variant uses a fixed 0.8 s deadline), but no failure was observed, so no change was made. If you have a failing log, please share it. |
| One transient failure | **Unexplained** | On the first run of the new real-cancellation tests, 3 tests reported a surviving process whose command line contained the test clip name. It could not be reproduced in 7 later runs (alone, together with other files, and in a standalone probe). The helper now reports pid/ppid/status/command of any survivor. |
| Windows process-tree termination | **Verified in Windows CI** | The real `windows_real` process-tree test ran in workflow 51038286670 and was not skipped; the job completed successfully. This is CI evidence, not a manual desktop acceptance test. |
| Emergency-stop reliability on Windows | **Not verified on Windows** | Reviewed code: hook-registration failure is reported (not silent); Ctrl+C now works as a per-task stop; voice stop exists. Likely limitation (unverified): global keyboard hooks may not receive keys while an *elevated* window has focus, so Ctrl+C in the Skyfall console and voice stop are the more dependable stops there. |
| Windows acceptance tests | **Partially verified** | Automated Windows CI passed as recorded above. `tests/V3_ACCEPTANCE.md` sections A, A2, B and the V2 acceptance runner remain manual and unrun; interactive desktop smoke tests were skipped. |

## Known V3 acceptance gaps (carry into V4)
1. Real microphone, wake word, Hindi/Hinglish accuracy, SAPI speech, Edge thumbnail rendering and real Blender remain unverified by interactive acceptance.
2. Interactive Windows desktop smoke tests remain skipped in CI; elevated-window emergency-stop behavior is unverified.
3. The Windows process-tree termination test has passed in automated CI, but this does not prove every real desktop child-process scenario.
4. Task rows can still be left `running` if the whole process is killed (power loss, force-kill). V4 state and recovery milestones address this.


## V4 pre-orchestration hardening (M0.5a, 2026-12-22)

- OCR-click permission classification now evaluates the requested visible label rather than the application/window name.
- Application launching now uses an explicit alias allow-list and no longer guesses executable names, searches PATH for arbitrary programs, or launches arbitrary Start Menu shortcuts. Shells, WSL and language interpreters remain blocked.
- Windows-key shortcuts are blocked in desktop input, including the Run and Power User menus; Ctrl+Shift+Esc is also blocked.
- Launching an app or URL now requires an affirmative L2 confirmation. Voice cannot grant L3 approval; L3 requires typed approval at the Skyfall console.
- Unknown ASR confidence now fails closed (0.0), and raw OCR match text is no longer persisted in task-step details.
- Tests were added/updated for each policy change. The CI result for this commit is the next validation gate; no result is claimed until GitHub Actions completes.


## V4 pre-orchestration hardening updates

### M0.5b-c (2026-12-22)
- Voice L3 approval is typed-only; missing ASR token confidence fails closed.
- StopWatcher pause/stop uses a synchronized lifecycle and verifies worker termination; microphone capture is exclusive and Silero/Whisper inference is serialized.
- Local Ollama requests use bounded prompt/response sizes, output limits, a 4K context and `keep_alive: 0`.
- Cloud calls use provider-specific HTTPS host/path allowlists, bounded plain-text messages/responses, sensitive-pattern checks, output token limits and cancellation checks.
- Paid BYOK calls require explicit non-zero prices and durable SQLite spend reservations before network requests; the hard cap cannot exceed US$1.
- FFmpeg partial-output cleanup retries transient Windows file-lock failures after child-process termination.

### M0.5c browser and privacy work
- Browser URL discovery only trusts the known browser-owned address AutomationIds; generic Edit descendants are not treated as address bars.
- Unsupported browser families fail closed; localhost and IPv4/IPv6 literal URLs can be parsed without dropping privacy context.
- `BLOCK_ALL` rules are enforced for matching action targets and capture, while `SKIP_CAPTURE` remains a capture-only rule.

### M0.5d history privacy
- When `save_history=False`, task instructions, checkpoints, step details and undo metadata are redacted at the database write boundary.
