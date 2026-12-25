# V4 Desktop Skills (M8b)

## Initial capability

The first desktop adapter deliberately exposes only:

- `desktop_inspect_window`: inspect the active or specified Windows UI Automation
  window and return bounded control labels.
- `desktop_click_control`: click one exact, visible, enabled UIA control only when
  that control is present in a fresh inspection snapshot.

The second skill requires a `ParamRef` to the first skill's `snapshot` output.
It re-reads the window and refuses the action if the window identity or UIA
fingerprint changed after inspection.

## Safety model

- Inspection is L2 and uses the existing V1/V2 privacy gate before traversing UIA.
- Snapshot output is marked sensitive and untrusted in the V4 taint ledger.
- A click consumes that snapshot through `ParamRef`; taint therefore escalates
  the UI-input sink to typed L3 approval.
- Risky labels use the same deterministic label classifier as existing V1/V2
  permission logic. L4 labels remain hard-blocked.
- The adapter rechecks the existing SafetyGate immediately before dispatch.
- Clicks must produce a UIA or visual state change; otherwise the executor treats
  the non-idempotent outcome conservatively as unknown.

The snapshot omits window titles, URLs, HWNDs, screen bounds, screenshots, OCR
text and control values. It retains only a one-way title digest, process identity,
UIA fingerprint and bounded control names/types/automation IDs. Snapshot records
are still sensitive local data; set `save_history=False` to prevent V4 history
retention.

## Deliberately deferred

Typing, keyboard shortcuts, coordinate clicking, OCR clicking, app launching,
browser navigation and arbitrary desktop workflows are not enabled by this
adapter. They need their own action contracts, taint-aware approval and
post-condition tests. Interactive Windows UIA/foreground-window acceptance must
be performed on the actual user desktop; hosted CI does not prove it.


## Exact UIA text entry (M15)

The new desktop_set_edit_text skill is limited to a visible, enabled UIA Edit
control that appears exactly once in a fresh inspection snapshot. It can also
match the AutomationId when supplied. It refuses a stale window fingerprint,
ambiguous targets, non-Edit controls and any window containing a password
field or an Edit control whose password status cannot be read.

Text entry always requires typed L3 approval. The lower-level UIA setter independently rechecks the exact process ID, process name, window-title digest and fresh UIA fingerprint immediately before dispatch, so the skill's first fresh-snapshot check is not the only guard. The input parameter is marked
sensitive and omitted from durable parameter history. The V4 bridge uses the
UIA set_edit_text method only; it does not fall back to keyboard simulation,
clipboard pasting, coordinates or OCR. After dispatch, it reads the value back
inside the process and compares it in memory. The value is never included in
the returned result or summary.

This is not yet a general typing or keyboard API. Multi-line field behavior,
foreground-window behavior and application-specific UIA providers still need
physical acceptance on the target Windows machine.
