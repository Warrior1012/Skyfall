# Skyfall

**Windows-first · Local-first · Safety-first desktop automation**

Skyfall is an experimental Windows desktop agent project. It combines a deterministic task engine with bounded desktop automation, local inference, privacy controls, and human approval. The goal is to let a user describe a task, inspect the proposed work, approve consequential actions, and verify the result.

**Security boundary:** Skyfall is **not a sandbox** and is **not a general natural-language computer-use operator**. Any permitted action runs with the current Windows user's privileges. Use it only with explicit task scope, supervised approvals and disposable test data until release acceptance is complete.

Skyfall is **not yet a universal or production-ready desktop operator**. Application support depends on Windows accessibility (UIA), the exact workflow, and explicit safety boundaries. Unsupported or ambiguous targets must be rejected rather than guessed.

---

## Current project status

| Item | Current state |
|---|---|
| Repository | [Warrior1012/Skyfall](https://github.com/Warrior1012/Skyfall) |
| Active hybrid development branch | `v4-hybrid-runtime` |
| Consolidated integration branch | `integration/v4-release` |
| Foundation review | [Draft PR #17](https://github.com/Warrior1012/Skyfall/pull/17), targeting `v4-foundation` |
| Integrated milestones | M21–M29 are merged into `integration/v4-release`; M21 PR [#28](https://github.com/Warrior1012/Skyfall/pull/28), M22 PR [#29](https://github.com/Warrior1012/Skyfall/pull/29) |
| Default branch | `main` |
| Platform | Windows 10/11; Windows 11 is the primary target |
| Python | 3.11 |
| Default privacy mode | `PRIVATE` |
| Hybrid execution default | `DRY_RUN` |
| Local inference | Ollama; no silent cloud fallback |
| Release status | Development/review branch; not production-ready |

**Branch warning:** the consolidated M21–M29 implementation is on `integration/v4-release`. It is not merged into `v4-hybrid-runtime` or `main`. Do not assume a feature documented for the integration branch exists on those branches.

The maintained implementation checklist is in [docs/PROJECT_STATUS.md](docs/PROJECT_STATUS.md). The independent adversarial review charter is [docs/CLAUDE_INDEPENDENT_REVIEW.md](docs/CLAUDE_INDEPENDENT_REVIEW.md). The documentation index is [docs/README.md](docs/README.md).

## What is in the repository

### V1/V2 safe desktop foundation

The legacy Windows CLI and safety foundation provide:

- Deterministic command routing and allowlisted application/file operations.
- SQLite task history, audit records, configuration and security events.
- Privacy modes, permission checks, blocklists and cancellation controls.
- Windows UI Automation (UIA) inspection and exact-control operations.
- Privacy-gated window capture, local OCR and OpenCV geometric candidates.
- Bounded keyboard/mouse input and optional local voice input.

These features are bounded tools; they do not turn arbitrary natural-language requests into unrestricted shell or desktop actions.

### V3 voice and creator components

The repository contains local voice and creator components, including optional Whisper/VAD/SAPI integration and scoped creator workflows for FFmpeg, HTML/thumbnail generation and Blender. Voice dependencies are separate from the core install. M28 provides an opt-in local voice task session and bounded exact-HWND live observation, but not a persistent multimodal realtime AI session continuously streaming screen frames and microphone audio to a model. The V3.1 natural-language understanding/planning layer remains planned, not implemented; deterministic phrase normalization is not a general NLU system.

### V4 guided task engine

The V4 foundation on `v4-foundation` and its descendant review branch includes:

- Versioned typed contracts and a frozen skill registry.
- Strict local-Ollama plan proposals and deterministic validation.
- V4 `PolicyGate`, SQLite `StateStore`, typed single-use approvals and output taint/provenance.
- Sequential DAG execution, task workspaces, artifact hashes/quotas and conservative recovery.
- Desktop, file-import, research, coding-proposal, creator, memory and editable PowerPoint skill families.

The coding proposal workflow is review-only: it produces candidate files/diffs in a workspace; it does not silently modify an arbitrary repository or run arbitrary generated code.

### Skyfall Learning Engine (SLE) — review branch

The opt-in Skyfall Learning Engine (SLE) is integrated into `integration/v4-release` via [PR #35](https://github.com/Warrior1012/Skyfall/pull/35), merge commit `e48691ef85882a042d5df9da1934a38d14c09302`. It adds local episodic and semantic memory, registered-skill outcome history, relevance-ranked verified-memory recall and user-approved advisory procedure recall in future proposals, manual unverified fact entry, descriptive skill drafts, explicit user feedback, preview-bound fact verification with content SHA-256, selective forgetting, bounded retention and local-only reflection using the already-configured Ollama planner.

SLE is disabled by default. Turning it off pauses new writes and reflection but preserves manual read-only inspection and explicit deletion; planner recall is disabled while SLE is paused. Reflection outputs are committed atomically, source-linked memories are deleted together, and schema upgrades downgrade legacy verification flags until facts are explicitly reviewed again. When enabled, it stores only bounded V4 DAG plan outcomes, terminal registered-skill outcomes and explicitly supplied feedback. The optional hybrid UIA collector stores a generic success episode only for a LIVE run accepted by the host completion verifier, and records aggregate step/dispatch/replan counters rather than action or screen content. Exception, cancellation, dry-run and uncertain exits are not treated as verified successes or failures. Fact verification is bound to the exact reviewed content; edited facts lose recall eligibility. It does not persist screenshots, raw OCR, audio, transcripts, task objectives or credentials. Only verified facts, trusted registered-skill outcomes and explicitly user-approved descriptive procedure templates are passed to the planner as bounded, schema-validated untrusted context. Approved procedures remain non-executable untrusted hints, with approval bound to the registry digest and exact procedure content; they cannot enter the frozen registry or bypass PolicyGate. This milestone is not an always-on screen observer, automatic source-code self-modifier or production-ready autonomous learner. Hosted Windows/Python 3.11 CI passed on the final PR #35 source head `399c28533f75026c549d42902821908223267dab` (run #988, including the full suite, focused M21/M22/M26/M27 checks, packaging, release archive and install/upgrade/uninstall checks); the focused M21 run #349 also passed. Physical Windows 11 acceptance and real Ollama performance measurements remain separate gates.

The Windows 11 physical acceptance steps are documented in [docs/SLE_PHYSICAL_ACCEPTANCE.md](docs/SLE_PHYSICAL_ACCEPTANCE.md).

### V4 hybrid desktop runtime (`v4-hybrid-runtime`)

The review branch adds an opt-in hybrid UIA runtime:

- Bounded observe → propose → review → re-observe → dispatch → verify flow.
- Evidence-bound action proposals, short-lived observations and UIA fingerprint revalidation.
- Exact visible UIA control clicks and approved text entry into non-sensitive Edit controls.
- Native Windows input monitoring, user-takeover handling, held-input release and visible Stop control.
- Observation-local numbered UIA candidates; duplicate/ambiguous controls are excluded.
- OCR/OpenCV visual hints and Set-of-Mark overlays. OCR and geometry hints are **not** directly actionable.
- Explicit crop/window/virtual-desktop coordinate transforms and a coarse frame-change gate.
- Optional local Ollama VLM selection, disabled unless `OLLAMA_VISION_MODEL` is configured. It may select a current UIA-backed candidate; it cannot return click coordinates or dispatch input.
- Metadata-only hybrid approval receipts and an ephemeral process-local SessionVault.
- A separate M27 Central Host process, a per-user SID-derived Windows mutex, protected Windows Named Pipes (user/SYSTEM DACL, remote-client rejection, token impersonation and SID/PID verification), and an official MCP SDK v2 Gateway with real stdio and authenticated loopback Streamable HTTP transports. The Gateway exposes six bounded tools and never creates a fallback local Host.

### M27 Central Host and MCP Gateway

On the consolidated `integration/v4-release` branch, start the independently running Host in one terminal:

```powershell
python -m orchestrator.central_host_process
```

Start an official MCP stdio Gateway in the MCP client configuration:

```powershell
python -m orchestrator.mcp_gateway --transport stdio
```

For authenticated loopback Streamable HTTP, set a random token in `SKYFALL_MCP_HTTP_TOKEN` and use `python -m orchestrator.mcp_gateway --transport streamable-http --port 8765`. The Gateway refuses wildcard/public binds and fails closed when the Host pipe is unavailable. See [M27 Central Host and MCP operations](docs/M27_CENTRAL_HOST_MCP.md) for setup, IPC framing, DACL/token security, shutdown, recovery, transports and limitations.

### Important current architecture boundary

The V4 DAG executor and hybrid desktop path use the same session `PolicyGate` instance for hybrid action risk and LIVE dispatch. `SafetyGate` remains the pre-capture privacy/cloud policy layer. DAG and hybrid approval writes use the schema-v3 `v4_approval_receipts` ledger, with metadata-only, target-bound, single-use receipts. M21 is integrated on `integration/v4-release`: declared sensitive inputs are staged in SessionVault before policy callbacks/approval hashing; taint is propagated through skills and DAG dataflow; sensitive history/artifact metadata and logs/MCP/IPC responses are guarded by shared screening and redaction. The scanner is heuristic, not universal DLP, and Python/provider/OS copies cannot be promised zeroized. Executable hybrid proposals remain process-local and cannot resume after restart.

### Scoped capture boundary

The visual analysis pipeline uses a typed, privacy-gated capture request. M22 strengthens it with process-incarnation identity, fail-closed sensitivity checks before pixel acquisition, protected/password metadata redaction, foreground-drift rejection and verified DPI transforms. Whole-window browser screenshots are deliberately denied because the capture would include address-bar/tab chrome; browser UIA metadata-only inspection remains available until a trusted viewport-only capture boundary exists. Frames remain in memory and OCR/OpenCV output remains read-only evidence, not permission to click.

## Safety and privacy

- `PRIVATE` is the default mode.
- V4 guided planning uses the local Ollama provider; network/cloud inference is not used as a silent fallback.
- The hybrid runtime defaults to `DRY_RUN`. LIVE mode must be explicitly selected and requires its Windows safety controls to initialize.
- Each hybrid action is separately reviewed. L2 requires typed `YES`; L3 requires typed `APPROVE`. L3 cannot be approved by voice or an MCP client.
- The visible `STOP SKYFALL` control, double-Esc and `Ctrl+Alt+Esc` provide cancellation paths. Physical user input can trigger takeover.
- Password/sensitive Edit controls are excluded from hybrid text entry.
- Uncertain dispatched actions are not blindly retried; they are treated as unknown and require human reconciliation.
- Screenshots, raw OCR, typed values and secret values must not be sent in MCP responses or stored in approval receipts.

**Memory note:** the SessionVault stores mutable UTF-8 buffers, overwrites vault-owned buffers on consume/expiry/discard/clear, and requires a `windows_host.text_entry` capability for local text entry. The approval UI shows a redacted summary. Python strings/bytes returned to the input sink and interpreter copies cannot be guaranteed zeroized; cleanup remains best-effort, not cryptographic erasure.

## Requirements

- Windows 10/11, with an interactive desktop for UIA and capture features.
- Python 3.11.
- Git and PowerShell.
- Ollama running locally for V4 task planning.
- A microphone only for optional voice features.
- A compatible local vision model only if you explicitly enable the optional VLM fallback.

The target development hardware is an RTX 3050 6 GB laptop with 16 GB RAM. A configured GPU reservation is **not** proof that a model fits or stays under a memory ceiling; model peak VRAM and latency still need to be measured on the target machine.

## Installation

Open PowerShell:

```powershell
git clone https://github.com/Warrior1012/Skyfall.git
cd Skyfall

py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1

python -m pip install --upgrade pip
python -m pip install -r requirements-dev.txt
python -m pip check
```

If PowerShell blocks virtual-environment activation for the current session:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\.venv\Scripts\Activate.ps1
```

Optional voice dependencies:

```powershell
python -m pip install -r requirements-voice.txt
```

Do not install the voice stack unless you need microphone features. Keep generated databases, local configuration, model data and runtime artifacts out of Git.

## Run Skyfall

### Legacy V1/V2 CLI

```powershell
python agent.py
```

### V4 guided task engine

Switch to the V4 development branch first:

```powershell
git fetch origin
git switch --track origin/v4-hybrid-runtime
python skyfall_v4.py
```

Ollama must be running locally and the configured text model must already be available. The V4 flow asks for a task, creates a bounded proposal, shows the plan, requires typed `RUN`, and obtains typed approvals for consequential nodes.

### Hybrid desktop mode

From the V4 CLI, use the opt-in command:

```text
:hybrid Save the current Notepad document
```

Choose `DRY_RUN` unless you are deliberately performing a controlled, supervised action. LIVE requires the Windows hooks and visible Stop control to initialize. Each action needs its required typed approval. The runtime currently supports exact UIA controls and non-sensitive Edit fields; it is not a general-purpose coordinate clicker.

### M27 persistent Central Host and official MCP Gateway

The M27 software implementation is integrated into `integration/v4-release` through [integration PR #26](https://github.com/Warrior1012/Skyfall/pull/26) and passed the combined Windows regression workflow. It is not merged into `main` or `v4-hybrid-runtime`.

```powershell
git fetch origin
git switch --track origin/integration/v4-release
python -m pip install -r requirements-dev.txt
```

Start the independent Central Host in one PowerShell window:

```powershell
python -m orchestrator.central_host_process
```

The Host acquires the per-user Windows named mutex, creates one V4Session, and starts the ordinary and high-priority Named Pipe listeners. It owns the PolicyGate, StateStore, approvals, active desktop controller and task-scoped SessionVault. The server DACL grants access only to the current user's SID and LocalSystem; remote pipe clients are rejected. Each connection is authenticated by impersonating the actual pipe client token, comparing its SID to the configured SID, checking the OS-reported client PID's token SID as defense-in-depth, and reverting impersonation in a guaranteed cleanup path.

Start an official MCP SDK v2 stdio Gateway in a second PowerShell window:

```powershell
python -m orchestrator.mcp_gateway --transport stdio
```

For a local Streamable HTTP Gateway, set a fresh 256-bit random hexadecimal bearer token in the environment and bind to loopback only:

```powershell
$env:SKYFALL_MCP_HTTP_TOKEN = python -c "import secrets; print(secrets.token_hex(32))"
python -m orchestrator.mcp_gateway --transport streamable-http --port 8765
```

The HTTP listener binds only to `127.0.0.1`; every request must come from a loopback peer, carry the bearer token, and pass exact Host and Origin validation. The server also enables the SDK's DNS-rebinding protections. Do not expose the Gateway through a public interface or reverse proxy.

Use the six tools: `skyfall_host_health`, `skyfall_status`, `skyfall_observe`, `skyfall_propose`, `skyfall_execute_authorized`, and `skyfall_stop`. Propose never dispatches input. Execute requires visible typed human approval at every MCP risk level, then dispatches only after the Host's single-use approval receipt is consumed by PolicyGate; MCP clients cannot create or consume approval receipts themselves. Stop uses a separate high-priority pipe and does not queue behind ordinary requests.

Shut down the background Host gracefully from another terminal:

```powershell
python -m orchestrator.central_host_process --shutdown
```

A Gateway never starts a fallback in-process V4Session. If the Host is unavailable, IPC requests fail closed; a later request reconnects to the named pipe after the Host restarts. The deprecated `python -m orchestrator.mcp_stdio` command is only a compatibility alias to the official stdio Gateway and also requires the Central Host to be running.

M27 hosted Windows CI evidence and the consolidated integration test history are recorded in [docs/PROJECT_STATUS.md](docs/PROJECT_STATUS.md). Hosted CI does not replace the target-laptop physical acceptance procedure. See [docs/M27_CENTRAL_HOST_MCP.md](docs/M27_CENTRAL_HOST_MCP.md) for protocol, DACL, token, mutex, recovery, transport and security details.
## Development

Run the automated suite from the repository root:

```powershell
python -m pytest -q
python -m pytest -q -rs
```

Check dependencies:

```powershell
python -m pip check
```

Interactive desktop tests may be opt-in or skipped on hosted CI. A successful CI run does not establish physical Windows input-hook, foreground-window, DPI, microphone, VLM/VRAM or application compatibility on a developer's laptop. See the acceptance procedures under [docs/README.md](docs/README.md).

## Known limitations

1. M21 secret scanning and redaction are heuristic controls, not universal DLP. Arbitrary user-authored binary/compressed workspace artefacts are not comprehensively scanned; Python strings, interpreter/provider buffers and OS copies cannot be reliably zeroized.
2. M22 deliberately blocks whole-window browser screenshot/OCR until a trusted viewport-only source-crop boundary exists. Physical multi-monitor, mixed-DPI and target-desktop capture acceptance remains outstanding; DXcam/driver/OS copies cannot be guaranteed zeroized.
3. M23 includes a GPU lease/model lifecycle state machine and readiness/epoch handling, but configured VRAM reservations do not prove actual peak VRAM or latency on the target RTX 3050 laptop.
4. OCR/OpenCV and weak visual hints remain non-actionable. UIA-backed candidates are required for current safe interaction; this is not a general canvas-control clicker.
5. M26 adds cross-application DAG execution with explicit TaskScope/process identity. That does not imply every hybrid foreground UIA action can safely target arbitrary windows or apps.
6. M27's persistent Central Host and official six-tool MCP Gateway are integrated on `integration/v4-release` only. They are not merged into `main` or `v4-hybrid-runtime`.
7. M28 supports local voice task interaction and bounded exact-HWND frame sampling, but not a persistent multimodal Realtime AI session that continuously streams screen and microphone audio to a model.
8. The per-user PowerShell installer and Windows ZIP packaging are implemented, but the installer is unsigned, the dependency lock is not hash-locked, third-party UNKNOWN licence metadata still needs manual review, and no production release channel exists.
9. Hardware-specific Windows acceptance, security review and release sign-off remain separate gates.

## Documentation

Start with [docs/README.md](docs/README.md) for the full documentation map.

| Document | Purpose |
|---|---|
| [Project status](docs/PROJECT_STATUS.md) | Current M21–M29 integrated implementation and acceptance tracker |
| [M21 secret-flow audit](docs/M21_SECRET_FLOW_AUDIT.md) | Sensitive-data source-to-sink audit and SessionVault/taint protections |
| [M22 capture privacy audit](docs/M22_CAPTURE_PRIVACY_AUDIT.md) | Browser privacy, typed capture, process identity and DPI controls |
| [Claude independent review](docs/CLAUDE_INDEPENDENT_REVIEW.md) | Adversarial code review charter and copy-ready review instructions |
| [M25 postconditions](docs/M25_POSTCONDITIONS.md) | Typed LIVE action verification, UIA state evidence, fail-closed outcomes and recovery |
| [V4 foundation plan](docs/V4_FOUNDATION_PLAN.md) | V4 M0–M20 foundation scope and history |
| [V4 policy model](docs/V4_POLICY_MODEL.md) | DAG PolicyGate, risk and provenance |
| [Hybrid integration](docs/hybrid_integration.md) | Hybrid runtime architecture and current authority boundaries |
| [Reference-derived features](docs/V4_REFERENCE_FEATURES.md) | Open Skydive/Freefall-inspired patterns implemented natively |
| [GPU resources](docs/V4_GPU_RESOURCES.md) | GPU lease, reservations and optional vision resource policy |
| [MCP Host](docs/V4_MCP_HOST.md) | Historical V4 in-process MCP host notes |
| [M28 voice/live](docs/M28_VOICE_LIVE_INTERACTION.md) | Local voice session, explicit mic consent, approval limits and bounded live observation |
| [M29 packaging](docs/M29_PACKAGING.md) | Windows install, upgrade, rollback, uninstall and operational safeguards |
| [Supported apps](docs/SUPPORTED_APPS.md) | Compatibility matrix and automation limitations |
| [M27 Central Host + MCP](docs/M27_CENTRAL_HOST_MCP.md) | Persistent Host, secure Named Pipe IPC and official MCP SDK v2 Gateway |
| [V4 physical acceptance](docs/V4_PHYSICAL_ACCEPTANCE.md) | Existing V4 Windows acceptance procedure |
| [Hybrid physical acceptance](docs/HYBRID_PHYSICAL_ACCEPTANCE.md) | Hybrid input, approval, privacy and MCP acceptance procedure |
| [V3 audit](docs/V3_AUDIT.md) | Historical V3 stabilization and audit findings |

## Development principles

- Preserve working V1–V4 behavior; do not rebuild the project from scratch.
- Prefer Windows APIs and UIA over brittle coordinate-only automation.
- Treat screen content, OCR, browser text and model output as untrusted data.
- Keep permissions deterministic and outside the planner/VLM.
- Default to local execution and fail closed when privacy or target identity is uncertain.
- Keep code changes small, reviewable and covered by focused regression tests.
- Distinguish implemented code, partial integration, CI evidence and physical acceptance.
- Never claim support for an application or workflow without concrete evidence.
