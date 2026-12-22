from contextlib import closing
import io
import json
import sqlite3
import sys
import urllib.error
from pathlib import Path
from unittest.mock import patch
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import AppConfig, load_config
from db import Database
from llm_provider import LLMProvider, ProviderError, _NoRedirectHandler
from router import route_instruction
from safety import (
    PermissionLevel,
    SafetyError,
    SafetyGate,
    StopController,
    has_executable_extension,
)
import tools


@pytest.fixture
def tmp_db(tmp_path):
    return Database(tmp_path / "test_skydive.db")


class _FakeHTTPResponse:
    def __init__(self, payload: str, status: int = 200):
        self._payload = payload.encode("utf-8")
        self.status = status

    def read(self, size=-1):
        if size is None or size < 0:
            chunk, self._payload = self._payload, b""
            return chunk
        chunk, self._payload = self._payload[:size], self._payload[size:]
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


# --- B-01: open_path security ---
@pytest.mark.parametrize("filename", [
    "danger.bat", "evil.ps1", "run.exe", "setup.msi",
    "link.lnk", "trick.bat.", "trick.cmd ", "ads.ps1:zone",
])
def test_B01_open_path_blocks_executables(tmp_path, filename):
    assert has_executable_extension(filename) is True
    with patch("os.startfile", create=True) as mock_start:
        with pytest.raises(SafetyError) as exc:
            tools.open_path(str(tmp_path / filename))
        assert exc.value.code == "E_SAFE_03"
        mock_start.assert_not_called()


def test_B01_open_path_blocks_unc_before_fs_access():
    with patch.object(Path, "exists") as mock_exists, \
         patch("os.startfile", create=True) as mock_start:
        with pytest.raises(SafetyError) as exc:
            tools.open_path(r"\\attacker.local\share\file.txt")
        assert exc.value.code == "E_SEC_03"
        mock_exists.assert_not_called()
        mock_start.assert_not_called()


def test_B01_open_path_verifies_folder_vs_file(tmp_path):
    f = tmp_path / "hello.txt"
    f.write_text("hi", encoding="utf-8")
    with patch("os.startfile", create=True) as mock_start:
        with pytest.raises(tools.ToolError):
            tools.open_path(str(f), expected_kind="folder")
        with pytest.raises(tools.ToolError):
            tools.open_path(str(tmp_path), expected_kind="file")
        mock_start.assert_not_called()


# --- B-02 & B-03: LLM provider privacy, HTTPS, redirects, budget, logging, 429, malformed JSON ---
def test_private_mode_blocks_cloud_chat(tmp_db):
    gate = SafetyGate(tmp_db, "PRIVATE")
    cfg = AppConfig(privacy_mode="PRIVATE", cloud_model="test-model")
    provider = LLMProvider(cfg, gate, db=tmp_db)
    with pytest.raises(SafetyError) as exc:
        provider.cloud_chat(
            [{"role": "user", "content": "hi"}],
            payload_cropped=True,
            contains_sensitive=False,
            user_consented=True,
        )
    assert exc.value.code == "E_PRIV_01"


@pytest.mark.parametrize("bad_url", [
    "https://evil.example.com",
    "http://192.168.1.5:11434",
    "http://user:pass@localhost:11434",
    "file:///etc/passwd",
])
def test_B02_ollama_rejects_non_localhost_urls(tmp_db, bad_url):
    gate = SafetyGate(tmp_db, "PRIVATE")
    cfg = AppConfig(privacy_mode="PRIVATE", ollama_base_url=bad_url)
    provider = LLMProvider(cfg, gate, db=tmp_db)
    with patch.object(provider, "_open_no_redirect") as mock_open:
        with pytest.raises(SafetyError) as exc:
            provider.ollama_generate("secret local prompt")
        assert exc.value.code == "E_PRIV_01"
        mock_open.assert_not_called()


