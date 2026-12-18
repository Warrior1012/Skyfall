# P1 cross-application acceptance (Windows)

This suite separates mocked regression tests from tests that exercise real desktop
applications. It is opt-in because GitHub-hosted runners and locked desktops do not
provide a reliable interactive UI session.

## 1. Install and run the ordinary suite

From the repository root in PowerShell:

```powershell
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
```

The real-desktop tests should be skipped unless explicitly enabled.

## 2. Prepare a real Windows desktop

- Sign in to Windows and keep the desktop unlocked.
- Open Notepad and leave a normal, non-sensitive document visible.
- Do not leave passwords, banking pages, private messages, or personal documents visible.
- For additional applications, open them manually and use their exact process names in
  `SKYFALL_TEST_APP_TARGETS`. Examples: `notepad.exe`, `Code.exe`, `blender.exe`.
- Calculator may be hosted by ApplicationFrameHost on some Windows builds; do not assume
  its visible top-level process is always `calc.exe`.

Run the baseline Notepad tests:

```powershell
$env:SKYFALL_RUN_WINDOWS_INTEGRATION = "1"
$env:SKYFALL_TEST_APP_TARGETS = "notepad.exe"
python -m pytest -v -m windows_integration tests/windows_integration
```

For multiple already-open apps:

```powershell
$env:SKYFALL_TEST_APP_TARGETS = "notepad.exe,Code.exe,blender.exe"
python -m pytest -v -m windows_integration tests/windows_integration
```

Each target is tested for generic window resolution, UIA observation, in-memory
window capture, and local RapidOCR processing. A failure in one app is evidence to
investigate; do not hide it by adding an app-specific hardcoded success path.

## 3. Browser URL verification

Start the local fixture server in a second PowerShell terminal:

```powershell
python -m http.server 8765 --directory tests/fixtures
```

Open this exact local page in one browser window:

```text
http://127.0.0.1:8765/unfamiliar_registration.html
```

Use `list windows` to find that browser window's HWND. Set the exact selector
(the selector avoids ambiguity when several browser windows are open):

```powershell
$env:SKYFALL_TEST_BROWSER_TARGET = "hwnd:123456"
python -m pytest -v -m windows_integration tests/windows_integration
```

Replace `123456` with the HWND shown by Skyfall. The test requires the browser's
verified origin to be `http://127.0.0.1`; an unconfirmed URL must fail closed.
Do not use a real registration form or submit anything.

## 4. Acceptance matrix

| App category | Required evidence | Current P1 test |
|---|---|---|
| Win32 (Notepad) | Resolve window, inspect UIA, capture, OCR | Automated opt-in |
| Win32 / packaged app (Calculator) | Confirm actual process/window identity first | Manual; process can be ApplicationFrameHost |
| Electron (VS Code) | UIA traversal completes within budget; capture/OCR works | Automated opt-in when installed/open |
| Chromium browser | Verified local fixture origin; capture/OCR works | Browser-origin test + manual capture |
| Complex custom UI (Blender) | UIA and OCR limitations recorded; no false universal claim | Automated opt-in when installed/open |

## 5. Report failures precisely

Record the application name, Windows version, display scaling, monitor count,
process name, error code, and whether UIA observation, capture, or OCR failed.
Do not include screenshots, OCR text, account data, or private window titles in
public bug reports.

## 6. Cleanup

```powershell
Remove-Item Env:SKYFALL_RUN_WINDOWS_INTEGRATION -ErrorAction SilentlyContinue
Remove-Item Env:SKYFALL_TEST_APP_TARGETS -ErrorAction SilentlyContinue
Remove-Item Env:SKYFALL_TEST_BROWSER_TARGET -ErrorAction SilentlyContinue
```

Stop the local HTTP server with Ctrl+C.
