# V3 audit and stabilization record (milestone M0)

Baseline: `54c14cf` (GitHub `main`) + `9e5f002` (V3) + `42a2fc3` (V3 review fixes). Neither V3 commit was on GitHub when this
audit started (verified against the live remote). Audit environment: Linux sandbox, 1 CPU core, Python 3.12, real FFmpeg 6.1.
**Nothing in this document was verified on Windows unless it says so, and no Windows run has been performed by the author.**

| Area | Status | Evidence |
|---|---|---|
| V2 regression tests | Verified (Linux) | Existing V2/V2.1 tests unchanged except 2 lines that make two tests portable; full suite green. Windows-only tests are skipped here, not passed. |
| Voice / creator pipeline regressions | Verified (Linux, fakes + real FFmpeg) | Full suite green; no behaviour change in those modules during M0. |
| Dependency / packaging parity | **Fixed** | `keyring` was already in `requirements.txt` (CI installs it). The reproducible gap: `requirements-dev.txt` did **not** include runtime requirements, so a dev-only install could not import 6 test modules (`keyring`, `numpy` missing). Now `-r requirements.txt` is included and `tests/test_packaging.py` guards import-vs-requirements parity. In a clean venv with only declared requirements the suite passes. |
| Ctrl+C during a task | **Fixed** (was reproducible) | `KeyboardInterrupt` escaped `main()`: whole session ended, remaining commands unread, task row left `running`. Now the task is cancelled (`cancelled`, `E_SEC_02`), logged, and the session continues; voice watcher is stopped. Tests added (typed and voice session). |
| FFmpeg timeout / cancellation | Verified OK, no fix needed | Real 1080p encodes: stop ~2.2 s, timeout ~2.5 s, Ctrl+C ~2.0 s; zero leftover `ffmpeg` processes; no partial files; a normal job works afterwards. Locked in by `tests/test_v3_cancellation_real.py`. |
| Linux process-tree test race | **Not reproduced** | 10 idle runs, 6 runs with 3 CPU hogs on 1 core, 5 runs with 12 hogs on 1 core (all process-tree tests): 100 % pass. A structural exposure exists (the timeout variant uses a fixed 0.8 s deadline), but no failure was observed, so no change was made. If you have a failing log, please share it. |
| One transient failure | **Unexplained** | On the first run of the new real-cancellation tests, 3 tests reported a surviving process whose command line contained the test clip name. It could not be reproduced in 7 later runs (alone, together with other files, and in a standalone probe). The helper now reports pid/ppid/status/command of any survivor. |
| Windows process-tree termination | **Not verified on Windows** | Logic covered by mock tests on every OS; real behaviour covered by opt-in `windows_real` test, which only runs on Windows (it runs in the Windows CI job). |
| Emergency-stop reliability on Windows | **Not verified on Windows** | Reviewed code: hook-registration failure is reported (not silent); Ctrl+C now works as a per-task stop; voice stop exists. Likely limitation (unverified): global keyboard hooks may not receive keys while an *elevated* window has focus, so Ctrl+C in the Skyfall console and voice stop are the more dependable stops there. |
| Windows acceptance tests | **Open** | `tests/V3_ACCEPTANCE.md` sections A, A2, B and the V2 acceptance runner are manual and unrun. CI now runs on pushes to `v3-*`/`v4-*` and installs FFmpeg best-effort, so the next push to GitHub will produce the first Windows evidence. That workflow change itself is untested until it runs on GitHub. |

## Known V3 acceptance gaps (carry into V4)
1. No Windows run of the V3/V4 suite exists yet (CI will provide one once the branch is on GitHub).
2. Real microphone, wake word, Hindi accuracy, SAPI speech, Edge thumbnail rendering and real Blender are untested.
3. The Windows Job Object/taskkill path has never executed against a real process tree.
4. Emergency-stop hotkeys under elevated windows are unverified.
5. Task rows can still be left `running` if the whole process is killed (power loss, force-kill). V4 crash recovery (M4) addresses this.