def test_B02_ollama_accepts_localhost_and_logs(tmp_db):
    gate = SafetyGate(tmp_db, "PRIVATE")
    cfg = AppConfig(privacy_mode="PRIVATE", ollama_base_url="http://127.0.0.1:11434", ollama_model="qwen2.5:3b")
    provider = LLMProvider(cfg, gate, db=tmp_db)
    fake_body = json.dumps({"response": "ok", "prompt_eval_count": 12, "eval_count": 4})
    with patch.object(provider, "_open_no_redirect", return_value=_FakeHTTPResponse(fake_body)):
        assert provider.ollama_generate("hello") == "ok"
    with closing(tmp_db.connect()) as con:
        row = con.execute("SELECT provider, input_tokens, output_tokens, cost_usd FROM llm_calls").fetchone()
    assert dict(row) == {"provider": "ollama", "input_tokens": 12, "output_tokens": 4, "cost_usd": 0.0}


def test_B02_redirect_handler_blocks_redirect():
    handler = _NoRedirectHandler()
    with pytest.raises(SafetyError) as exc:
        handler.redirect_request(None, None, 302, "Found", {}, "http://evil.example.com")
    assert exc.value.code == "E_PRIV_01"


def test_B03_cloud_rejects_http_and_empty_model(tmp_db):
    gate = SafetyGate(tmp_db, "FREE_CLOUD_OPT_IN")
    cfg_http = AppConfig(
        privacy_mode="FREE_CLOUD_OPT_IN",
        cloud_base_url="http://insecure.example.com/v1",
        cloud_model="dummy-model",
    )
    with patch.object(LLMProvider, "_credential", return_value="fake-key"):
        with pytest.raises(SafetyError) as exc:
            LLMProvider(cfg_http, gate, db=tmp_db).cloud_chat(
                [{"role": "user", "content": "hi"}],
                payload_cropped=True, contains_sensitive=False, user_consented=True,
            )
        assert exc.value.code == "E_PRIV_01"

        cfg_nomodel = AppConfig(
            privacy_mode="FREE_CLOUD_OPT_IN",
            cloud_base_url="https://api.groq.com/openai/v1",
            cloud_model="",
        )
        with pytest.raises(ProviderError) as exc2:
            LLMProvider(cfg_nomodel, gate, db=tmp_db).cloud_chat(
                [{"role": "user", "content": "hi"}],
                payload_cropped=True, contains_sensitive=False, user_consented=True,
            )
        assert exc2.value.code == "E_API_02"


def test_B03_cloud_handles_429_malformed_json_and_budget(tmp_db):
    gate = SafetyGate(tmp_db, "FREE_CLOUD_OPT_IN")
    cfg = AppConfig(
        privacy_mode="FREE_CLOUD_OPT_IN",
        cloud_base_url="https://api.groq.com/openai/v1",
        cloud_model="qwen/qwen3.8-27b",
    )
    provider = LLMProvider(cfg, gate, db=tmp_db)
    err_429 = urllib.error.HTTPError(
        url="https://api.groq.com/openai/v1/chat/completions",
        code=429,
        msg="Too Many Requests",
        hdrs={"Retry-After": "12", "x-ratelimit-remaining-requests": "0"},
        fp=io.BytesIO(b"secret body"),
    )
    with patch.object(provider, "_credential", return_value="fake-key"):
        with patch.object(provider, "_open_no_redirect", side_effect=err_429):
            with pytest.raises(ProviderError) as exc:
                provider.cloud_chat(
                    [{"role": "user", "content": "hi"}],
                    payload_cropped=True, contains_sensitive=False, user_consented=True,
                )
            assert exc.value.code == "E_API_01"
            assert exc.value.retry_after == "12"
            assert "secret body" not in str(exc.value)

        with patch.object(provider, "_open_no_redirect", return_value=_FakeHTTPResponse("{not-json")):
            with pytest.raises(ProviderError) as exc2:
                provider.cloud_chat(
                    [{"role": "user", "content": "hi"}],
                    payload_cropped=True, contains_sensitive=False, user_consented=True,
                )
            assert exc2.value.code == "E_API_03"

    tmp_db.log_llm_call(provider="gemini", model="m", privacy_mode="PAID_BYOK", cost_usd=1.05)
    paid_gate = SafetyGate(tmp_db, "PAID_BYOK")
    paid_cfg = AppConfig(privacy_mode="PAID_BYOK", cloud_model="gemini-3.5-flash-lite", monthly_budget_usd=1.00)
    paid_provider = LLMProvider(paid_cfg, paid_gate, db=tmp_db)
    with patch.object(paid_provider, "_credential", return_value="fake-key"):
        with pytest.raises(SafetyError) as exc3:
            paid_provider.cloud_chat(
                [{"role": "user", "content": "hi"}],
                payload_cropped=True, contains_sensitive=False, user_consented=True,
            )
        assert exc3.value.code == "E_API_04"


