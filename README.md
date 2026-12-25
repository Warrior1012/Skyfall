# Skyfall


**Windows-first · Local-first · Safety-first desktop automation**

Skyfall is an early-stage Windows desktop automation project. It is being built toward a desktop operator that can discover applications, inspect their state, perform bounded actions, verify outcomes, and accept user corrections.

Skyfall is **not yet a general autonomous agent**. The command router is deterministic and allowlisted. P0–P3 capabilities are now present on `main`, but they remain bounded tools with explicit limitations; they do not amount to autonomous multi-step planning.

| Project detail | Current value |
|---|---|
| Platform | Windows 10 / 11 |
| Language | Python 3.11 recommended |
| Interface | PowerShell / terminal CLI |
| Default privacy mode | `PRIVATE` |
| Persistence | SQLite |
| Default inference | Local/offline where supported; no cloud fallback in PRIVATE mode |
| Repository | [Warrior1012/Skyfall](https://github.com/Warrior1012/Skyfall) |

---

## Contents

- [Project status](#project-status)
- [Capabilities by phase](#capabilities-by-phase)
- [Architecture](#architecture)
- [Execution flow](#execution-flow)
- [Safety and privacy](#safety-and-privacy)
- [Requirements and installation](#requirements-and-installation)
- [Run Skyfall](#run-skyfall)
- [Hybrid UIA runtime](#hybrid-uia-runtime)
- [Local stdio MCP Host](#local-stdio-mcp-host-windows)
- [Command reference](#command-reference)
- [Voice input setup](#voice-input-setup)
- [Testing and acceptance](#testing-and-acceptance)
- [Known limitations](#known-limitations)
- [Roadmap](#roadmap)
- [Development principles](#development-principles)

---

## Project status

### What is on `main`

The current `main` branch contains the V1 safe core, V2 desktop-observation foundation, and the merged P0–P3 capabilities:

- Deterministic command routing; unsupported instructions are rejected rather than run as shell commands.
- Windows application discovery and launch, URL opening, bounded folder lookup, file search, and numbered selection when results are ambiguous.
- SQLite task, step, settings, provider-usage, artifact, and security-event persistence.
- Privacy modes, permission levels, hard-block rules, and cooperative stop controls.
- Windows UI Automation (UIA) window discovery, bounded observation, and exact-name control clicking.
- Privacy-gated, confirmation-gated DXcam capture cropped to the selected window and held in memory.
- Local RapidOCR / ONNX Runtime CPU text recognition.
- Generic foreground keyboard/mouse input, bounded coordinate actions, and exact unique OCR-grounded text clicking.
- Opt-in Windows cross-application acceptance tests for UIA, capture, and OCR.
- Local OpenCV geometric visual candidates, exposed through screen analysis and a dedicated command.
- Optional, explicitly confirmed push-to-talk voice input using local VAD and CPU transcription.
- **V3 (branch `v3-voice-creator`, not yet merged):** hands-free voice sessions (wake word, Hindi/Hinglish commands, spoken confirmations, spoken stop), local text-to-speech, and deterministic creator tools for FFmpeg video edits, HTML pages/thumbnails and Blender low-poly characters.
- **V2.1 audit fixes (same branch):** audit rows for input/voice actions now save, monthly budget no longer forgets spend, safer window targeting, stricter risky-click approval.

These are controlled, bounded capabilities. Skyfall does not yet plan and execute arbitrary multi-step tasks autonomously.

### Implemented phases on `main`

| Phase | Scope | GitHub status |
|---|---|---|
| V1 / V1.1 | Safe core, Windows/file tools, SQLite, privacy and permission hardening | On `main` |
| V2.0-alpha | UIA observation, privacy-gated screen capture, OCR, controlled UIA clicks | On `main` |
| P0 | Generic desktop input, OCR-grounded text click, traversal/stop/privacy hardening | Merged ([PR #1](https://github.com/Warrior1012/Skyfall/pull/1)) |
| P1 | Opt-in real-Windows cross-application acceptance suite | Merged ([PR #7](https://github.com/Warrior1012/Skyfall/pull/7)) |
| P2 | Local OpenCV geometric visual-control candidate detection | Merged ([PR #8](https://github.com/Warrior1012/Skyfall/pull/8)) |
| P3 | Local push-to-talk voice command input | Merged ([PR #9](https://github.com/Warrior1012/Skyfall/pull/9)) |
| V2.1 | Audit fixes: DB layer migration, budget retention, window targeting, risky-label approval, search roots | Branch `v3-voice-creator` |
| V3 | Hands-free voice (wake word, TTS, spoken confirm/stop, Hindi/Hinglish) and creator tools (FFmpeg, HTML/thumbnail, Blender) | Branch `v3-voice-creator` |

P1 is an acceptance-testing phase, **not** the autonomous task planner. Hosted CI validates the automated suite; interactive desktop and physical microphone acceptance still require testing on a real Windows machine.

---

## Capabilities by phase

### V1.0 — Safe-core foundation

The original core is organized around six responsibilities:

- `agent.py` — CLI entry point and task execution.
- `router.py` — deterministic parsing of supported commands.
- `llm_provider.py` — optional provider adapters, separated from OS execution.
- `safety.py` — privacy policy, permission checks, and stop controls.
- `tools.py` — Windows and filesystem operations.
- `db.py` — SQLite persistence and audit records.

The V1 architecture established a local-first default, a fail-closed command policy, permission levels, task history, and separation between model providers and Windows actions.

### V1.1 — Reliability and security hardening

The V1.1 series improved:

- Privacy blocklist seeding for sensitive apps, browser contexts, and financial/password-related windows.
- Fail-closed permission classification and hard-block patterns for destructive system operations.
- Path validation for UNC/device paths and executable/script launches.
- Provider endpoint, credential, privacy-mode, and budget checks.
- SQLite WAL mode, foreign keys, constraints, indexes, connection cleanup, retention, and migrations.
- Bounded file-search traversal, generated-directory exclusions, and cooperative stop checks.
- Regression coverage for safety, database, provider, app-discovery, and file-selection behavior.

### V1.1.1 — Application and folder discovery

- Safe discovery of common Windows applications and popular installed apps.
- Trusted executable locations and exact Start Menu shortcut lookup.
- Restricted system utilities and command shells remain blocked from ordinary app launch.
- Folder lookup by name with bounded depth and excluded system/dependency directories.
- Numbered candidate selection when multiple folders match; no silent guessing.

### V1.1.2 — File-search selection

- Search returns files by name, not directory names.
- Results show numbered choices and full paths.
- The user selects a result or enters `0` to cancel.
- Invalid selection is rejected and requested again.
- The selected path still passes path-safety and permission checks.
- Executable and script files require explicit approval.

### V2.0-alpha — Desktop observation and controlled UIA

Implemented on `main`:

- Active and selected top-level window discovery.
- Target resolution by process name, title text, PID, or HWND.
- Bounded UIA metadata observation: visible controls, names, types, automation IDs, enabled state, bounds, and a fingerprint.
- Browser URL discovery for supported browsers. Capture fails closed if the URL cannot be verified.
- Privacy checks before UIA inspection or capture.
- DXcam monitor/output selection, selected-window crop, in-memory frame handling, and camera cleanup.
- OpenCV frame comparison as a supporting signal after a UIA click.
- Local RapidOCR / ONNX Runtime CPU text extraction with confidence and desktop-coordinate bounds.
- An expected-text postcondition for a bounded single click-and-check workflow.

A UIA or frame change is evidence that the interface changed; it does not prove that the user's broader goal was completed.

### P0 — Generic input and privacy hardening (on main)

Implemented capabilities:

- Foreground-window text entry.
- Validated key combinations, with protected Windows secure-attention sequence blocked.
- Bounded scrolling.
- Coordinate clicks restricted to the selected window's bounds.
- Exact unique OCR-text matching before a coordinate click.
- Cooperative stop checks around input dispatch.
- Bounded UIA traversal and capture blocking when the standard UIA IsPassword property marks an Edit control as a password; unavailable/erroring metadata fails closed.

Input dispatch is reported as dispatched, not as semantic success. Some UIA providers expose eager descendant enumeration that can block inside the provider before Python can enforce a timeout.

### P1 — Real Windows acceptance suite (on main)

Implemented opt-in test framework for real, interactive desktop applications:

- Opt-in tests for actual app-window resolution, UIA observation, in-memory capture, and local OCR.
- Configurable process targets via `SKYFALL_TEST_APP_TARGETS`.
- Browser URL verification against a local test fixture.
- A real-browser Observe-Act-Verify acceptance test: confirm initial text, invoke one exact UIA button, then require the expected OCR postcondition.
- Instructions and app matrix in [tests/CROSS_APP_ACCEPTANCE.md](tests/CROSS_APP_ACCEPTANCE.md).

These tests are deliberately separate from ordinary CI because a GitHub-hosted runner does not provide a dependable interactive user desktop. Calculator may be hosted by `ApplicationFrameHost.exe`; process names should be verified rather than assumed.

### P2 — Visual control candidates (on main)

Implemented local OpenCV geometry analysis:

- Finds plausible rectangular or compact regions from image edges and contours.
- Returns candidate bounds, center coordinates, and heuristic ranking scores.
- Integrates with screen analysis and the `detect visual controls` command.
- Keeps frames in memory and does not call a cloud vision API.

This is **not** a trained object detector or a visual-language model. It does not know whether a candidate is a Save button, icon, card, or decoration. Scores are heuristics, not probabilities. Candidate detection is observation-only; it does not automatically click a candidate.

### P3 — Local voice command input (on main)

Implemented push-to-talk voice input:

1. User types `voice` in the CLI.
2. Skyfall asks for L2 confirmation before microphone capture.
3. The default microphone is sampled at 16 kHz.
4. Silero VAD detects speech and trailing silence.
5. Faster-Whisper transcribes the in-memory audio on CPU using `int8`.
6. The transcript is passed through the same deterministic command router and action safety checks as typed text.
7. Unsupported or ambiguous wording is rejected; Skyfall does not invent an action.

Voice input is command dictation, not an always-listening assistant. There is no wake-word service, continuous conversation, TTS, or free-form LLM task planner in this phase.

---

### V2.1 — Audit fixes (on branch `v3-voice-creator`)

- `task_steps` now accepts the layers the agent really uses (`INPUT`, `VISUAL_INPUT`, `VOICE_LOCAL`, `CREATOR`). Before this fix, audit rows for P0 input actions, OCR clicks and voice actions failed to save (the error was swallowed). Existing databases are migrated automatically (schema version 3).
- `update_task` changes only the fields it is given, so a status update no longer wipes a saved checkpoint.
- The monthly spend cap keeps the current month's cost rows (they hold no prompt content), so startup cleanup cannot make Skyfall forget spend.
- App targeting prefers a real process match; a browser tab whose title contains the app name no longer shadows the app. Confirmation prompts show the window that will be acted on.
- Clicking a control whose label means delete / send / pay / submit / install / reset etc. needs explicit approval (L3), not just YES.
- More dangerous file types are treated as executable (macro Office files, `.chm`, `.iso`, `.vhd(x)`, `.appx`, `.rdp`, `.settingcontent-ms`, `.library-ms`, `.search-ms`, and others).
- File search also covers Desktop/Documents/Downloads redirected into OneDrive.

### V3 — Hands-free voice and creator tools (on branch `v3-voice-creator`)

**Voice (all local; audio is never saved):**

- `voice session` starts hands-free control after a typed L2 YES (or run `python agent.py --voice`). Say the wake word **“Skyfall”** then a command. Speech without the wake word is discarded.
- Commands can be English, Hindi (Devanagari) or Hinglish, for example “Skyfall, notepad kholo”, “resume dhundo”, “windows dikhao”. **`voice_normalizer.py` is a deterministic phrase normalizer** (fixed patterns and word lists) that rewrites a small set of known phrasings into the existing router commands. It is **not a general natural-language-understanding system and not a task planner**: it does not support arbitrary natural-language requests or multi-step workflows, and anything it does not recognise is refused, never guessed. A separate V3.1 layer (local NLU + task planning that produces validated, structured tool plans for the existing router and safety gate) is planned but **not implemented**.
- Confirmations are spoken: L2 needs a clear “yes / haan”; L3 needs “approve” plus a random two-digit code read aloud, so TV audio or a stray “yes” cannot approve a dangerous action. Unclear, noisy or low-confidence answers count as **no**.
- Numbered file/folder choices can be answered by voice (“two”, “दो”, “cancel”).
- While an action runs, a stop-word watcher listens for “stop / ruko / रुको” and triggers the same stop signal as Ctrl+Alt+Esc.
- Results are spoken as short privacy-safe summaries; OCR/UI text is never read aloud and full folder paths are shortened to file names.
- Text-to-speech uses Windows SAPI (no network). Hindi text is only spoken if a Hindi voice is installed.
- Transcripts carry a confidence score; the Whisper model is loaded once per run. CUDA is opt-in with `SKYFALL_WHISPER_DEVICE=cuda`.

**Creator tools (fixed templates, no model-written code):**

- FFmpeg: `video info | trim | audio | vertical | compress | frame`. Runs without a shell, never overwrites, writes only to the Skyfall creator folder, and verifies each output by probing it. NVENC is used when FFmpeg's `-encoders` listing (printed on stdout) reports a `h264_nvenc` encoder; if that encode fails (for example no NVIDIA GPU), Skyfall automatically retries with libx264. `SKYFALL_VIDEO_ENCODER` can force `libx264` or `h264_nvenc`.
- Child processes: FFmpeg, Blender and the headless browser run in their own process group (POSIX) or Windows Job Object. On a stop request, timeout or Ctrl+C the **whole process tree** is terminated and reaped (with `taskkill /T /F` as a Windows fallback), and stragglers are cleaned up after a normal exit. The Windows branch is covered by mock-based unit tests on every platform plus an opt-in real-Windows test (`windows_real` in `tests/test_v3_review_fixes.py`, which runs in the Windows CI job).
- HTML: `make html landing | portfolio | links` and `make thumbnail` (1280x720 PNG rendered by headless Edge/Chrome). All text is escaped, colours are validated, images are checked by their real file signature and embedded, and every page carries a Content-Security-Policy that blocks scripts and network access.
- Blender: `make blender character robot | hero | creature` runs one shipped script in a separate background Blender process, with `PYTHON*`, `BLENDER_USER_*` and `BLENDER_SYSTEM_*` environment variables removed and the output folder as working directory. Before every run an AST validator checks the script against an **exact allow-list of the Python constructs and `bpy` APIs the script uses** (five imported modules, no aliasing, no `from` imports, no extra file/process/data-loading APIs, file paths only from the sanitised parameters). **This is an integrity tripwire for the bundled file, not a Python sandbox**: Blender still runs with your user privileges, and anyone who can edit this repository can edit the validator. The script receives only sanitised parameters and produces `.blend`, `.glb` and a preview PNG.
- Outputs go to `%LOCALAPPDATA%\Skydive-Lite\creator` (override with `SKYFALL_CREATOR_DIR`).

---

## Architecture

### Main modules

| File | Responsibility |
|---|---|
| `agent.py` | CLI lifecycle, task execution, safety authorization, dispatch, stop handling, and outcome recording. |
| `router.py` | Maps explicit supported command patterns to structured actions; returns `unknown` for unsupported input. |
| `llm_provider.py` | Optional model-provider abstraction; it is separate from Windows execution and is not a general autonomous planner. |
| `safety.py` | Privacy modes, permission levels, authorization, hard-block rules, and cooperative stop controller. |
| `tools.py` | App discovery/launch, safe path opening, folder lookup, and file search. |
| `desktop_automation.py` | Window targeting, UIA inspection/clicking, browser URL verification, DXcam capture, and frame comparison. |
| `visual_perception.py` | Local OCR, screen analysis, and geometric visual candidate integration. |
| `input_automation.py` | P0 foreground text/key/mouse input primitives with bounds and stop checks. |
| `visual_control_detection.py` | P2 OpenCV geometric candidate detection; not semantic object recognition. |
| `voice_input.py` | P3 in-memory microphone capture, Silero VAD, and Faster-Whisper transcription. |
| `voice_normalizer.py` | V3 deterministic phrase normalizer (fixed patterns; not NLU, not a planner): Hindi/Hinglish/English to router commands, wake-word, yes/no/stop and spoken-code parsing. |
| `voice_output.py` | V3 local text-to-speech through Windows SAPI with interrupt support. |
| `voice_confirm.py` | V3 spoken L2/L3 confirmations (approval code) and numbered choices. |
| `voice_session.py` | V3 wake-word session loop and the spoken stop-word watcher. |
| `creator_commands.py` | V3 strict grammar for creator commands (pure parsing). |
| `creator_common.py` | V3 safe paths, time/colour parsing, and the bounded subprocess runner (stdout/stderr capture, timeout, cooperative stop, process-tree termination) shared by creator tools. |
| `creator_ffmpeg.py` | V3 FFmpeg workflows with output verification. |
| `creator_html.py` | V3 HTML templates and thumbnail rendering. |
| `creator_blender.py`, `blender_scripts/` | V3 Blender character builder, script validator and the vetted script. |
| `creator.py` | V3 dispatcher for creator actions. |
| `db.py` | SQLite schema, migrations, settings, task history, steps, provider usage, artifacts, and security events. |
| `config.py` | Application configuration and environment-based settings. |
| `tests/` | Unit/regression tests and opt-in Windows acceptance instructions. |

All modules listed above are included in the current `main` codebase.

### SQLite data model

The database is local (`skydive.db`) and uses SQLite WAL mode, foreign keys, schema migrations, and bounded retention. The schema includes:

- `schema_migrations` — applied schema versions.
- `settings` — local settings such as privacy mode, budget, task limits, and retention.
- `privacy_blocklist` — built-in and user-managed capture-block rules.
- `tasks` and `task_steps` — task state, action, permission, and verification metadata.
- `llm_calls` — provider usage metadata.
- `artifacts` — references/metadata for generated artifacts.
- `security_events` — safety and privacy events.

API secrets and raw screenshots must not be stored in SQLite. Screen pixels and voice recordings are processed in memory, not saved as task artifacts.

### Execution layers

The architecture prefers structured, bounded tools over arbitrary shell execution:

1. Windows APIs / Python operations. (V3 creator tools are also fixed, bounded tools: FFmpeg, headless browser rendering and Blender run with argument lists, never a shell.)
2. Explicit scripts and shortcuts.
3. UI Automation for controls exposed by an application.
4. Visual perception for text and geometric candidates.
5. Optional local model support where configured.

A visual detection result is not itself permission to act. Actions remain subject to the safety gate and, where required, explicit confirmation.

---

## Execution flow

For typed commands:

1. Read one CLI instruction.
2. Parse it into a known action with the deterministic router.
3. Classify its permission level.
4. Ask for confirmation or explicit approval if required.
5. Execute the bounded Windows/filesystem/UIA/input tool.
6. Check stop state at supported checkpoints.
7. Record task outcome and security metadata in SQLite.
8. Report completion, failure, cancellation, or a request for disambiguation.

For P3 voice input, microphone capture is an explicit, separately confirmed step. Its transcript re-enters the same router; it does not bypass permissions.

The agent does not run arbitrary PowerShell, CMD, or user-supplied shell strings as a fallback for unknown instructions.

---

## Safety and privacy

### Privacy modes

| Mode | Policy |
|---|---|
| `PRIVATE` | Default. Cloud inference is blocked. Optional local inference may be used. |
| `FREE_CLOUD_OPT_IN` | Cloud use requires explicit consent and cropped/minimized payloads; sensitive payloads are blocked. |
| `PAID_BYOK` | User-provided provider credentials, explicit consent, minimized payloads, and configured budget controls. |

There is no silent fallback from `PRIVATE` to a cloud provider.

### Permission levels

| Level | Meaning |
|---|---|
| `L1_AUTO` | Low-risk action may proceed automatically. |
| `L2_CONFIRM` | Requires the user to type `YES`. |
| `L3_EXPLICIT` | Requires explicit `APPROVE`. |
| `L4_NEVER` | Hard-blocked; cannot be approved through the normal CLI. |

The safety layer blocks destructive operations such as drive formatting and attempts to disable Windows security protections. Executable/script launches require explicit approval.

### Screen and audio handling

- Sensitive windows/domains are checked against a privacy blocklist before screen capture.
- Browser capture is refused if the current URL cannot be confirmed.
- Capture is cropped to the selected window and held in memory.
- Capture queries the Windows UI Automation IsPassword property for Edit controls and blocks on TRUE or query failure. Some custom/native providers may still report incomplete accessibility metadata.
- OCR output may contain sensitive visible text. It is returned to the CLI for the current operation and must not be copied into persistent task logs.
- P3 microphone audio is held in memory and discarded after transcription; the voice module does not write audio recordings to disk.
- V3 hands-free sessions listen continuously but transcribe locally and discard anything that does not start with the wake word. Audio and transcripts of ambient speech are never saved or logged. The console always shows what was heard.
- Spoken output never includes OCR text or full file paths.
- Whisper model weights may be downloaded/cached on first use. This is model setup, not upload of microphone audio.
- Do not test with real passwords, OTPs, banking screens, private messages, or sensitive documents visible.

### Stop controls

- CLI `stop` command.
- Global `Ctrl+Alt+Esc` hotkey when the keyboard hook is available.
- Double-tap Escape as an additional stop gesture.
- Cooperative stop checks in supported loops and input/capture stages.

A stop request cannot guarantee that an OS call already in progress is instantly reversible.

---

## Requirements and installation

### Requirements

- Windows 10 or Windows 11.
- Python 3.11 recommended.
- Git.
- PowerShell.
- A working display session for UIA/DXcam desktop features.
- A microphone only if using the optional P3 voice feature.

### Clone and create a virtual environment

Open PowerShell:

```powershell
git clone https://github.com/Warrior1012/Skyfall.git
cd Skyfall

py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

If PowerShell blocks activation in the current session:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

### Install core dependencies

Run from the repository root:

```powershell
python -m pip install --upgrade pip

# Remove conflicting OpenCV wheel variants before installing the headless build.
python -m pip uninstall -y opencv-python opencv-python-headless opencv-contrib-python opencv-contrib-python-headless

python -m pip install -r requirements-dev.txt     # runtime + tests (includes requirements.txt)
# runtime only: python -m pip install -r requirements.txt
python -m pip check
```

The core dependency file includes the Windows automation, capture, OCR, and database support packages. The optional voice packages are intentionally separate.

### Update the current `main` branch

After the phase PRs are merged, update your local checkout with:

```powershell
git switch main
git pull origin main
```

This keeps your local work on the single integration branch. Optional voice dependencies are installed separately in the voice setup section below.

---

## Run Skyfall

From the repository root with the virtual environment active:

```powershell
python agent.py
```

The CLI accepts one instruction at a time. Use:

```text
You > exit
```

to exit normally.

---

## Hybrid UIA runtime

On the review branch `v4-hybrid-runtime`, the V4 CLI includes an opt-in one-task hybrid loop:

```text
:hybrid Save the current Notepad document
```

The CLI asks whether to use `LIVE`; anything other than the exact word `LIVE` uses `DRY_RUN`. LIVE requires the native Windows keyboard/mouse takeover hooks to install successfully. Each click or text-entry action needs its own typed approval (`YES` for L2, `APPROVE` for L3). The always-on-top `STOP SKYFALL` window, double-tap Esc, or Ctrl+Alt+Esc cancels; Ctrl+C stops the CLI. Physical input during a dispatched action takes control away from the agent. When the local planner proposes no further action, a person must inspect the application and type `DONE` before the task is reported complete.

The Windows host uses the existing V4 privacy-gated UIA observer. It does not send screenshots or raw screen frames to the local planner. It supports only exact visible UIA control clicks and explicitly approved text entry into a non-sensitive Edit control. It does not expose shell commands, arbitrary coordinates, general keyboard shortcuts, browser navigation or arbitrary filesystem access. A failed or uncertain action is never retried automatically.

This is still an early, opt-in implementation. Keep `DRY_RUN` as the default until the target Windows 11 laptop passes `docs/HYBRID_PHYSICAL_ACCEPTANCE.md`. Approval decisions are currently process-memory scoped. See [hybrid integration](docs/hybrid_integration.md).

## Command reference

The command router is deliberately deterministic. Use supported patterns rather than expecting arbitrary natural language to work.

### App, file, folder, and URL operations

```text
open Notepad
open Chrome
open VS Code
open Blender

open a folder Downloads
open the folder Projects
open folder named tanishq
open folder "C:\Users\YourName\Desktop\Projects"

open file "C:\Users\YourName\Documents\notes.pdf"
open https://youtube.com

search files for resume
```

If folder/file search returns multiple matches, Skyfall displays numbered candidates. Choose the intended number or enter `0` to cancel. Executables and scripts require explicit approval.

### Window discovery and observation

```text
list windows
inspect window
inspect app Notepad
focus app Chrome
capture screen
capture screen for Chrome
analyze screen
analyze screen for Notepad
```

Screen capture and analysis require L2 confirmation. Browser capture fails closed if the browser URL cannot be verified.

### UIA controls and expected-text verification

```text
click control "Save" in "Visual Studio Code"
click control "Preview registration" in Brave expect text "Preview ready. Nothing was submitted."
```

The first form finds one uniquely named supported UIA control. The second adds an explicit OCR text postcondition after the click. A changed frame or UIA tree is not proof that the broader workflow succeeded.

### P0 generic input (on main)

```text
type text "Hello from Skyfall" in Notepad
press keys CTRL+S in Notepad
scroll down 3 in Notepad
click point 500,400 in Notepad
click text "Save" in Notepad
```

These actions pass through the safety gate and may require confirmation according to the action permission level. Coordinates are desktop coordinates and must fall inside the selected target window. OCR text clicking requires one exact unique text match. Input dispatch is not semantic verification.

### P2 visual candidates (on main)

```text
detect visual controls
detect visual controls for Brave
```

This reports possible geometric control regions only. It does not click them.

### P3 voice input (on main)

```text
voice
```

After L2 confirmation, speak one short supported command, for example “Open Notepad”. The transcript is displayed and routed like typed input. If the transcript does not match a supported command, nothing is executed.

### V3 voice session (branch `v3-voice-creator`)

```text
voice session          (or start with: python agent.py --voice)
exit voice session     (typed, or say: "Skyfall exit voice")
```

### V3 creator tools (branch `v3-voice-creator`)

```text
video info "C:\clips\a.mp4"
video trim "C:\clips\a.mp4" from 00:00:05 to 00:00:20
video audio "C:\clips\a.mp4"
video vertical "C:\clips\a.mp4"          # 1080x1920 centre crop for Reels/Shorts
video compress "C:\clips\a.mp4"
video frame "C:\clips\a.mp4" at 00:00:03
make html landing My Launch Page tagline Fast and private accent #ff3b30 and preview
make html portfolio | make html links  (same options)
make thumbnail iPad mini vs Mac mini tagline Which one to buy accent #0a84ff image "C:\pics\cutout.png"
make blender character robot named Bolt color blue and open     (robot | hero | creature)
```

Titles and taglines need no quotes, so they can be spoken. All creator actions need L2 confirmation. Install FFmpeg with `winget install Gyan.FFmpeg`; thumbnails need Microsoft Edge or Chrome; Blender characters need Blender from blender.org.

### Stop and exit

```text
stop
exit
```

---

## Voice input setup

Voice dependencies are optional and are not installed with the normal core requirements.

```powershell
python -m pip install -r requirements-voice.txt
python -m pip check
```

The voice module uses:

- `sounddevice` for microphone input.
- `silero-vad` for speech segmentation and trailing-silence detection.
- `faster-whisper` for local transcription.
- `torch` and NumPy for model/audio processing.

The default Faster-Whisper model is `base`, using CPU `int8`. For a faster but less accurate test, select a smaller model:

```powershell
$env:SKYFALL_WHISPER_MODEL = "tiny"
python agent.py
```

Model weights may need to be downloaded once and cached locally. After the model is available, transcription runs locally; microphone audio is not sent to a cloud speech API.

For a complete microphone test, see [tests/P3_VOICE_ACCEPTANCE.md](tests/P3_VOICE_ACCEPTANCE.md).

**Voice feature boundaries:** push-to-talk only; no wake word, always-on listening, TTS, streaming conversation, or general-purpose natural-language planner.

---

## Testing and acceptance

### Unit and regression tests

Install development dependencies, then run:

```powershell
python -m pytest -v
python -m compileall -q .
```

The automated suite covers routing, safety, privacy checks, database behavior, app/path/file tools, UIA/capture helper logic, input validation, visual candidate geometry, and voice transcription/routing behavior.

### Current CI evidence

GitHub Actions runs the Windows regression suite for pull requests targeting `main` and for pushes to `main`. Check the latest run attached to the exact commit being reviewed; an older successful run does not validate a newer commit.

The suite covers voice command routing and local CPU transcription configuration with mocked model calls. It does **not** prove that a physical microphone, audio driver, Silero VAD runtime, or every installed Windows application works on your machine. Follow [tests/P3_VOICE_ACCEPTANCE.md](tests/P3_VOICE_ACCEPTANCE.md) for the separate microphone check.

### Verified V2 acceptance snapshot (19 December 2026)

The combined acceptance runner was executed on a real, unlocked Windows 11 desktop
with Notepad and the local browser fixture open. The reported results were:

| Check | Result |
|---|---:|
| Offline unit/regression suite | 141 passed, 7 skipped |
| Real Windows integration suite | 5 passed, 0 failed |
| Combined executed tests | 146 passed |

The five real-desktop checks covered Notepad UIA observation, Notepad capture and
local OCR, local browser origin verification, browser Observe-Act-Verify, and
generic application resolution without an app-specific adapter.

This is evidence for the tested Windows setup and those scenarios only. It does
not establish compatibility with every Windows application or UI framework.
The seven skipped unit/regression tests were not accompanied by skip-reason
output in this run, so their individual reasons remain unverified; use the
acceptance runner's skip summary on the next run before treating them as reviewed.
Hosted CI is tracked separately against the exact Git commit.

### Real Windows cross-app acceptance (P1 test suite on main)

The opt-in procedure is documented in [tests/CROSS_APP_ACCEPTANCE.md](tests/CROSS_APP_ACCEPTANCE.md). The suite covers real app resolution, UIA, capture, OCR, visual candidates, verified browser origin, and a safe browser Observe-Act-Verify flow using the local registration fixture.

For one combined run after opening the application targets, use:

```powershell
.\tests\run_v2_acceptance.ps1 -AppTargets "notepad.exe,Code.exe"
```

The runner starts and cleans up the local fixture server, opens the fixture in the default browser, runs unit/regression tests, and then runs the opt-in real Windows suite. The default app target is `notepad.exe`; additional process names must already be open.

Baseline Notepad test:

```powershell
$env:SKYFALL_RUN_WINDOWS_INTEGRATION = "1"
$env:SKYFALL_TEST_APP_TARGETS = "notepad.exe"
python -m pytest -v -m windows_integration tests/windows_integration
```

To add apps that are already installed and open:

```powershell
$env:SKYFALL_TEST_APP_TARGETS = "notepad.exe,Code.exe,blender.exe"
python -m pytest -v -m windows_integration tests/windows_integration
```

For the browser fixture, start a local server and use the exact HWND selector as described in the acceptance guide. Do not use a real registration form or submit personal data.

### Local visual acceptance (V2)

[tests/PHASE2_MANUAL_ACCEPTANCE.md](tests/PHASE2_MANUAL_ACCEPTANCE.md) describes a local-only registration preview page. It uses fake values, does not create an account, and does not submit anything. It checks OCR, UIA control discovery, and an expected-text postcondition.

### V3 acceptance (voice session, FFmpeg, thumbnails, Blender)

See `tests/V3_ACCEPTANCE.md`. The automated V3 tests use real FFmpeg where installed and fakes for the microphone, SAPI, browser and Blender.

### Local microphone acceptance (P3)

[tests/P3_VOICE_ACCEPTANCE.md](tests/P3_VOICE_ACCEPTANCE.md) covers permission denial, a safe spoken command, missing microphone, no-speech behavior, unsupported transcripts, and stop behavior.

### Validation rules

- A test file existing is not evidence that the test passed.
- Check CI for the exact commit you are using.
- Run real desktop tests on an unlocked Windows session with non-sensitive content only.
- Report app-specific failures instead of adding hardcoded app-specific success paths.
- Do not claim microphone acceptance until it has been tested with a real microphone on the target machine.

---

## Local stdio MCP Host (Windows)

Run the interactive MCP Host with `python -m orchestrator.mcp_stdio`. It owns the Windows desktop session, visible Stop window and typed approval UI. The MCP client can propose one bounded action and request execution, but cannot approve actions itself. See [docs/V4_MCP_HOST.md](docs/V4_MCP_HOST.md) for setup, tools and safety limits.

## Known limitations

1. **Not an autonomous agent yet.** The router supports a finite set of explicit patterns. It does not reliably understand arbitrary requests, plan long tasks, or recover autonomously from every failure.
2. **UIA coverage varies by app.** Electron, games, custom-rendered apps, and canvas-based interfaces may expose incomplete or no useful accessibility controls.
3. **OCR is text recognition, not understanding.** It returns text, confidence, and bounds; it does not infer intent or guarantee correct button semantics.
4. **P2 visual detection is geometric only.** It can return false positives from borders, cards, panels, and decorative shapes. Scores are heuristic.
5. **Input dispatch is not task verification.** Typing/clicking may be dispatched without proving the intended application state changed.
6. **UIA provider calls can block.** Cooperative Python stop checks cannot interrupt a provider call that is blocked internally.
7. **Screen privacy is not perfect.** Blocklists and explicit password-field detection reduce exposure but cannot identify every sensitive window or every password field. The user must keep sensitive content out of view during testing.
8. **Voice input is push-to-talk.** It requires optional dependencies, a working default microphone, model weights, and CPU time. Accents, noise, and small models can reduce transcription accuracy.
9. **First-use model setup may need internet.** Whisper model weights may need downloading once; PRIVATE mode still does not permit cloud inference.
10. **Stop is cooperative.** An OS operation already in progress may not be instantly reversible.
12. **V3 voice has only been tested with fakes in CI.** Real microphone, wake-word reliability, Hindi accuracy, speaker echo and the stop-word watcher need the manual checks in `tests/V3_ACCEPTANCE.md`. Background audio can still trigger an L2 yes; L3 approval needs a spoken random code for that reason.
13. **The wake-word loop transcribes every utterance locally** (CPU). It is the cost of staying hands-free; leave the session with “Skyfall exit voice”.
14. **Blender output is validated, not artistic.** Characters are simple low-poly primitives (robot, hero, creature). The Blender script has been tested against a stand-in `bpy`, so confirm it once on your Blender version.
17. **The Blender validator is not a sandbox.** It rejects edits to the bundled script that go beyond its exact API surface, but it cannot make arbitrary Python safe, and it does not protect against someone who can modify the repository or Blender itself. Blender runs with your user's privileges.
18. **The voice layer is not NLU.** `voice_normalizer.py` knows a fixed set of phrasings. It cannot interpret open-ended requests or chain several steps; that is the planned V3.1 work.
19. **Process-tree cleanup on Windows was not executed on Linux CI.** The logic is unit-tested with mocks, the POSIX behaviour is tested with real process trees, and a real-Windows test exists but must be run on a Windows machine. Children created in the few milliseconds before a Job Object is attached are covered by the `taskkill /T` fallback, not by the job itself. Browsers or Blender may also ignore a polite terminate, so a force-kill follows after a short grace period.
20. **NVENC detection reports availability, not a working GPU.** A listed encoder can still fail at run time (driver, no NVIDIA GPU); that case falls back to libx264 automatically and the encoder actually used is reported.
15. **Thumbnail rendering depends on Edge/Chrome headless behaviour.** Skyfall checks the PNG is exactly 1280x720 and reports a mismatch instead of hiding it.
16. **Video editing is scripted, not interactive.** Trim/crop/compress are fixed recipes; there is no timeline, captions or generative video.
11. **Hardware and app compatibility are not universal.** Multi-monitor capture, DPI scaling, app process hosting, UIA providers, and audio drivers vary between Windows machines.

---

## Roadmap

The frozen project direction is to improve generic automation without hardcoding one app's workflow.

### V2 — Desktop observation and controlled interaction

- UIA-based window and control discovery.
- Privacy-gated in-memory capture.
- Local OCR and frame-difference observation.
- Controlled UIA clicks and explicit postconditions.
- P0 generic keyboard/mouse primitives and P2 geometric candidates are implemented on main.

### V3 — Voice and creator workflows

- Voice track: P3 push-to-talk dictation is on `main`. Hands-free wake-word sessions, spoken confirmations/stop, TTS and Hindi/Hinglish commands are implemented on branch `v3-voice-creator`.
- Creator track: FFmpeg workflows, HTML/thumbnail generation and Blender character building are implemented on branch `v3-voice-creator` (fixed templates, no model-written code). Captions, timeline editing and richer 3D are future work.

### V3.1 — Planned (not implemented)

- A separate local NLU and task-planning layer using local inference. It would produce **validated, structured tool plans** that are executed only through the existing deterministic router, permission levels and safety gate. No arbitrary shell execution and no model-generated Python execution.
- Until then, V3 supports only the fixed command patterns documented above; it does not support arbitrary natural-language or multi-step workflows.

### V4 — Guided and cross-app agent

- Desktop overlay and Teach-Me / guide mode.
- More robust Observe–Act–Verify loops.
- Real-time mid-task steering: user can interrupt, redirect, and replan between supported actions.
- Richer cross-application workflows.

A running OS action may not be instantly interruptible. Roadmap items are intentions, not claims of current implementation.

---

## Development principles

- Local-first and PRIVATE by default.
- No silent cloud fallback or hidden upload of screenshots/audio.
- Keep provider code separate from Windows execution.
- Prefer Windows APIs and UIA over brittle coordinate-only actions.
- Use OCR/visual candidates as evidence, not unquestionable truth.
- Never silently choose between ambiguous targets.
- Fail closed for unknown or unsafe commands.
- Keep destructive system operations in the never-allowed category.
- Preserve working behavior with regression tests.
- Document limitations and distinguish CI evidence from real-machine acceptance.

---

**Current snapshot:** V1/V2 and P0–P3 are integrated on `main`. Real interactive desktop coverage and physical microphone acceptance remain separate checks from hosted CI.

## V4 hybrid runtime branch (active development)

The active review branch is v4-hybrid-runtime (draft PR #17). It builds on
the existing V4 planner, frozen skill registry, PolicyGate, executor, workspace,
recovery and artifact system. It is not merged into main and is not yet a
hardware-validated release.

### Implemented on the review branch

- Guided local Ollama task plans, typed policy approval, sequential V4 execution,
  startup recovery inspection, task-scoped artifacts, code proposals, research,
  file import, creator skills, editable PowerPoint generation and V4 memory.
- A separate opt-in :hybrid task path. It defaults to DRY_RUN; LIVE requires
  the Windows input hooks, a visible Stop path, current evidence and per-action
  approval. The hybrid loop uses exact UIA controls and postcondition checks,
  and never automatically retries an uncertain dispatched action.
- Observation-local numbered controls. Duplicate labels are excluded from
  actionable candidates. UIA candidates have trusted control roles; OCR and
  OpenCV geometry candidates are visual hints, not click permissions.
- A bounded 256x160 luma frame gate that can skip repeated OCR/geometry work
  when explicitly enabled. It keeps only a small grid and still requires fresh
  UIA observation. It is an optimization, not action evidence.
- Explicit crop-to-window-to-virtual-desktop coordinate transforms, negative
  monitor origins and per-thread Per-Monitor DPI Awareness v2 verification.
- An optional local Ollama VLM fallback. It is disabled unless
  OLLAMA_VISION_MODEL is configured. The text/UIA proposer runs first; the
  VLM runs only when it cannot propose a next action, receives one cropped
  in-memory foreground-window image, and must return a candidate ID bound to
  the current observation and fingerprint. It cannot return coordinates or
  dispatch input directly.
- Metadata-only durable approval receipts. The proposal, evidence and decision
  stay in memory; receipts store only digests, risk, channel, decision and
  expiry. A receipt cannot restore an executable action after restart.
- An ephemeral SessionVault for one-time text-entry values. Proposals and
  SQLite receipts contain opaque references, never the plaintext value.
- A restricted loopback MCP JSON-RPC service with bearer authentication,
  Host/Origin validation, response redaction, request limits and four tools:
  status, privacy-filtered observation summary, proposal and execution of an
  already-human-approved proposal.

### Try the V4 branch

PowerShell: git checkout v4-hybrid-runtime; python -m pip install -r requirements-dev.txt; python skyfall_v4.py

Ollama must be running locally with the configured text model already pulled.
There is no cloud fallback. Use the guided CLI and review each plan and approval.
The ordinary V4 task path remains separate from the opt-in hybrid path.

The local vision fallback is optional and off by default. To enable it,
install a compatible vision model in local Ollama and set OLLAMA_VISION_MODEL
to that exact local model tag before starting Skyfall. Vision requests use the
localhost Ollama endpoint, keep_alive=0, a shared V4 GPU lease and an optional
bounded nvidia-smi free-VRAM probe. A configured reservation is not proof that
a model fits the RTX 3050 6 GB. Measure actual peak VRAM, model load/unload time
and task latency on the target laptop before using VLM mode for consequential
tasks.

### Release limitations

- Hosted Windows CI does not replace physical acceptance on the target Windows
  11 laptop. Complete docs/HYBRID_PHYSICAL_ACCEPTANCE.md before enabling LIVE
  for real tasks.
- Browser, Electron, games and custom-rendered controls may expose incomplete
  UIA; OCR/geometry/vision hints must not be treated as semantic controls.
- VLM model quality, VRAM peak and inference latency have not been measured on
  the target RTX 3050 6 GB. The vision option should remain disabled until that
  hardware test passes.
- MCP is a restricted local HTTP service; no standalone stdio approval bridge
  or background Host daemon is claimed.
- The runtime is an opt-in development feature, not a universal agent that can
  safely automate every application. Real app compatibility and UIA support
  must be established by physical testing.
