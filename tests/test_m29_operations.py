"""M29 operational hardening, backup, diagnostics and packaging tests."""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
import sys

import pytest

from config import AppConfig, validate_app_config
from orchestrator.first_run import run_first_run_checks, _is_loopback_ollama_url
from orchestrator.logging_setup import configure_logging, redact_sensitive_text
from orchestrator.secure_store import SecureStoreError, set_secret
from orchestrator.upgrade import (
    UpgradeSafetyError,
    backup_sqlite_database,
    verify_sqlite_database,
)


def test_config_accepts_safe_local_defaults_and_one_dollar_budget():
    config = AppConfig()
    assert validate_app_config(config) is config


@pytest.mark.parametrize(
    "url",
    [
        "https://localhost:11434",
        "http://192.168.1.20:11434",
        "http://localhost:11434/api",
        "http://user:password@localhost:11434",
        "http://localhost:11434?token=secret",
    ],
)
def test_config_rejects_non_loopback_or_credential_bearing_ollama_urls(url):
    with pytest.raises(ValueError, match="OLLAMA_BASE_URL"):
        validate_app_config(AppConfig(ollama_base_url=url))


def test_config_rejects_cloud_query_tokens():
    with pytest.raises(ValueError, match="SKYDIVE_CLOUD_BASE_URL"):
        validate_app_config(AppConfig(cloud_base_url="https://api.groq.com/openai/v1?api_key=secret"))


def test_config_rejects_unknown_privacy_mode_and_budget_over_project_limit():
    with pytest.raises(ValueError, match="SKYDIVE_PRIVACY_MODE"):
        validate_app_config(AppConfig(privacy_mode="PUBLIC"))
    with pytest.raises(ValueError, match=r"\$1.00"):
        validate_app_config(AppConfig(monthly_budget_usd=1.01))


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:11434",
        "http://127.0.0.1:11434/",
        "http://[::1]:11434",
    ],
)
def test_first_run_ollama_url_validator_accepts_only_loopback_http(url):
    assert _is_loopback_ollama_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://localhost:11434",
        "http://192.168.1.5:11434",
        "http://localhost:11434/api",
        "http://user:pass@localhost:11434",
    ],
)
def test_first_run_ollama_url_validator_rejects_remote_or_non_root_url(url):
    assert not _is_loopback_ollama_url(url)


def test_first_run_checks_local_storage_and_existing_database_without_network(tmp_path):
    data_dir = tmp_path / "user-data"
    report = run_first_run_checks(
        config=AppConfig(),
        data_dir=data_dir,
        db_path=tmp_path / "not-created.sqlite3",
        check_ollama=False,
        minimum_free_bytes=1,
    )
    assert report.ok
    assert any(item.name == "Storage" and item.status == "PASS" for item in report.checks)
    assert any(item.name == "Database" and item.status == "PASS" for item in report.checks)
    assert data_dir.is_dir()


def test_first_run_detects_corrupt_existing_database(tmp_path):
    database = tmp_path / "broken.sqlite3"
    database.write_bytes(b"not a sqlite database")
    report = run_first_run_checks(
        config=AppConfig(),
        data_dir=tmp_path / "user-data",
        db_path=database,
        check_ollama=False,
        minimum_free_bytes=1,
    )
    assert not report.ok
    assert any(item.name == "Database" and item.status == "FAIL" for item in report.checks)


def test_sqlite_backup_is_verified_and_contains_committed_rows(tmp_path):
    database = tmp_path / "skyfall.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE example (value TEXT NOT NULL)")
        connection.execute("INSERT INTO example(value) VALUES ('preserve-me')")

    backup = backup_sqlite_database(database)
    assert backup is not None and backup.is_file()
    assert verify_sqlite_database(database)
    assert verify_sqlite_database(backup)
    with sqlite3.connect(backup) as connection:
        assert connection.execute("SELECT value FROM example").fetchone() == ("preserve-me",)