# --- B-04: Blocklist defaults, path normalization, url_domain, unknown context ---
def test_B04_fresh_db_has_default_blocklist(tmp_db):
    entries = tmp_db.get_blocklist()
    assert len(entries) >= 20
    types = {e["match_type"] for e in entries}
    assert {"process_name", "title_contains", "url_domain"}.issubset(types)


def test_B04_blocklist_normalizes_process_and_matches_url_and_empty_context(tmp_db):
    gate = SafetyGate(tmp_db, "PRIVATE")
    with pytest.raises(SafetyError) as exc1:
        gate.assert_capture_allowed("Passwords", r"C:\Program Files\KeePassXC\KeePassXC.exe")
    assert exc1.value.code == "E_PRIV_02"

    with pytest.raises(SafetyError) as exc2:
        gate.assert_capture_allowed("Chrome", "chrome.exe", url="https://netbanking.hdfcbank.com/login")
    assert exc2.value.code == "E_PRIV_02"

    with pytest.raises(SafetyError) as exc3:
        gate.assert_capture_allowed("", "", "")
    assert exc3.value.code == "E_PRIV_02"

    gate.assert_capture_allowed("Untitled - Notepad", r"C:\Windows\System32\notepad.exe")


# --- B-05 & B-16: Fail-closed permissions, NEVER regexes, whitespace payload ---
@pytest.mark.parametrize("bad_instruction", [
    "format c:",
    "diskpart",
    "disable_defender.ps1",
    "disable-defender",
    "Set-MpPreference -DisableRealtimeMonitoring $true",
    "sc stop WinDefend",
    r"rd /s /q C:\Windows\System32",
])
def test_B05_never_patterns_catch_bypasses(tmp_db, bad_instruction):
    gate = SafetyGate(tmp_db, "PRIVATE")
    assert gate.classify_permission("open_path", bad_instruction) == PermissionLevel.L4_NEVER


def test_B05_unknown_action_fails_closed_and_exe_needs_L3(tmp_db):
    gate = SafetyGate(tmp_db, "PRIVATE")
    assert gate.classify_permission("delete_all_files", "wipe stuff") == PermissionLevel.L2_CONFIRM
    assert gate.classify_permission("open_path", "open file danger.bat", target="danger.bat") == PermissionLevel.L3_EXPLICIT
    assert gate.classify_permission("open_app", "open Notepad") == PermissionLevel.L2_CONFIRM


def test_B16_whitespace_payload_rejected_and_logged(tmp_db):
    gate = SafetyGate(tmp_db, "FREE_CLOUD_OPT_IN")
    with pytest.raises(SafetyError) as exc:
        gate.authorize_cloud("   ", payload_cropped=True, contains_sensitive=False, user_consented=True)
    assert exc.value.code == "E_PRIV_05"
    with closing(tmp_db.connect()) as con:
        count = con.execute("SELECT COUNT(*) FROM security_events WHERE event_code='E_PRIV_05'").fetchone()[0]
    assert count == 1


