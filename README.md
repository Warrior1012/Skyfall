# Skydive-Lite V1.1 (Hardened Safe Core)

Windows-first, local-first safe-core scaffold implementing the frozen v1.0 blueprint and all V1 QA blocker fixes (B-01 through B-16).

## What Changed in V1.1
- **B-01 (`tools.open_path`)**: Blocks UNC/device paths before filesystem access (prevents SMB/NTLM leak), checks `is_dir()` / `is_file()` when specified, and blocks executable/script extensions (`.exe`, `.bat`, `.ps1`, `.vbs`, `.lnk`, `.reg`, etc., including trailing-dot/ADS bypasses) unless explicitly approved at `L3_EXPLICIT`.
- **B-02 (`llm_provider.ollama_generate`)**: Restricts Ollama base URL strictly to `localhost`, `127.0.0.1`, or `::1` and refuses HTTP redirects.
- **B-03 (`llm_provider.cloud_chat`)**: Enforces `https://`, blocks redirects and empty model IDs, logs `llm_calls` (tokens, cached tokens, cost, latency, HTTP status, `rate_limit_type`, `payload_cropped`), parses HTTP `429`/`Retry-After` and malformed JSON safely, and enforces `monthly_budget_usd` in `PAID_BYOK`.
- **B-04 (`db.py` + `safety.py`)**: Seeds built-in banking/UPI/password-manager/incognito blocklist entries (`process_name`, `title_contains`, `url_domain`), normalizes Windows paths via `ntpath.basename()`, and fails closed on empty window context.
- **B-05 (`safety.classify_permission`)**: Fail-closed (`L1_AUTO` explicit allow-list only; unknown actions default to `L2_CONFIRM`) + regex `NEVER_REGEXES` catching `format c:`, `diskpart`, `Set-MpPreference`, `sc stop WinDefend`, `rd /s`, and underscore/hyphen variants.
- **B-06 (`db.py`)**: Closes every SQLite connection with `contextlib.closing`, adds writer `threading.Lock`, `PRAGMA synchronous=NORMAL`, `CHECK` constraints, indexes, `privacy_mode_snapshot`, `save_history` redaction option, `retention_days` auto-cleanup, and automatic V1->V2 migration.
- **B-07 (`tools.search_files`)**: Uses `os.walk(..., onerror=..., followlinks=False)` so Windows `Documents` junctions do not abort scans; skips `.git`, `node_modules`, `.venv`, `__pycache__`; supports cooperative `stop_check`.
- **B-08 (`agent.py`)**: Reconfigures `stdout`/`stderr`/`stdin` to UTF-8 (`errors="replace"`) for Hindi/Unicode paths.
- **B-09 (`agent.py`)**: Safe DB error handling wrapper, honest `verification_status` and `execution_layer` telemetry (`WIN_API` / `PYTHON_SCRIPT`), failed/blocked steps logged into `task_steps`, no raw file paths stored in `details_json`.
- **B-10 (`safety.StopController`)**: Wires `esc` double-tap hook and `cleanup()`, and stores exact `hotkey_error` instead of swallowing failures silently.
- **B-12 / B-14 / B-16**: Strips quotes/trailing punctuation in `router.py`; casefolds URL schemes + validates `urlparse` netloc in `tools.open_url`; resolves System32/`shutil.which` paths in `tools.open_app`; handles empty `LOCALAPPDATA` and whitespace in `config.py`; rejects whitespace-only cloud payloads and logs denials in `safety.authorize_cloud`.

## Setup (Windows PowerShell)
```powershell
cd Skydive-Lite-V1.1
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt -r requirements-dev.txt
pytest -v
python agent.py
```

## Notes
- `PRIVATE` mode is the default on every fresh install.
- No screenshots, UI Automation, visual AI, or automatic cloud fallback exist in V1.1.
- Never store API keys in source files, SQLite, or logs; use `LLMProvider.store_api_key(...)` (Windows Credential Manager via `keyring`).
