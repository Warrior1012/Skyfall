# Phase 2 manual acceptance test (Windows)

This is a local-only registration-form test. It uses fake data, does not create an account, and does not submit anything to the internet.

## 1. Update and install

From PowerShell:

```powershell
cd "$HOME\Desktop\tanishq\coding\Skyfall-Latest"
git pull origin main
python -m pip install --upgrade pip
# Remove the old GUI OpenCV wheel to avoid conflicting cv2 files.
pip uninstall -y opencv-python opencv-contrib-python opencv-contrib-python-headless opencv-python-headless
pip install -r requirements.txt
pip install -r requirements-dev.txt
python -m pytest -q
```

## 2. Start the local test page

Open a second PowerShell window in the repository root:

```powershell
python -m http.server 8765 --directory tests/fixtures
```

In Chrome, open:

```text
http://127.0.0.1:8765/unfamiliar_registration.html
```

Use only fake values such as `Demo User` and `demo@example.test`.

## 3. Test screen perception and Observe-Act-Verify

In the first PowerShell window, start Skyfall:

```powershell
python agent.py
```

Run these commands:

```text
list windows
inspect app Chrome
analyze screen for Chrome
click control "Preview registration" in Chrome expect text "Preview ready. Nothing was submitted."
analyze screen for Chrome
```

Type `YES` when Skyfall requests confirmation for screen analysis or clicking.

Expected result:
- `analyze screen` reports OCR text with confidence and desktop-coordinate bounds, plus UIA controls when Chrome exposes them.
- The click report includes UIA and best-effort screen-frame change detection, then checks the explicit expected OCR text postcondition.
- The final analysis contains the text: `Preview ready. Nothing was submitted.`
- The local page remains open and no registration request is sent.

If Chrome does not expose the button through UIA, this test should report that it could not find the exact control. Do not loosen the exact-name/ambiguity checks; inspect the returned UIA metadata and use the OCR coordinates as diagnostic evidence instead.

## 4. Privacy and fail-closed checks

- Open a sensitive app/window from the seeded privacy blocklist and confirm screen analysis is blocked before capture.
- Open a browser new-tab page with no confirmed URL and confirm capture is refused.
- Confirm `list windows` reports only aggregate skipped counts/reasons, not blocked window titles.
- Confirm `PRIVATE` mode never contacts a cloud provider.

## 5. Cleanup

Stop Skyfall with `exit`, then stop the local HTTP server with Ctrl+C in the second PowerShell window.
