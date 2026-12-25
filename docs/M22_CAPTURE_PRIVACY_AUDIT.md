# M22 capture privacy and observation-integrity audit

**Audit baseline:** `integration/v4-release` at `244dcb15cfef27bae9681503ea3a28fa0696e36a` (M29 integrated; PR #27 merged).  
**Preserved architecture:** typed `CaptureRequest` / `ScopedDesktopObservation`, exact HWND/PID binding, UIA identity checks, TTL, non-activating capture, in-memory read-only frames, explicit release, coordinate transforms and M24 UIA-first semantic grounding.

## Privacy audit

### Browser URL, address bar and tab metadata

Supported browser families are detected by process name. Recognizable but unapproved browser families are rejected by conservative process-name heuristics rather than treated as ordinary desktop applications. The trusted browser-owned address Edit is found only through the allowlisted AutomationIds, and its visibility, enabled state and UIA `IsPassword` state are verified before reading its URL. In ordinary and hybrid UIA snapshots, that address-bar Edit is marked protected and its provider-supplied name and AutomationId are suppressed, in case the provider exposes the current URL through the control name. If the field is password-protected or its sensitivity cannot be established, URL inspection fails closed. Embedded URL credentials are rejected by the URL normalizer.

The raw URL (including path, query and fragment) is used only transiently by the local `SafetyGate` blocklist. The returned observation context contains neither the raw URL nor a safe-origin string. Browser tab/title text is replaced by an empty value plus a SHA-256 title identity. UIA Tab/TabItem labels and AutomationIds are replaced by generic markers. Window-list output, target descriptions and ambiguity diagnostics use the generic label `Browser window` rather than a browser title. Raw query values, fragments, embedded credentials and tab titles therefore do not enter typed observations, JSON metadata, target-list results, logs or MCP output.

Whole-window browser screenshots are refused after the source-level privacy gate and before camera/DXcam acquisition. This is deliberate: a full browser-window crop necessarily includes browser chrome and can expose URL/query/token and tab metadata. Until a trusted viewport-only source-crop backend exists, the software supports browser UIA metadata-only observation, not browser screenshot/OCR.

### Password and protected Edit controls

Every Edit control encountered by the common UIA record builder is checked against UIA `IsPassword`. A password Edit's name and AutomationId are suppressed before observation serialization. An unknown sensitivity result raises a privacy error rather than silently dropping the control and treating the rest of the tree as safe. The trusted browser address Edit receives the same check before `get_value()`. Screen capture separately scans all UIA descendants for password Edit controls before focusing the target or acquiring a screenshot.

OCR/OpenCV receives no browser screenshot from the browser route. For non-browser capture, the password gate is source-side and precedes DXcam; post-capture blur is not used as a privacy substitute. M24's protected-region logic still suppresses intersecting OCR/geometry candidates, and visual hints remain non-actionable.

### Source-level blocklist

All screenshot routes converge on `desktop_automation.capture_screen`, including `orchestrator.perception.capture._capture_raw`. `capture_screen` enters `_context`, which invokes `SafetyGate.assert_capture_allowed` on window title/process before browser URL inspection, then repeats the check with the confirmed URL. It performs no DXcam acquisition if that gate denies. Browser screenshots are denied before password scanning, activation, monitor lookup or camera creation. The UIA-only route still requires the same privacy gate.

## Observation identity and geometry

The process identity now includes the OS process creation timestamp in addition to PID, HWND, process name, title hash and UIA fingerprint. Reuse of the same numeric HWND/PID after process restart is rejected when the creation timestamp changes. Typed observations remain TTL-bound and the existing before/after UIA identity checks and exact-window capture binding are preserved. The pixel backend rechecks the exact foreground HWND during and after acquisition; a foreground switch aborts the request and overwrites the temporary app-owned full-monitor frame before returning an error.

The coordinate transform continues to use physical virtual-desktop coordinates, permits negative monitor origins, validates crop containment and keeps explicit per-axis DPI scale. `CoordinateTransform.from_capture` no longer silently supplies a 100% scale or truncates non-integer frame dimensions; the capture backend must provide verified dimensions and explicit DPI metadata. The Windows capture path establishes Per-Monitor DPI Awareness v2 before resolving coordinates and reports the physical-pixel mapping explicitly.

## Regression coverage added

The M22 adversarial tests cover:
- Browser address Edit `IsPassword=True` and unknown sensitivity; neither path reads the address value.
- Browser tab titles are suppressed from list-window results, target descriptions, ambiguous-target diagnostics and browser UIA Tab/TabItem metadata.
- Recognizable unapproved browser process names fail closed instead of using the generic desktop capture route.
- Browser context title/URL suppression and whole-window screenshot denial before camera acquisition.
- Password Edit name/AutomationId redaction in both ordinary and hybrid UIA observation; unknown Edit sensitivity fails closed.
- Process restart with reused HWND/PID/title invalidates the observation identity.
- Foreground drift between capture acquisition and post-capture verification is rejected, and the temporary full-monitor frame is overwritten before the error returns.
- Successful capture returns an independent window crop and overwrites the temporary full-monitor NumPy copy; a regression asserts the source copy is cleared while the crop remains intact.
- Deterministic mixed-DPI transforms with negative monitor coordinates, strict capture geometry metadata and topology/crop containment rejection.

Existing scoped-capture, frame-gate, DPI-awareness, SOM/grounding, M24 and M25 tests remain in place. Their compatibility must be confirmed by the Windows/Python 3.11 workflow.

## Physical Windows acceptance procedure (not simulated)

On a real Windows 11 machine, use at least two displays with different scaling factors (for example 100% and 150%), with one secondary display positioned left of or above the primary display. Verify:
1. Windows reports the process as Per-Monitor DPI Awareness v2 on the capture thread.
2. Capture a non-browser test window on each monitor, at both scaling factors, and move it between monitors. Confirm HWND/PID/process-incarnation/UIA identity is stable and that stale observations are rejected after movement or reconfiguration.
3. Compare a known UIA rectangle against a captured crop and confirm round-trip frame↔physical-desktop coordinates within one physical pixel, including negative X/Y origins.
4. Change display resolution, disconnect/reconnect a monitor and change scaling while a task is paused. Confirm old transforms/observations are discarded and fresh capture is required.
5. Place the browser in foreground with a URL containing a path/query/fragment and a tab title containing synthetic sensitive text. Confirm UIA-only observation exposes neither string and that no DXcam frame is acquired. Test Chrome, Edge, Firefox, Brave and Opera; unsupported browser families must remain denied.
6. Place a password Edit on a non-browser window. Confirm the source-level gate denies capture before DXcam and that neither UIA observation API returns its name or AutomationId.

Record the Windows build, GPU/display adapter, monitor model/EDID, DPI settings, test commit and outcomes. Simulation tests do not satisfy physical acceptance.

## Remaining limitations

- Browser screenshot/OCR is intentionally unavailable until the implementation has a trusted viewport-only capture boundary that excludes browser chrome and can be identity-verified before pixel acquisition.
- The physical multi-monitor/DPI procedure above has not been performed by this software-only patch; no physical acceptance is claimed.
- Providers that expose incomplete or unreliable UIA metadata may cause capture/observation to fail closed. This trades coverage for privacy.
- Secure desktop/UAC prompts and third-party overlay surfaces are not supported capture targets.
- Explicit overwrite applies to application-owned NumPy copies only. Skyfall cannot guarantee zeroization of DXcam internal ring buffers, display-driver/Desktop Duplication buffers, operating-system memory, Python immutable objects or interpreter-managed copies.
