# Hybrid runtime physical acceptance (Windows 11)

**Status: NOT RUN.** Passing isolated Python tests does not establish that the
Win32 input hooks, foreground-window handling, release callbacks or actual
MCP client interoperate correctly on the target machine. Keep LIVE mode
unavailable until this checklist is completed and reviewed.

## Test safety

- Use a disposable Windows profile and a Notepad document containing dummy text.
- Do not use browser sessions, password managers, financial apps, personal documents,
  production repositories, or any window containing secrets or personal data.
- Keep the machine unlocked and supervised. Do not elevate Skyfall unless a
  specific acceptance case requires it; record the elevation state.
- Confirm the always-on-top `STOP SKYFALL` window is visible before any LIVE test. Confirm its button and window-close both cancel the task.
- Confirm double-Esc and `Ctrl+Alt+Esc` cancel even between actions; confirm `Ctrl+C` interrupts the CLI.
- Stop immediately if the active window or selected control differs from the test target.

## Runtime and desktop evidence

1. Start in `DRY_RUN`. Inspect the disposable Notepad window and create a proposal
   to click one harmless control. Confirm that the action is reported as simulated
   and that no key or mouse event is sent.
2. Change the foreground window after observing it. Confirm the proposal is rejected
   as stale/window-changed and no input is sent.
3. Reorder, rename or disable the observed control and repeat. Confirm the changed
   fingerprint/evidence cannot be reused.
4. Attempt to target a password or sensitive field. Confirm it is rejected before
   dispatch. Confirm the existing V4 `SafetyGate.assert_capture_allowed()` is called
   before any screenshot/capture path.
5. Confirm a visible enabled Edit control is required for text entry and a visible,
   enabled clickable UIA control is required for click actions. Ambiguous matches
   must be rejected.

## Approval and user control

1. Confirm L1 inspection can be dispatched only under the trusted local risk policy.
2. Confirm L2 actions pause for a human decision and do not execute without it.
3. Confirm L3 actions accept only a typed `APPROVE`; voice or MCP must not create
   or upgrade an approval.
4. Confirm approval is bound to proposal digest, evidence digest, risk level and
   expiry, and is consumed once. A replay must fail.
5. While LIVE hooks are active, physically move the mouse or press a key. Confirm
   the task enters `TAKEN_OVER`, stops dispatching and requires explicit continuation.
6. Double-tap Esc after takeover. Confirm cancellation is still detected.
7. Trigger cancellation while a modifier key and mouse button are held. Confirm
   `release_all()` attempts reverse-order release. Force one release callback to
   fail in a controlled harness and confirm the outcome is `OUTCOME_UNKNOWN`, not
   success, and the failed release remains available for cleanup/reconciliation.
8. Make the backend throw after dispatch or make the postcondition verifier fail.
   Confirm the outcome becomes `OUTCOME_UNKNOWN`, the loop does not retry, and
   continuing requires explicit reconciliation plus a fresh observation.
9. Confirm resume requires both an explicit continuation decision and a new
   observation. Old evidence and approvals must not survive takeover/resume.

## Windows hooks and MCP server

1. Start `UserInputMonitor.start_windows_hooks()` in a non-elevated session. Verify
   physical mouse/key events are detected, but tagged Skyfall `SendInput` events
   are ignored. Repeat with an elevated foreground application only if separately
   approved for testing.
2. Confirm both low-level hook handles and the hook worker are active before LIVE
   dispatch is enabled. Confirm failed hook installation keeps LIVE disabled.
3. Start the local MCP HTTP server on `127.0.0.1`. Confirm attempts to bind to
   `0.0.0.0`, a LAN IP, or another non-loopback host fail closed.
4. Confirm requests without a token and with an incorrect token receive HTTP 401.
   Confirm a valid token reaches the JSON-RPC service. Do not log or persist the token.
5. Use an actual MCP client to inspect the tool list. It must expose only status,
   privacy-filtered observation summary, proposal creation and execution of an
   already human-approved proposal. It must not expose shell, arbitrary keyboard/
   mouse, arbitrary filesystem, screenshot or self-approval tools.
6. Confirm duplicate JSON keys, `NaN`, oversized bodies, invalid tool arguments,
   non-loopback binding and rate-limit overflow are rejected.
7. Confirm responses containing raw OCR, screenshot/frame, window title, field
   value, clipboard, credential, URL or path fields are rejected before serialization.

## Local inference and privacy

1. Confirm adapter construction does not open the microphone, capture a frame,
   speak, or invoke a model.
2. Confirm local Whisper, Windows SAPI, local OCR/visual candidates and Ollama
   work without sending data off-device.
3. In `PRIVATE`, install a spy cloud provider and confirm it is never invoked,
   even when a cloud handler is present in the tier map.
4. In an explicitly opted-in non-PRIVATE mode, test that cloud generation still
   requires user consent, a cropped/minimized payload and a non-sensitive payload.
   Confirm credentials, raw screenshots/audio, passwords, OTPs and API keys are
   never passed into the cloud adapter.
5. Confirm this adapter layer does not bypass the existing V4 provider budget
   accounting. Do not configure recurring paid inference for acceptance.

## Evidence to record

Record Windows build, Python version, repository commit, active privacy mode,
Ollama model, GPU/driver, microphone and MCP client versions, hook start/stop
results, test outcomes and any exception codes. Do not attach screenshots or logs
containing personal data, OCR text, secrets or bearer tokens.

**Release gate:** Until every relevant physical test passes on the target Windows
11 laptop, keep production composition in `DRY_RUN`; do not describe the hybrid
runtime as a fully integrated or hardware-validated desktop operator.