# --- B-06: DB connection closing, WAL, redaction, checks, and V1->V2 migration ---
def test_B06_db_closes_connections_and_enforces_checks(tmp_db):
    for _ in range(200):
        assert len(tmp_db.get_blocklist()) > 0

    tmp_db.create_task("t1", "secret prompt", privacy_mode="PRIVATE", save_history=False)
    with closing(tmp_db.connect()) as con:
        row = con.execute("SELECT instruction, privacy_mode_snapshot FROM tasks WHERE task_id='t1'").fetchone()
    assert row["instruction"] == "[redacted]"
    assert row["privacy_mode_snapshot"] == "PRIVATE"

    with pytest.raises(sqlite3.IntegrityError):
        tmp_db.log_step("t1", 1, "bad", "INVALID_LAYER", "L1_AUTO", "passed")


def test_B06_migrates_existing_v1_database(tmp_path):
    db_file = tmp_path / "legacy_v1.db"
    with closing(sqlite3.connect(db_file)) as con:
        con.executescript("""
            CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
            INSERT INTO schema_migrations VALUES (1, '2026-12-01T00:00:00+00:00');
            CREATE TABLE settings (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE privacy_blocklist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_type TEXT NOT NULL CHECK(match_type IN ('title_contains','process_name')),
                pattern TEXT NOT NULL COLLATE NOCASE UNIQUE,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            INSERT INTO privacy_blocklist(match_type, pattern, enabled, created_at)
                VALUES ('title_contains', 'custombank', 1, '2026-12-01T00:00:00+00:00');
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY, instruction TEXT NOT NULL, status TEXT NOT NULL,
                checkpoint_json TEXT NOT NULL DEFAULT '{}', last_error_code TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE task_steps (
                step_id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                step_number INTEGER NOT NULL, action_name TEXT NOT NULL,
                execution_layer TEXT NOT NULL, permission_level TEXT NOT NULL,
                verification_status TEXT NOT NULL, undo_meta_json TEXT NOT NULL DEFAULT '{}',
                details_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
                UNIQUE(task_id, step_number)
            );
            CREATE TABLE llm_calls (
                call_id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,
                provider TEXT NOT NULL, model TEXT NOT NULL,
                input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL,
                rate_limit_type TEXT, payload_cropped INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE artifacts (
                artifact_id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,
                file_path TEXT NOT NULL, sha256 TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE TABLE security_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,
                event_code TEXT NOT NULL, severity TEXT NOT NULL,
                sanitized_message TEXT NOT NULL, created_at TEXT NOT NULL
            );
        """)
        con.commit()

    upgraded = Database(db_file)
    patterns = {e["pattern"].casefold() for e in upgraded.get_blocklist()}
    assert "custombank" in patterns
    assert "keepassxc.exe" in patterns
    upgraded.create_task("t2", "open Notepad", privacy_mode="PRIVATE")
    upgraded.log_step("t2", 1, "open_app", "WIN_API", "L1_AUTO", "not_checked", status="ok")
    upgraded.log_llm_call(provider="ollama", model="qwen2.5:3b", privacy_mode="PRIVATE", cost_usd=0.0)


# --- B-07: search_files skips bad folders & obeys stop_check ---
def test_B07_search_files_survives_permission_error_and_stops(tmp_path):
    good = tmp_path / "z_resume.txt"
    good.write_text("ok", encoding="utf-8")
    skipped_dir = tmp_path / "node_modules"
    skipped_dir.mkdir()
    (skipped_dir / "resume_ignore.txt").write_text("skip", encoding="utf-8")

    results = tools.search_files("resume", roots=[tmp_path])
    assert str(good) in results
    assert not any("node_modules" in r for r in results)

    def _boom():
        raise SafetyError("E_SEC_02", "cancelled")

    with pytest.raises(SafetyError) as exc:
        tools.search_files("resume", roots=[tmp_path], stop_check=_boom)
    assert exc.value.code == "E_SEC_02"


