# Skydive-Lite V1.1.1 (Hardened Safe Core)

Windows-first, local-first safe-core scaffold implementing the frozen V1.0 blueprint, V1.1 QA blocker fixes, and a small V1.1.1 usability patch.

## V1.1.1 usability changes
- Opens Chrome, Edge, Firefox, VS Code, Discord, Spotify, Blender, and common Windows apps through explicit executable resolution.
- Discovers other installed desktop apps by matching their Start Menu shortcut or an executable in trusted installation locations on PATH. User input is never passed to a shell.
- Keeps command shells and powerful system utilities restricted in V1 (for example Command Prompt, PowerShell, Windows Terminal, Registry Editor, and DiskPart).
- Understands "open a folder <name>", "open the folder <name>", "open folder named <name>", and absolute-path syntax.
- Resolves folder names by searching the user profile and current working directory with depth and directory exclusions. If multiple folders share a name, the terminal displays numbered full paths and asks which one to open; 0 cancels. The structured ambiguity exception also exposes the candidate list so a future voice/visual UI can render selectable folder cards instead of guessing.

## V1.1 security and reliability
- Blocks UNC/device paths and executable/script files unless explicitly approved at L3.
- Restricts Ollama to localhost, cloud endpoints to HTTPS, blocks redirects, validates models, logs usage, and enforces the configured monthly budget.
- Seeds privacy blocklist entries for banking, UPI, password managers, and private browsing.
- Uses fail-closed permission classification and hard-block patterns for dangerous system operations.
- Uses closing SQLite connections, writer locking, WAL, constraints, indexes, retention cleanup, and privacy-mode snapshots.
- Uses os.walk with error skipping, excludes generated/dependency folders, and supports cooperative stop checks. File search displays numbered matches with full paths; select a number to open the chosen file in its Windows default app, or 0 to cancel. Executables still require explicit approval.
- Includes UTF-8 console handling, safe DB logging, execution telemetry, and global stop hotkey cleanup.

## Setup (Windows PowerShell)
```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt -r requirements-dev.txt
pytest -v
python agent.py
```

## Example commands
```text
open Notepad
open Chrome
open VS Code
open a folder tanishq
open folder "C:\Users\YourName\Desktop\tanishq"
open https://youtube.com
search files for resume
# Choose a numbered result to open it; enter 0 to cancel.
```

## Notes
- PRIVATE is the default privacy mode.
- No screenshots, UI Automation, visual AI, or automatic cloud fallback exist in V1.1.
- API keys are not stored in source files or SQLite; use Windows Credential Manager via keyring.
- Folder-name lookup searches the user profile and current working directory, skipping system/dependency folders. Duplicate names are never silently auto-selected: choose a numbered path in the terminal or cancel.
