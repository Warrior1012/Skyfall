# M29 — Windows packaging and operational hardening

Status: M29 software implementation and hosted Windows installer acceptance are complete on `integration/v4-release`. This is a per-user Windows development release path, not a signed production release; target-laptop acceptance, licence metadata review and release supply-chain review remain outstanding.

## Runtime and first run

Skyfall V4 targets Windows 11 and Python 3.11. The guided runtime is local-first and defaults to PRIVATE privacy mode. The first-run check is run by the V4 CLI, the persistent M27 Central Host and the installer before activation. The MCP stdio process is only a thin Gateway client and does not create a second V4 session. It checks the Python version, platform, writable per-user data directory, minimum free disk space and existing SQLite integrity. It can query only the loopback Ollama /api/tags endpoint; it never contacts a cloud endpoint.

A missing Ollama service or model is a warning rather than a data-loss or installer failure. Start Ollama locally and install the configured model. The default model is qwen2.5:3b; the usual setup command is ollama pull qwen2.5:3b. The installer does not silently download models or install Ollama.

The default data directory is %LOCALAPPDATA%\Skydive-Lite. Application code and Python runtime are installed separately under %LOCALAPPDATA%\Programs\Skyfall. User databases, logs, workspaces and recovery state are not placed in the application install directory.

## Build a versioned release archive

Run installer/build_release.ps1 on Windows with Python 3.11 available through the py launcher. The script resolves the core runtime dependency set in a temporary virtual environment, checks pip consistency, records exact installed package versions in requirements-lock-win-py311.txt, generates THIRD_PARTY_NOTICES.md from the installed distribution metadata, and creates a ZIP archive under dist.

The lock file pins package versions for that Windows/Python 3.11 build. It is not a hash-locked supply-chain manifest and does not prove that upstream packages are safe. The third-party inventory reports the licence metadata published by each distribution. Entries marked UNKNOWN require manual upstream licence and notice review before redistribution. Do not treat generated metadata as legal clearance.

## Install and upgrade

Extract the versioned ZIP archive to a temporary directory. Open PowerShell in the extracted root and run installer/install.ps1. When script execution is restricted, enable execution only for that PowerShell process, not machine-wide.

The installer:
- checks for active Skyfall CLI or Host processes and refuses to replace files while they are running;
- creates a new per-version Python 3.11 virtual environment;
- installs the generated lock file when present, otherwise warns and uses requirements.txt;
- runs pip check, local first-run checks without contacting Ollama, and import smoke tests before switching the app directory;
- stages the new app beside the existing app, keeps a rollback copy, and restores the prior app if the directory switch fails;
- preserves %LOCALAPPDATA%\Skydive-Lite and does not download Ollama models.

The upgrade path backs up an existing SQLite database using SQLite's online backup API before Database/StateStore constructors can apply migrations. The backup is integrity-checked with PRAGMA quick_check, promoted from a temporary file and retained in a rolling set of up to five backups. If the backup cannot be created and verified, the V4 session refuses to start the migration path. This protects against common interrupted-upgrade failures; it is not a substitute for a separate user backup.

## Uninstall

Run installer/uninstall.ps1. By default it removes only application files, versioned Python runtimes and the Start Menu shortcut. It deliberately preserves %LOCALAPPDATA%\Skydive-Lite, including databases, logs, workspaces and recovery evidence.

Permanent data removal is a separate opt-in operation: pass -RemoveUserData and type DELETE SKYFALL DATA when prompted. Do not use that option unless the user explicitly intends to discard all local data. Ollama and downloaded model files are not managed by the Skyfall uninstaller.

## Configuration and credentials

Runtime configuration is supplied by environment variables and validated when loaded. Privacy mode must be PRIVATE, FREE_CLOUD_OPT_IN or PAID_BYOK. The Ollama endpoint must be plain HTTP on localhost, 127.0.0.1 or ::1; remote Ollama endpoints are rejected. The cloud base URL must use HTTPS and cannot embed credentials or query-string tokens. The configured monthly API budget cannot exceed USD 1.00.

Provider credentials use the existing Skydive-Lite service namespace, but are now accessed through a helper that accepts only the Windows Credential Manager backend. If another keyring backend is active, Skyfall refuses to read or write provider secrets rather than silently using a plaintext fallback. Python environment variables may still be visible to other processes or diagnostic tools running as the same user; avoid putting long-lived secrets in shell history or shared machine configuration.

Manage saved credentials using the hidden-input utility: `python -m release_tools.manage_credentials store --account free_cloud_api_key` or `paid_byok_api_key`. The key is entered with terminal echo disabled and confirmation; it is never accepted as a command-line argument. Delete a stored key with the matching `delete` subcommand and its typed confirmation.

## Logs and recovery

The rotating UTF-8 log is stored under %LOCALAPPDATA%\Skydive-Lite\logs. Default rotation is 2 MiB per file with five backups. A redaction filter masks common password, API-key, bearer-token, authorization-header and URL query-token patterns before records are written. Redaction is best effort; do not log screenshots, OCR output, task content, typed values or secrets.

A per-user SID-derived mutex prevents a second Central Host from owning the same user session; Windows releases the mutex when its owner exits or crashes. Start the persistent Host separately with `python -m orchestrator.central_host_process` before starting the MCP Gateway. The installed `Skyfall-MCP.ps1` launcher starts only the official Gateway and deliberately fails closed if the Host pipe is unavailable; it never creates an in-process fallback Host. Stop the Host with `python -m orchestrator.central_host_process --shutdown`. Host shutdown closes the owned V4 session and clears its SessionVault buffers. Startup recovery marks interrupted work for inspection; non-idempotent actions whose result cannot be proven are classified outcome_unknown and are not automatically replayed. M27's persistent Central Host and Named Pipe transport are included in the consolidated integration branch. The Host is a separately supervised process in this development release; automatic Windows service/task registration is not included.

## Release limitations

- The current deliverable is a per-user PowerShell installer and a ZIP release archive, not a signed MSI/MSIX package. The Central Host must currently be started and supervised explicitly by the user or deployment wrapper.
- The dependency lock records versions but not hashes; release publication should use a reviewed build environment and trusted package sources.
- Third-party licence metadata needs manual review when the generator reports UNKNOWN.
- The Windows CI installer smoke test runs a clean install, injects a failure after the application directory swap and verifies the previous app is restored, then completes an in-place upgrade and default uninstall with a disposable user-data marker. A target-laptop acceptance run is still outstanding.
- Application compatibility is workflow-specific. Consult SUPPORTED_APPS.md; no universal UI automation compatibility is implied.
- Hosted CI does not prove target-laptop GPU, microphone, multi-monitor, DPI, UIA or application acceptance.
