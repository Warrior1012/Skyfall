# Skyfall

**Windows-first · Local-first · Safety-first desktop automation**

Skyfall is an early-stage Windows desktop automation project. Its goal is to grow from a predictable, safety-gated command-line tool into a desktop agent that can understand a task, interact with Windows applications, observe what happened, verify results, and respond to user corrections.

The `main` branch contains the V2.0-alpha foundation. The P0, P1, and P2 hardening/visual-automation work is currently staged in draft pull requests, and P3 adds an optional local voice-command path on a separate development branch. These staged changes are not part of `main` until reviewed and merged. Skyfall is still an early-stage controlled automation tool, not a general autonomous agent.

- **Platform:** Windows 10/11
- **Language:** Python
- **Current interface:** Terminal / command line with Windows UI Automation commands
- **Default privacy posture:** PRIVATE
- **Database:** SQLite
- **Repository:** https://github.com/Warrior1012/Skyfall

---

## Contents

- [Project status](#project-status)
- [What Skyfall can do today](#what-skyfall-can-do-today)
- [Version history](#version-history)
- [Architecture](#architecture)
- [Safety and privacy](#safety-and-privacy)
- [Requirements and installation](#requirements-and-installation)
- [Running Skyfall](#running-skyfall)
- [Supported command examples](#supported-command-examples)
- [Tests and verification](#tests-and-verification)
- [Known limitations](#known-limitations)
- [Roadmap](#roadmap)

---

## Project status

**Repository state: V2.0-alpha on `main`; P0–P3 development work is staged in draft branches/PRs.**

V1 is the foundation: deterministic routing, Windows actions, safety checks, persistence, and optional model-provider infrastructure. The V1.1 series hardened that foundation and improved day-to-day usability.

The CLI remains the interface. The V2 foundation on `main` can inspect UI Automation controls, capture a cropped frame in memory after privacy checks and L2 confirmation, run offline OCR, compare frames, and click uniquely named supported UIA controls after confirmation. Draft P0 adds generic input primitives and OCR-grounded text clicking; draft P1 adds opt-in real-Windows acceptance tests; draft P2 adds geometric visual-control candidates; draft P3 adds explicit local push-to-talk speech commands. None of these draft branches should be treated as merged or release-ready. Skyfall does not yet perform general visual-language reasoning or autonomous multi-step planning.

The version history below describes the progression of the project milestones. It is not a claim that every milestone has a separate Git tag or formal release artifact.

---

## What Skyfall can do today

### Windows and application operations

- Launch supported Windows applications, including common built-in apps and popular installed apps such as Chrome, Edge, Firefox, VS Code, Discord, Spotify, and Blender when they can be resolved safely.
- Resolve other installed applications through trusted executable locations or an exact Start Menu shortcut.
- Open a URL using the system browser, restricted to HTTP and HTTPS.
- Open a file or folder using the Windows default application.
- Open a folder by its name when it can be found in the configured search roots.

### File search and selection

- Search for files by name across the configured search roots.
- Skip common generated or dependency directories during traversal.
- Display matching files as numbered results with their full paths.
- Open the exact result selected by the user in its Windows default application.
- Enter `0` to cancel the selection.
- Executable or script files remain subject to explicit safety approval.

### Ambiguous folder selection

When more than one folder has the requested name, Skyfall does not silently choose one. It displays numbered full paths and asks the user to select the intended folder, or cancel.

### Stop controls

- Accept a `stop` command.
- Supports a global stop hotkey when the Windows hotkey dependency and environment allow it.
- Supports double-tap Escape as an additional stop gesture.
- Long-running search loops receive cooperative stop checks.

V2 adds generic top-level window discovery, target-based UIA inspection, app focusing, privacy-gated in-memory screen capture, local OCR text perception, frame comparison, and confirmation-gated exact-name UIA clicking against a selected window. Target selection uses process name, window-title text, PID, or exact HWND. General visual-language reasoning and autonomous multi-step planning are still not implemented.

---

## Version history

### V1.0 — Initial safe-core foundation

V1.0 established the project structure and the core engineering rules from the original blueprint.

The first foundation was organized around six main modules:

- `agent.py` — CLI entry point and task execution flow.
- `router.py` — deterministic interpretation of supported command patterns.
- `llm_provider.py` — optional local/cloud model-provider adapters.
- `safety.py` — permission levels, privacy checks, and stop controls.
- `tools.py` — Windows and filesystem operations.
- `db.py` — SQLite persistence and audit records.

The foundation also introduced:

- A Windows-first execution model.
- A local-first privacy approach.
- A default PRIVATE mode.
- Permission levels for automatic, confirmation-required, explicitly approved, and never-allowed operations.
- SQLite-backed task and security-event records.
- A separation between model-provider code and Windows execution tools.
- A rule that unknown instructions must not be executed as arbitrary commands.

**What V1.0 was:** a safe-core scaffold and a base for controlled automation, not a complete autonomous desktop agent.

### V1.1 — QA hardening and security/reliability fixes

V1.1 focused on making the initial foundation safer and more reliable before adding more capabilities.

The hardening work covered:

- **Privacy and capture policy:** seeded privacy-blocklist entries for sensitive contexts such as banking, UPI, password managers, and private browsing. The policy is designed to block capture before it happens.
- **Permission handling:** fail-closed permission classification, hard-block patterns for dangerous operations, and explicit approval requirements for executable or script launches.
- **Path safety:** protections against UNC/device paths and unsafe executable paths.
- **Model-provider safety:** localhost-only Ollama endpoints in PRIVATE mode, HTTPS-only cloud endpoints, redirect blocking, credential retrieval through Windows Credential Manager via `keyring`, model validation, usage logging, and configured monthly-budget checks.
- **Database reliability:** SQLite WAL mode, foreign keys and constraints, indexes, writer coordination, connection cleanup, retention handling, and privacy-mode snapshots.
- **Task and event records:** task steps, LLM usage, artifacts, and security events are recorded without putting API keys or raw screenshots into SQLite.
- **File-search resilience:** directory traversal skips common generated/dependency folders, handles inaccessible directories, and supports cooperative stop checks.
- **Console and stop handling:** UTF-8 console handling, safer database logging, execution telemetry, and hotkey cleanup.

The V1.1 work also included regression tests for the security and reliability blockers.

### V1.1.1 — Application discovery and folder-name usability

V1.1.1 made common desktop actions less dependent on exact executable paths.

Changes included:

- Expanded safe application discovery for common Windows apps and popular installed applications.
- Resolution of supported apps from trusted installation locations.
- Fallback discovery through exact Start Menu shortcuts for installed applications.
- Continued blocking of command shells and powerful system utilities, including Command Prompt, PowerShell, Windows Terminal, Registry Editor, and DiskPart.
- More natural folder commands, including:
  - `open a folder <name>`
  - `open the folder <name>`
  - `open folder named <name>`
  - `show a folder called <name>`
- Folder-name lookup across the user profile and current working directory, with depth limits and exclusions for system/dependency directories.
- Numbered selection when multiple folders share the same name.
- A dedicated cancellation path so cancelling a folder choice marks the task as cancelled instead of treating it as a generic failure.
- Regression tests for app discovery, restricted apps, folder lookup, ambiguity, and cancellation.

The important behavior change: if several folders named `Downloads` exist, Skyfall asks which one you mean instead of guessing.

### V1.1.2 — Interactive file-search selection

V1.1.2 completed the same selection workflow for file search.

Changes included:

- File search results now contain matching files rather than matching directory names.
- Results are displayed as numbered choices.
- Each choice shows the filename, extension, and full path.
- The user can select a result by number.
- Entering `0`, pressing Ctrl+C, or sending EOF cancels the selection.
- Invalid input is rejected and the selector asks again.
- The selected file is passed through the normal path-safety and permission checks before opening.
- Ordinary documents open through their Windows default application.
- Executable/script files still require the appropriate explicit approval.
- Cancellation is recorded as a cancelled task.
- Regression tests cover numbered selection, cancellation, invalid input, and file-only search results.

Example:

```text
You > search files for resume

Matching files. Which one should I open?
  [1] Tanishq_Agarwal_Resume.docx (.docx)
      C:\Users\YourName\Desktop\Tanishq_Agarwal_Resume.docx
  [2] Tanishq_Agarwal_Resume.pdf (.pdf)
      C:\Users\YourName\Downloads\Tanishq_Agarwal_Resume.pdf
  [0] Cancel

Choose a file (0-2) >
```

The paths above are illustrative. Actual results depend on the files present on the machine and the configured search roots.

---

## Architecture

The current codebase is split into small modules so safety, routing, model connectivity, persistence, and operating-system actions remain separate.

| Module | Responsibility |
|---|---|
| `agent.py` | Starts the CLI, creates tasks, applies safety checks, dispatches actions, records outcomes, and handles stop/cancel flows. |
| `router.py` | Maps a limited set of supported command patterns to structured actions. Unknown commands are rejected. |
| `llm_provider.py` | Contains optional Ollama and cloud-provider adapters with privacy, endpoint, credential, and usage controls. |
| `safety.py` | Defines privacy modes, permission levels, authorization checks, sensitive-context blocklists, and stop handling. |
| `tools.py` | Performs bounded Windows app, path, URL, folder lookup, and file-search operations. |
| `desktop_automation.py` | Discovers visible top-level windows, resolves a selected target, performs privacy-gated target/active-window UIA inspection, focuses windows, exact-name UIA clicks, in-memory `dxcam` capture, and OpenCV frame comparison. |
| `visual_perception.py` | Runs local RapidOCR/ONNX Runtime CPU against in-memory frames and combines text boxes with UIA metadata; OCR text is not persisted in task logs. |
| `db.py` | Manages SQLite schema, migrations, task history, step records, settings, provider usage, artifacts, and security events. |
| `config.py` | Loads application configuration and environment-based settings. |\n| `input_automation.py` | Draft P0: foreground-window text entry, bounded scrolling, key combinations, window-bounded coordinate clicks, and OCR-grounded text clicks. |\n| `visual_control_detection.py` | Draft P2: local OpenCV geometry-based candidate regions; it does not semantically identify controls. |\n| `voice_input.py` | Draft P3: in-memory microphone capture, Silero VAD segmentation, and local Faster-Whisper transcription. |
| `tests/` | Contains automated regression tests for routing, safety, database behavior, tools, and selection flows. |

### Current execution flow

1. The user enters a command in the terminal.
2. The deterministic router maps supported wording to an action and arguments.
3. The safety layer classifies the action and requests confirmation where required.
4. The agent calls the corresponding bounded tool.
5. Stop checks are performed at supported checkpoints.
6. The task outcome and step details are recorded in SQLite.
7. If a selection is ambiguous, the user chooses a numbered candidate or cancels.
8. V2 can enumerate visible windows, resolve an app by process/title/PID/HWND, and inspect or click controls in a selected window without requiring the Skyfall terminal itself to be the target. Privacy checks run before UIA tree traversal or screen capture; UIA clicks require confirmation and are followed by UIA plus best-effort screen-frame verification.

The current CLI does **not** send every instruction to an LLM for free-form planning. The supported command patterns are intentionally limited.

---

## Safety and privacy

Safety is part of the execution design, not an optional feature.

### Privacy modes

The architecture defines three modes:

| Mode | Intended behavior |
|---|---|
| `PRIVATE` | Default. No cloud inference. Optional local Ollama use is restricted to localhost. |
| `FREE_CLOUD_OPT_IN` | Cloud use only with explicit opt-in and the required payload/privacy checks. |
| `PAID_BYOK` | User-provided cloud credentials, explicit opt-in, and configured budget controls. |

Skyfall must not silently switch from PRIVATE mode to a cloud provider.

### Permission levels

| Level | Meaning |
|---|---|
| `L1_AUTO` | Low-risk action that can run automatically. |
| `L2_CONFIRM` | Requires user confirmation. |
| `L3_EXPLICIT` | Requires explicit approval, such as typing `APPROVE`. |
| `L4_NEVER` | Operation is blocked and must not be executed. |

Dangerous system operations, such as disabling security protections or destructive disk operations, belong in the never-allowed category.

### Credential and data handling

- API credentials are retrieved through Windows Credential Manager using `keyring`.
- API keys must not be hardcoded in source files or stored in SQLite.
- Raw screenshots are not stored in SQLite.
- Sensitive application contexts are intended to be blocked before screen capture is introduced.
- Cloud use must be opt-in; PRIVATE mode must not silently fall back to cloud.

V2 performs screen capture only after identifying the target window and applying the privacy blocklist. The `capture_screen`, `capture_screen_for_app`, `analyze_screen`, and `analyze_screen_for_app` commands, `focus_app`, and all `click_control` variants intentionally require `L2_CONFIRM` (type `YES`) before proceeding. Browser capture is denied if the current URL cannot be safely read. Frames are held in memory and are not written to disk or SQLite. The `list_windows` command reports aggregate skipped-window counts and reasons (privacy block, unconfirmed browser URL, or inspection error) without revealing the blocked windows' identifying details.

---

## Requirements and installation

### Requirements

- Windows 10 or Windows 11.
- Python 3.11 recommended.
- Git.
- Internet access only for cloning the repository and installing Python dependencies. Core local operations do not require cloud inference.

### Clone the repository

Open PowerShell:

```powershell
git clone https://github.com/Warrior1012/Skyfall.git
cd Skyfall
```

### Create and activate a virtual environment

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

If PowerShell blocks activation, use this for the current terminal session:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

### Install dependencies

```powershell
python -m pip install --upgrade pip
# Remove the previous GUI OpenCV wheel before switching to the headless build.
pip uninstall -y opencv-python opencv-contrib-python opencv-contrib-python-headless opencv-python-headless
pip install -r requirements.txt
pip install -r requirements-dev.txt
```

---

## Running Skyfall

Start the CLI from the repository root:

```powershell
python agent.py
```

The program prints the active privacy mode, database location, supported command hints, and stop-control availability.

To exit:

```text
You > exit
```

---

## Supported command examples

Use the command patterns currently supported by the deterministic router.

```text
open Notepad
open Chrome
open VS Code

open a folder Downloads
open the folder Projects
open folder named tanishq
open folder "C:\Users\YourName\Desktop\Projects"

open file "C:\Users\YourName\Documents\notes.pdf"

open https://youtube.com

search files for resume

list windows
inspect app Notepad
focus app Chrome
analyze screen
analyze screen for Notepad
capture screen for Chrome
click control "Save" in "Visual Studio Code"
click control "Preview registration" in Chrome expect text "Preview ready. Nothing was submitted."

inspect window
capture screen
click control "Save"

stop
exit
```

Notes:

- App availability depends on what is installed and whether Skyfall can resolve it safely.
- Folder-name lookup can return multiple candidates. Select the correct numbered path.
- File search can return multiple candidates. Select the correct numbered file.
- Enter `0` to cancel either selection.
- Executable/script files are subject to explicit approval.
- `click control <name> in <app> expect text <text>` adds an explicit OCR postcondition. It clicks one unique UIA control, then checks whether the expected text appeared on screen. The same `YES` confirmation authorizes the bounded post-action capture and OCR check.
- `voice` asks for L2 confirmation, records one utterance from the default microphone, segments speech with local Silero VAD, transcribes with local Faster-Whisper, then sends the transcript through the same deterministic router and normal safety checks as typed commands. If the transcript is unsupported, nothing is executed.\n- Unknown instructions are rejected rather than executed as shell commands.
- `analyze screen`, `analyze screen for <app>`, and `click control <name> in <app> expect text <text>` require L2_CONFIRM (type `YES`). They use local RapidOCR/ONNX Runtime CPU; OCR text is shown in the CLI but is not stored in task details. The OCR model files are bundled in the installed package, so inference does not require a cloud service or runtime model download.

---

## Tests and verification

Install the development dependencies and run:

```powershell
python -m pytest -v
```

The test suite includes regression coverage for areas such as:

- Router parsing and URL handling.
- Permission classification and never-allowed patterns.
- Privacy blocklist behavior.
- Model-provider endpoint and budget checks.
- SQLite migrations, constraints, and privacy redaction.
- File-search traversal and stop checks.
- Application resolution and restricted application blocking.
- Folder-name lookup, duplicate-folder selection, and cancellation.
- Numbered file selection, invalid input, and cancellation.
- V2 UIA observation, privacy-before-observation, browser URL fail-closed/fallback behavior, monitor crop clamping, DXcam cleanup, InvokePattern/click fallback, in-memory screen capture, offline OCR coordinate mapping, and visual frame-diff verification.\n- Draft P0 generic input validation, stop checks, coordinate bounds, OCR ambiguity, and password-field privacy checks.\n- Draft P2 synthetic geometry detection and routing tests.\n- Draft P3 voice routing, local CPU transcription configuration, empty-audio handling, and empty-transcript handling.\n- Opt-in real-Windows acceptance tests under `tests/windows_integration/`; these are skipped unless explicitly enabled on an interactive Windows desktop.
- A local-only unfamiliar registration-page acceptance test is documented in `tests/PHASE2_MANUAL_ACCEPTANCE.md`; it never submits data or creates an account.

**Important:** the presence of tests does not mean they have passed on every machine. Run the suite locally and check the GitHub Actions workflow for the exact commit you are using. Manual Windows testing is also required for real application launching and filesystem behavior.

---

## Known limitations

V2.0-alpha is deliberately limited.

- Terminal interface only; there is no graphical overlay or visual selection panel.
- Universal window discovery and explicit app targeting are implemented, but UIA support is still limited to controls exposed by each application and clicking uniquely named supported controls. Some apps (especially Electron/custom-rendered apps) expose little or no useful UIA metadata.
- Offline screen text perception is available through RapidOCR + ONNX Runtime CPU. It returns recognized text, confidence scores, desktop-coordinate boxes, and a combined UIA snapshot. It is not a general-purpose visual-language model: it does not infer arbitrary object meaning, identify every icon/button visually, or understand intent from pixels.
- No general autonomous multi-step Observe–Act–Verify planner yet. A bounded single-action flow is supported when the user supplies an expected OCR text postcondition.\n- P2 visual candidates are geometric OpenCV heuristics, not a trained detector; candidate scores are not probabilities and detections are not automatically clicked.\n- P0 input dispatch does not prove semantic success. Some UIA providers expose eager descendant enumeration that cannot be interrupted while blocked inside the provider.\n- P3 voice input is push-to-talk command dictation, not a continuous always-listening assistant or spoken-response/TTS system. It depends on a working microphone and optional local ML dependencies; CPU transcription can be slow. The transcript is routed deterministically, so unsupported wording is rejected.
- The deterministic router supports a limited set of command patterns; arbitrary natural-language requests are not guaranteed to work.
- Optional model-provider adapters exist, but the current CLI action flow is not a general LLM-driven desktop agent.
- Opening an application or URL is not the same as verifying that the intended in-app task was completed.
- A cooperative stop can interrupt supported loops at checkpoints; it cannot guarantee that an operating-system action already in progress is instantly reversible.

---

## Roadmap

### V2 — Visual desktop automation

**V2.0-alpha foundation implemented:**

1. Windows UI Automation (UIA) active-window and selected-window inspection with bounded display metadata and full-tree target lookup.
2. Per-Monitor V2 DPI-awareness request at startup.
3. Cached `dxcam` capture mapped from the Windows monitor device name to the exact DXGI adapter/output pair, cropped to the window bounds, and released during shutdown.
4. OpenCV frame comparison with changed-pixel ratio and mean difference.
5. Offline RapidOCR + ONNX Runtime CPU perception: recognized text, confidence, and desktop-coordinate bounding boxes, combined with UIA control metadata.
6. `analyze screen [for <app>]` performs a privacy-gated, confirmation-gated capture and returns the OCR/UIA report without persisting screenshot pixels or OCR text.
7. Exact-name UIA clicking prefers InvokePattern and uses `click_input()` only when the target window is foregrounded; post-click frame comparison supplements UIA change detection.
8. Browser URL discovery supports known automation IDs plus a visible address/search Edit fallback; capture still fails closed when a URL cannot be confirmed.

**Still to build:** a general visual-language model/object detector, autonomous multi-step planning, real-time user steering, and broader recovery behavior. The local unfamiliar-registration acceptance scenario is provided in `tests/PHASE2_MANUAL_ACCEPTANCE.md`. Expected-text clicking now supports a bounded Observe–Act–Verify cycle, but this is not yet a general multi-step planner.

The objective is not simply to click coordinates. Skyfall should inspect the current state, choose a grounded action, execute it, and verify the resulting state before continuing.

### Later milestones

- **V3:** voice interaction or creator-workflow capabilities.
- **V4:** desktop overlay, teach/guide mode, richer cross-application workflows, and real-time mid-task steering.

These are roadmap intentions, not features available in V2.0-alpha.

---

## Development principles

- Local-first by default; cloud is optional and requires explicit consent.
- No silent privacy-mode downgrade or cloud fallback.
- Prefer Windows APIs and structured automation over brittle coordinate-only actions.
- Unknown or unsafe commands fail closed.
- Ambiguous targets are shown to the user; Skyfall must not guess.
- Preserve working V1 behavior with regression tests as new capabilities are added.
- Keep model providers independent from the operating-system execution layer.

---

**Skyfall V2.0-alpha — Desktop observation and controlled UI Automation foundation.**


---

## Phase status, staged work, and validation

This section separates code that is already on `main` from work that exists only in development branches. A draft PR is not a merged feature or a release.

| Phase | Scope | Current repository status |
|---|---|---|
| V1 / V1.1 | Safe core, deterministic routing, Windows/file operations, SQLite, privacy and permission gates | Foundation on `main`. |
| V2.0-alpha | UIA window discovery/inspection, privacy-gated DXcam capture, local OCR, frame comparison, confirmation-gated UIA clicks | Foundation on `main`; still limited to supported UIA and explicit commands. |
| P0 | Generic input primitives, OCR text click, stop checks, bounded UIA traversal, password-field capture block | Draft PR #1; not merged. |
| P1 | Opt-in real-Windows cross-application acceptance suite | Draft PR #3; not merged. This is an acceptance-test phase, not the autonomous planner. |
| P2 | OpenCV geometric visual-control candidate detection | Draft PR #5; not merged. It does not understand icon meaning or automatically click detections. |
| P3 | Local voice command input using Silero VAD + Faster-Whisper | Development branch `feat/p3-local-voice-assistant`; PR/CI review pending. |

### Draft phase pull requests

- P0: [PR #1 — generic desktop input and privacy hardening](https://github.com/Warrior1012/Skyfall/pull/1)
- P1: [PR #3 — real Windows cross-application acceptance suite](https://github.com/Warrior1012/Skyfall/pull/3)
- P2: [PR #5 — local visual control candidate detection](https://github.com/Warrior1012/Skyfall/pull/5)\n- P3: [PR #6 — local push-to-talk voice command input](https://github.com/Warrior1012/Skyfall/pull/6)

P1 is intentionally opt-in. It exercises actual interactive Windows applications and is not proven by ordinary GitHub-hosted unit-test CI. Additional apps must be listed explicitly with `SKYFALL_TEST_APP_TARGETS`; the browser scenario uses the local fixture page described in `tests/CROSS_APP_ACCEPTANCE.md`. Do not run the browser test against a real registration form or submit personal data.

### P0 input behavior and limits

P0 adds foreground-window text entry, keyboard combinations, bounded scrolling, coordinate clicks constrained to the selected window rectangle, and exact unique OCR-text clicks. New input actions require confirmation by default. Input dispatch is reported as dispatched, not semantically verified. The P0 branch also adds cooperative stop checkpoints and blocks screen capture when UIA explicitly identifies a password edit field. UIA providers that expose only eager descendant enumeration may still block inside the provider and cannot be interrupted by a Python deadline.

### P2 visual candidate behavior and limits

P2 uses local OpenCV edge/contour geometry to propose rectangular or compact regions that might be controls. It returns desktop-coordinate bounds, centers, and heuristic scores. It is not a trained object detector, a visual-language model, or a semantic understanding layer. Borders, cards, text boxes, and decorative shapes can produce false positives. Candidate detection is observation-only; a separate authorized action is required to click.

### P3 voice behavior and limits

P3 adds an explicit `voice` command. After the user confirms microphone access, Skyfall records one utterance, uses Silero VAD to detect speech and trailing silence, transcribes the in-memory audio with Faster-Whisper on CPU, and sends the transcript through the same deterministic router and permission gate as typed input.

- Audio is not saved to disk or stored in SQLite.
- No cloud speech API is called.
- The default model is `base`; set `SKYFALL_WHISPER_MODEL` to choose another model or a local model directory.
- The first use of a Whisper model may require downloading its weights; once cached, inference is local.
- This is not an always-on wake-word system, continuous conversation, speech synthesis, or a general natural-language planner.
- A transcript that does not match a supported command is rejected without execution.

### Validation status

Do not interpret a test file existing as evidence that it passed. The P2 CI run `50378974505` on the earlier P2 commit failed with 112 passed, 5 failed, and 6 skipped. The failures included a malformed CLI help string and a missing rejection for the protected `CTRL+ALT+DELETE` sequence; both are corrected on the P3 development branch. A fresh CI run for the current branch is still required before claiming the full suite passes.

Voice-specific manual steps are in `tests/P3_VOICE_ACCEPTANCE.md`. Real Windows integration tests require a local interactive desktop and must be run separately. The normal CI suite uses mocks for OS/UIA paths and cannot certify compatibility with every installed app, browser, GPU, microphone, or audio driver.

---

**Development snapshot: V2 foundation on main; P0–P3 remain staged until review, CI, and local Windows acceptance are complete.**
