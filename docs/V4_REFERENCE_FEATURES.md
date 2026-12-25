# V4 reference-derived capabilities

This document records two capabilities adapted into Skyfall's own Python and
V4 contracts. No source files are copied from either reference repository.

## Observation-local numbered control candidates

The hybrid UIA proposer uses temporary integer candidate IDs instead of asking
the local model to reproduce labels and AutomationIds. Only visible, enabled,
non-sensitive UIA buttons and Edit controls with a unique normalized label are
offered. Duplicate labels are excluded so the model cannot guess between
same-name controls. A selected ID is resolved only against the current
in-memory observation; the existing evidence-bound proposal, approval and
immediate UIA revalidation remain mandatory.

Candidate IDs are not permissions, are not persisted, and must never be
reused after a new observation.

Design influence: Open Skydive's numbered control targeting and immediate
re-verification:
https://github.com/Valen-Team/open-skydive

## Coarse frame-change gate

FrameGate samples a 256x160 luma grid from a privacy-approved, in-memory BGR
window frame. It retains only that small grid, not a screenshot. Repeated
unchanged frames can skip OCR and OpenCV geometry work when a caller explicitly
supplies a session-scoped FrameGate. UIA is still refreshed on every
analyze_screen call. A process/HWND scope change, frame-size change, or large
scene change forces a full analysis. Sub-threshold changes do not advance the
baseline, allowing gradual changes to accumulate.

This is an opt-in compute optimization only: it does not establish target
identity, approve an action, or replace fresh evidence checks. The screen is
still captured on every call; this gate skips downstream image analysis, not
capture. Callers must reset the gate after input or any event where a full
re-observation is required.

Design influence: Freefall's coarse luma-grid frame gate:
https://github.com/walidboulanouar/freefall


## Durable approval receipts and ephemeral secret values

The V4 StateStore now records metadata-only receipts for hybrid UIA approvals:
session/proposal identifiers, proposal and evidence hashes, risk level,
approval channel, decision, expiry and one-time consumption time. It never
stores action parameters, typed text, screenshots, or window/control text.
Consumption is an atomic SQLite update bound to the same session, proposal,
proposal digest, evidence digest, risk and expiry.

The hybrid runtime does not restore executable proposals from receipts after a
process restart. Proposals and evidence remain process-local, so a receipt is
an audit/replay-protection record, not a task-resume token.

Sensitive text-entry values are stored in a process-local \`SessionVault\`.
Action proposals contain only an opaque \`secret_ref\`; the value is exposed
transiently to the approval preview, consumed once by the Windows backend, and
discarded on runtime shutdown or expiry. The vault is memory-only and is not
claimed to provide secure memory wiping or protection from a compromised
process. No plaintext value is written to SQLite, proposal digests, or approval
receipts.


## Set-of-Mark visual grounding and coordinate mapping

\`CoordinateTransform\` binds a captured crop to its target-window and virtual
desktop rectangles, including an explicit DPI scale. Before UIA or
window geometry is read, the Windows host switches the current automation
thread to Per-Monitor DPI Awareness v2 and verifies the active context. The
capture then records physical crop/window/virtual-screen rectangles with a
1.0 physical-pixel scale; if the DPI context cannot be set and verified,
observation fails closed. Negative virtual-desktop origins are supported for
monitors positioned left of or above the primary display. Mappings that leave
the crop, target window, or virtual desktop are rejected.

\`build_som_snapshot\` creates observation-local numbered candidates in
priority order: privacy-filtered UIA controls, OCR text regions, then OpenCV
geometry regions. UIA candidates are only *eligible for policy-gated actions*;
OCR and geometry candidates are visual hints and are never marked actionable.
The overlay is rendered into a new in-memory BGR frame. Source frames are not
modified or written to disk.

A candidate selection must return the exact observation ID and fingerprint
shown to the model. Expired, stale, or cross-observation selections are rejected.
These IDs and boxes are grounding references, not permission tokens and not
direct Windows input coordinates. The host still needs a separate approved
action contract and fresh verification before dispatch.


## Optional local VLM fallback

The Windows hybrid host can enable a visual candidate fallback by setting
\`OLLAMA_VISION_MODEL\` to an already-installed local Ollama vision model.
The option is disabled when the variable is empty; the default text planner
continues to use its existing local text model.

The fallback runs only after the UIA/text proposer returns no next action. It
captures the same privacy-approved foreground window, verifies the process,
HWND, title hash and UIA fingerprint against the current observation, builds a
fresh Set-of-Mark overlay, and sends one cropped JPEG to the localhost-only
Ollama endpoint. The VLM must return strict JSON containing an action and a
candidate ID bound to the exact observation ID and fingerprint. It cannot
return coordinates, URLs, shell commands, or arbitrary inputs.

Only unique, visible, enabled, non-sensitive UIA controls can become actionable.
OCR text and OpenCV geometry candidates remain hints and are rejected for
click/type proposals. Text entry must be an exact substring of the user's
objective and is moved into the ephemeral SessionVault before proposal
construction. The normal evidence-bound approval, trusted hybrid SafetyGate risk
classification, UIA revalidation, and postcondition verification still apply.
The hybrid approval path is not yet unified with the V4 DAG PolicyGate; see
[hybrid integration](hybrid_integration.md) and [PROJECT_STATUS.md](PROJECT_STATUS.md).

Each vision request uses the single-slot GPU lease and an explicit reservation
(default 4096 MiB, manager ceiling 4608 MiB). Ollama receives \`keep_alive=0\`
for both the existing text planner and vision request, so model residency is
not intentionally retained between calls. The default configuration has no
vision model name and performs no VLM request. No cloud fallback is present.

The reservation is a configured budget, not a measurement of actual free VRAM.
When `nvidia-smi` is available on PATH, the Windows host performs a bounded
free-VRAM query for GPU 0 before taking the shared V4 executor GPU lease. If it
is unavailable, the manager enforces only the configured reservation ceiling
and does not claim to know what the display driver or other applications
currently consume. The target laptop's
6 GB RTX 3050 still requires physical load/latency testing with the exact
installed model before enabling this option for real tasks.


## Local MCP transport hardening

The loopback HTTP MCP endpoint validates the TCP peer as loopback, requires
the Host authority to resolve syntactically to a loopback address with the
exact bound port, and rejects Origin headers that are not same-port HTTP
loopback origins. Missing Origin is permitted for non-browser MCP clients.
Bearer-token authentication, request-size limits, strict JSON parsing,
duplicate-key rejection and tool allowlisting remain in force.