def test_B07_search_files_returns_files_not_matching_directories(tmp_path):
    (tmp_path / "resume-folder").mkdir()
    (tmp_path / "resume.pdf").write_text("pdf", encoding="utf-8")
    (tmp_path / "notes_resume.txt").write_text("txt", encoding="utf-8")

    results = tools.search_files("resume", roots=[tmp_path])

    assert str(tmp_path / "resume.pdf") in results
    assert str(tmp_path / "notes_resume.txt") in results
    assert str(tmp_path / "resume-folder") not in results


# --- B-10: StopController escape tap & cleanup ---
def test_B10_stop_controller_double_tap_and_cleanup():
    stop = StopController()
    assert stop.handle_escape_tap(window_seconds=1.0) is False
    assert stop.is_stopped() is False
    assert stop.handle_escape_tap(window_seconds=1.0) is True
    assert stop.is_stopped() is True
    stop.reset()
    assert stop.is_stopped() is False
    stop.cleanup()


# --- B-12 & B-14: router quotes, casefolded URL, open_app resolution, config ---
def test_B12_router_and_open_url():
    route_folder = route_instruction('open folder "C:\\SkydiveTest\\My Folder"')
    assert route_folder == {
        "action": "open_path",
        "args": {"target": r"C:\SkydiveTest\My Folder", "expected_kind": "folder"},
    }
    route_url = route_instruction("open HTTPS://example.com.")
    assert route_url == {"action": "open_url", "args": {"target": "HTTPS://example.com"}}
    with patch("webbrowser.open") as mock_browser:
        tools.open_url(route_url["args"]["target"])
        mock_browser.assert_called_once_with("HTTPS://example.com", new=2)

    with pytest.raises(tools.ToolError):
        tools.open_url("https://user:pass@example.com")


def test_B14_open_app_and_config_env(monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", "")
    monkeypatch.setenv("SKYDIVE_PRIVACY_MODE", "  private  ")
    cfg = load_config()
    assert cfg.privacy_mode == "PRIVATE"

    with patch.object(tools, "_resolve_system_app", return_value=r"C:\Windows\System32\notepad.exe"), \
         patch("os.startfile", create=True) as mock_start:
        tools.open_app("notepad")
        mock_start.assert_called_once_with(r"C:\Windows\System32\notepad.exe")


# --- V1.1.1: broader safe app discovery and folder-name resolution ---
@pytest.mark.parametrize("command", [
    "open a folder tanishq",
    "open the folder tanishq",
    "open folder named tanishq",
    "show a folder called tanishq",
])
def test_v111_router_understands_folder_phrasing(command):
    route = route_instruction(command)
    assert route == {
        "action": "open_path",
        "args": {"target": "tanishq", "expected_kind": "folder"},
    }


def test_v111_chrome_is_resolved_without_generic_allowlist():
    with patch.object(
        tools, "_resolve_app_executable",
        return_value=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    ):
        with patch("os.startfile", create=True) as mock_start:
            result = tools.open_app("Chrome")
    assert result == "Opened chrome."
    mock_start.assert_called_once_with(r"C:\Program Files\Google\Chrome\Application\chrome.exe")


def test_v111_unknown_app_is_not_launched_from_a_start_menu_shortcut():
    shortcut = r"C:\Users\tester\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Example Editor.lnk"
    with patch.object(tools, "_find_start_menu_shortcut", return_value=shortcut):
        with patch("os.startfile", create=True) as mock_start:
            with pytest.raises(SafetyError) as exc:
                tools.open_app("Example Editor")
    assert exc.value.code == "E_SAFE_04"
    mock_start.assert_not_called()


@pytest.mark.parametrize("name", [
    "cmd", "command prompt", "powershell", "windows powershell", "powershell 7",
    "pwsh", "windows terminal", "regedit", "diskpart", "wscript",
])
def test_v111_restricted_system_apps_remain_blocked(name):
    with patch("os.startfile", create=True) as mock_start:
        with pytest.raises(SafetyError) as exc:
            tools.open_app(name)
    assert exc.value.code == "E_SAFE_04"
    mock_start.assert_not_called()


def test_v111_open_folder_by_unique_name(tmp_path):
    folder = tmp_path / "tanishq"
    folder.mkdir()
    with patch("os.startfile", create=True) as mock_start:
        result = tools.open_path("tanishq", expected_kind="folder", search_roots=[tmp_path])
    assert result == f"Opened: {folder.resolve()}"
    mock_start.assert_called_once_with(str(folder.resolve()))


def test_v111_open_folder_name_exposes_numbered_ambiguity_choices(tmp_path):
    first = tmp_path / "Desktop" / "tanishq"
    second = tmp_path / "Documents" / "tanishq"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    with patch("os.startfile", create=True) as mock_start:
        with pytest.raises(tools.AmbiguousPathError) as exc:
            tools.open_path(
                "tanishq", expected_kind="folder",
                search_roots=[tmp_path / "Desktop", tmp_path / "Documents"],
            )
    assert exc.value.matches == (str(first), str(second))
    assert "[1]" in str(exc.value) and "[2]" in str(exc.value)
    mock_start.assert_not_called()


def test_v111_downloads_duplicates_are_not_silently_auto_selected(tmp_path, monkeypatch):
    user_root = tmp_path / "user"
    preferred = user_root / "Downloads"
    secondary = tmp_path / "other" / "Downloads"
    preferred.mkdir(parents=True)
    secondary.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: user_root))
    with patch("os.startfile", create=True) as mock_start:
        with pytest.raises(tools.AmbiguousPathError) as exc:
            tools.open_path(
                "Downloads", expected_kind="folder",
                search_roots=[user_root, tmp_path / "other"],
            )
    assert exc.value.matches == (str(preferred), str(secondary))
    mock_start.assert_not_called()


