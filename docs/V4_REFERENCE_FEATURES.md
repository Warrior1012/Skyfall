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