def test_sqlite_backup_returns_none_for_fresh_install(tmp_path):
    assert backup_sqlite_database(tmp_path / "new.sqlite3") is None


def test_corrupt_database_is_not_accepted_for_upgrade_or_backup(tmp_path):
    database = tmp_path / "corrupt.sqlite3"
    database.write_bytes(b"broken data")
    with pytest.raises(UpgradeSafetyError):
        verify_sqlite_database(database)
    with pytest.raises(UpgradeSafetyError):
        backup_sqlite_database(database)


def test_secret_redactor_covers_common_tokens_and_url_credentials():
    text = (
        "api_key=sk-test-secret Authorization: Bearer token-secret "
        "GET https://localhost/path?access_token=query-secret"
    )
    result = redact_sensitive_text(text)
    assert "sk-test-secret" not in result
    assert "token-secret" not in result
    assert "query-secret" not in result
    assert result.count("[REDACTED]") >= 3
    opaque_token = "ghp_abcdefghijklmnopqrstuvwxyz1234567890"
    assert opaque_token not in redact_sensitive_text("opaque provider value " + opaque_token)


def test_rotating_file_logger_redacts_and_rotates(tmp_path):
    logger = configure_logging(tmp_path, max_bytes=1024, backup_count=2)
    logger.info("api_key=super-secret")
    logger.info("opaque provider token ghp_abcdefghijklmnopqrstuvwxyz1234567890")
    for index in range(8):
        logger.info("bounded test event %s %s", index, "x" * 700)
    logger.info("api_key=super-secret")
    for handler in logger.handlers:
        handler.flush()

    log_dir = tmp_path / "logs"
    files = list(log_dir.glob("skyfall.log*"))
    assert len(files) >= 2
    content = "\n".join(path.read_text(encoding="utf-8") for path in files)
    assert "super-secret" not in content
    assert "ghp_abcdefghijklmnopqrstuvwxyz1234567890" not in content
    assert "[REDACTED]" in content


def test_windows_credential_store_refuses_non_windows_platform(monkeypatch):
    monkeypatch.setattr("orchestrator.secure_store.sys.platform", "linux")
    with pytest.raises(SecureStoreError, match="only on Windows"):
        set_secret("api-token", "do-not-store")