def test_cli_folder_selector_accepts_number_and_cancel():
    from agent import _prompt_path_choice
    paths = [r"C:\\Users\\tester\\Downloads", r"D:\\Backup\\Downloads"]
    with patch("builtins.input", return_value="2"):
        assert _prompt_path_choice(paths) == paths[1]
    with patch("builtins.input", return_value="0"):
        assert _prompt_path_choice(paths) is None


def test_cli_folder_selector_reprompts_on_invalid_choice():
    from agent import _prompt_path_choice
    paths = [r"C:\\one\\Projects", r"C:\\two\\Projects"]
    with patch("builtins.input", side_effect=["9", "abc", "1"]):
        assert _prompt_path_choice(paths) == paths[0]


def test_file_selector_accepts_number_and_cancel():
    from agent import _prompt_file_choice
    paths = [
        r"C:\\Users\\tester\\Resume.pdf",
        r"C:\\Users\\tester\\Resume.docx",
    ]
    with patch("builtins.input", return_value="2"):
        assert _prompt_file_choice(paths) == paths[1]
    with patch("builtins.input", return_value="0"):
        assert _prompt_file_choice(paths) is None


def test_file_selector_reprompts_on_invalid_choice():
    from agent import _prompt_file_choice
    paths = [r"C:\\one\\a.txt", r"C:\\two\\b.xlsx"]
    with patch("builtins.input", side_effect=["7", "wrong", "1"]):
        assert _prompt_file_choice(paths) == paths[0]


def test_v111_folder_name_search_obeys_stop_signal(tmp_path):
    def stop_now():
        raise SafetyError("E_SEC_02", "cancelled")

    with patch("os.startfile", create=True) as mock_start:
        with pytest.raises(SafetyError) as exc:
            tools.open_path(
                "missing-folder", expected_kind="folder",
                search_roots=[tmp_path], stop_check=stop_now,
            )
    assert exc.value.code == "E_SEC_02"
    mock_start.assert_not_called()


