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
desktop rectangles, including an explicit DPI scale. Negative virtual-desktop
origins are supported for monitors positioned left of or above the primary
display. Mappings that leave the crop, target window, or virtual desktop are
rejected.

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