def test_dependency_inventory_marks_unknown_license_metadata_for_review():
    import importlib.util

    root = Path(__file__).resolve().parents[1]
    script = root / "release_tools" / "generate_dependency_inventory.py"
    spec = importlib.util.spec_from_file_location("skyfall_release_inventory", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    rendered = module.render_inventory(
        [{"name": "sample", "version": "1.2.3", "license": "UNKNOWN - verify upstream metadata", "url": ""}],
        1,
    )
    assert "UNKNOWN entries require manual upstream license verification" in rendered
    assert "sample" in rendered and "1.2.3" in rendered


def test_installer_preserves_user_data_unless_explicit_remove_and_confirmation():
    root = Path(__file__).resolve().parents[1]
    installer = (root / "installer" / "install.ps1").read_text(encoding="utf-8")
    uninstaller = (root / "installer" / "uninstall.ps1").read_text(encoding="utf-8")
    release = (root / "installer" / "build_release.ps1").read_text(encoding="utf-8")
    assert "Skydive-Lite" in installer
    assert "Skydive-Lite" in uninstaller
    assert "$RemoveUserData" in uninstaller
    assert "DELETE SKYFALL DATA" in uninstaller
    assert "requirements-lock-win-py311.txt" in release
    assert "release_tools\\generate_dependency_inventory.py" in release
    assert "$global:LASTEXITCODE = 0" in release


def test_mcp_stdio_is_only_a_compatibility_alias_for_central_gateway():
    root = Path(__file__).resolve().parents[1]
    source = (root / "orchestrator" / "mcp_stdio.py").read_text(encoding="utf-8")
    assert "gateway_main([\"--transport\", \"stdio\"])" in source
    assert "constructs a V4Session" in source
    assert "build_v4_session" not in source
    assert "build_v4_session" not in source


def test_llm_provider_routes_credentials_through_secure_store(monkeypatch):
    import llm_provider

    stored = []
    monkeypatch.setattr(llm_provider, "set_secret", lambda account, value: stored.append((account, value)))
    monkeypatch.setattr(llm_provider, "get_secret", lambda account: "retrieved-value")
    llm_provider.LLMProvider.store_api_key("free_cloud_api_key", "  stored-value  ")
    assert stored == [("free_cloud_api_key", "stored-value")]

    instance = object.__new__(llm_provider.LLMProvider)
    assert instance._credential("paid_byok_api_key") == "retrieved-value"


def test_secure_store_uses_the_legacy_provider_credential_namespace():
    import llm_provider
    from orchestrator import secure_store

    assert secure_store._SERVICE == llm_provider.SERVICE_NAME == "Skydive-Lite"


def test_credential_cli_never_accepts_secret_values_as_arguments():
    root = Path(__file__).resolve().parents[1]
    source = (root / "release_tools" / "manage_credentials.py").read_text(encoding="utf-8")
    assert "getpass(" in source
    assert "sys.stdin.isatty()" in source
    assert "sys.stdout.isatty()" in source
    assert "set_secret(args.account, value)" in source
    assert 'add_argument("--account", choices=ACCOUNTS' in source
    assert "add_argument(\"--api-key\"" not in source


def test_cli_and_mcp_startup_write_only_non_sensitive_lifecycle_metadata():
    root = Path(__file__).resolve().parents[1]
    cli = (root / "skyfall_v4.py").read_text(encoding="utf-8")
    mcp = (root / "orchestrator" / "mcp_stdio.py").read_text(encoding="utf-8")
    assert 'logging.getLogger("skyfall.runtime").info' in cli
    host = (root / "orchestrator" / "central_host_process.py").read_text(encoding="utf-8")
    assert "report = run_first_run_checks(config=config)" in host
    assert "configure_logging(DATA_DIR)" in host
    assert "session_factory=lambda: build_v4_session(config=config)" in host
    assert 'logging.getLogger("skyfall.runtime").info' in host
    log_call = cli.index('logging.getLogger("skyfall.runtime").info')
    assert "objective" not in cli[log_call:log_call + 250]


def test_installer_acceptance_script_covers_upgrade_and_user_data_preservation():
    root = Path(__file__).resolve().parents[1]
    source = (root / "installer" / "acceptance_smoke.ps1").read_text(encoding="utf-8")
    assert "clean per-user installation" in source
    assert "failed upgrade restores the previous application" in source
    assert "Failure injection did not stop the upgrade" in source
    assert "M29_TEST_FORCED_FAILURE_AFTER_APP_AND_LAUNCHERS_UPDATED" in source
    assert "previous CLI launcher" in source
    assert 'if (Test-Path -LiteralPath $StartMenu)' in source
    installer = (root / "installer" / "install.ps1").read_text(encoding="utf-8")
    assert '$env:SKYFALL_TEST_INSTALL_FAILURE -eq "after_app_and_launchers_updated"' in installer
    assert "M29_TEST_FORCED_FAILURE_AFTER_APP_AND_LAUNCHERS_UPDATED" in installer
    assert installer.index("$LauncherPath =") < installer.index("try {")
    assert "$PreviousLauncherContent" in installer
    assert "$PreviousMcpLauncherContent" in installer
    assert "previous launch metadata could not be restored" in installer
    assert "in-place application upgrade preserves user data" in source
    assert "default uninstall removes app but preserves user data" in source
    assert "Refusing destructive installer acceptance test" in source
    assert "Skyfall.lnk" in source
    assert "-Confirm:$false" in source