def test_v111_duplicate_nonstandard_folder_name_stays_ambiguous(tmp_path):
    first = tmp_path / "one" / "Projects"
    second = tmp_path / "two" / "Projects"
    first.mkdir(parents=True)
    second.mkdir(parents=True)

    with patch.object(Path, "home", return_value=tmp_path / "user"):
        with patch("os.startfile", create=True) as mock_start:
            with pytest.raises(tools.ToolError, match="More than one folder"):
                tools.open_path(
                    "Projects", expected_kind="folder",
                    search_roots=[tmp_path / "one", tmp_path / "two"],
                )
    mock_start.assert_not_called()



def test_B04_upi_title_match_uses_word_boundaries(tmp_db):
    gate = SafetyGate(tmp_db, "PRIVATE")

    # These words contain the substring "upi" but are not UPI-related titles.
    gate.assert_capture_allowed("Jupiter notebook - browser", "chrome.exe")
    gate.assert_capture_allowed("Stupid movie review - browser", "chrome.exe")

    # A standalone UPI word remains a privacy-blocked title.
    for title in ("UPI payment", "My UPI app - Dashboard", "Pay with UPI"):
        with pytest.raises(SafetyError) as exc:
            gate.assert_capture_allowed(title, "chrome.exe")
        assert exc.value.code == "E_PRIV_02"


def test_cloud_endpoint_must_match_the_selected_provider_host(tmp_db):
    gate = SafetyGate(tmp_db, "FREE_CLOUD_OPT_IN")
    cfg = AppConfig(
        privacy_mode="FREE_CLOUD_OPT_IN",
        cloud_base_url="https://evil.example.com/openai/v1",
        cloud_model="model",
        cloud_provider="groq",
    )
    provider = LLMProvider(cfg, gate, db=tmp_db)
    with patch.object(provider, "_credential", return_value="fake-key"):
        with pytest.raises(SafetyError, match="allow-listed"):
            provider.cloud_chat(
                [{"role": "user", "content": "hello"}],
                payload_cropped=True, contains_sensitive=False, user_consented=True,
            )


def test_cloud_payload_sensitive_scan_cannot_be_overridden_by_false_flag(tmp_db):
    gate = SafetyGate(tmp_db, "FREE_CLOUD_OPT_IN")
    cfg = AppConfig(privacy_mode="FREE_CLOUD_OPT_IN", cloud_model="model")
    provider = LLMProvider(cfg, gate, db=tmp_db)
    with patch.object(provider, "_credential", return_value="fake-key"):
        with pytest.raises(SafetyError):
            provider.cloud_chat(
                [{"role": "user", "content": "My OTP is 123456"}],
                payload_cropped=True, contains_sensitive=False, user_consented=True,
            )


def test_ollama_request_is_bounded_and_unloads_after_generation(tmp_db):
    gate = SafetyGate(tmp_db, "PRIVATE")
    cfg = AppConfig(privacy_mode="PRIVATE", ollama_base_url="http://127.0.0.1:11434", ollama_model="local")
    provider = LLMProvider(cfg, gate, db=tmp_db)
    observed = {}
    def fake_open(req):
        observed.update(json.loads(req.data.decode("utf-8")))
        return _FakeHTTPResponse(json.dumps({"response": "ok"}))
    with patch.object(provider, "_open_no_redirect", side_effect=fake_open):
        assert provider.ollama_generate("hello") == "ok"
    assert observed["keep_alive"] == 0
    assert observed["options"]["num_ctx"] == 4096
    assert observed["options"]["num_predict"] == 512


def test_paid_spend_reservation_is_atomic_and_conservative(tmp_db):
    one = tmp_db.reserve_llm_call(
        provider="groq", model="test", budget_usd=1.0, reserve_cost_usd=0.7,
        estimated_input_tokens=20, reserve_output_tokens=100,
    )
    with pytest.raises(ValueError, match="exceeded"):
        tmp_db.reserve_llm_call(
            provider="groq", model="test", budget_usd=1.0, reserve_cost_usd=0.4,
            estimated_input_tokens=20, reserve_output_tokens=100,
        )
    tmp_db.finalize_reserved_llm_call(
        one, input_tokens=10, cached_tokens=0, output_tokens=20,
        cost_usd=0.03, latency_ms=10, http_status=200,
    )
    assert tmp_db.get_monthly_spend_usd() == pytest.approx(0.03)


def test_paid_cloud_requires_pricing_and_durable_budget_tracking(tmp_db):
    gate = SafetyGate(tmp_db, "PAID_BYOK")
    cfg = AppConfig(privacy_mode="PAID_BYOK", cloud_model="paid-model", monthly_budget_usd=2.0)
    provider = LLMProvider(cfg, gate, db=tmp_db)
    with patch.object(provider, "_credential", return_value="fake-key"):
        with pytest.raises(SafetyError, match="non-zero"):
            provider.cloud_chat(
                [{"role": "user", "content": "hello"}],
                payload_cropped=True, contains_sensitive=False, user_consented=True,
            )


def test_B17_block_all_privacy_rule_blocks_matching_actions(tmp_db):
    gate = SafetyGate(tmp_db, "PRIVATE")
    tmp_db.add_blocklist_entry("title_contains", "medical portal", action="BLOCK_ALL")
    with pytest.raises(SafetyError, match="all-actions"):
        gate.authorize_action(
            "click_control", instruction="click the Save control in Medical Portal",
            confirmation="YES", target="Save",
        )


def test_B18_block_all_domain_and_process_rules_are_enforced(tmp_db):
    gate = SafetyGate(tmp_db, "PRIVATE")
    tmp_db.add_blocklist_entry("url_domain", "private.example", action="BLOCK_ALL")
    tmp_db.add_blocklist_entry("process_name", "securebrowser.exe", action="BLOCK_ALL")
    with pytest.raises(SafetyError):
        gate.authorize_action("open_url", instruction="open https://private.example/account", confirmation="YES")
    with pytest.raises(SafetyError):
        gate.authorize_action("click_control", instruction="click Save in securebrowser.exe", confirmation="YES")


def test_save_history_false_redacts_all_task_write_paths(tmp_db):
    tmp_db.create_task("private-task", "open my bank portal", save_history=False)
    tmp_db.update_task(
        "private-task", "running",
        checkpoint={"window_title": "Bank account", "url": "https://bank.example/account", "path": "C:/secret.txt"},
    )
    tmp_db.log_step(
        "private-task", 1, "click_ocr_text", "UIA", "L3_EXPLICIT", "not_checked",
        details={"matched_text": "OTP 123456", "window_title": "Bank account", "url": "https://bank.example/account"},
        undo_meta={"path": "C:/Users/test/secret.txt"},
    )
    with closing(tmp_db.connect()) as con:
        task = con.execute(
            "SELECT instruction, checkpoint_json FROM tasks WHERE task_id='private-task'"
        ).fetchone()
        step = con.execute(
            "SELECT details_json, undo_meta_json FROM task_steps WHERE task_id='private-task'"
        ).fetchone()
    assert task["instruction"] == "[redacted]"
    assert json.loads(task["checkpoint_json"]) == {}
    assert json.loads(step["details_json"]) == {}
    assert json.loads(step["undo_meta_json"]) == {}


def test_save_history_true_keeps_non_private_structured_history(tmp_db):
    tmp_db.create_task("history-task", "open notepad", save_history=True)
    tmp_db.update_task("history-task", "completed", checkpoint={"completed_action": "open_app"})
    tmp_db.log_step(
        "history-task", 1, "open_app", "INPUT", "L2_CONFIRM", "passed",
        details={"application": "Notepad"},
    )
    with closing(tmp_db.connect()) as con:
        task = con.execute("SELECT checkpoint_json FROM tasks WHERE task_id='history-task'").fetchone()
        step = con.execute("SELECT details_json FROM task_steps WHERE task_id='history-task'").fetchone()
    assert json.loads(task["checkpoint_json"]) == {"completed_action": "open_app"}
    assert json.loads(step["details_json"]) == {"application": "Notepad"}
