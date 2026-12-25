"""Regression tests for the V2.1 fixes found while auditing V2."""
import re
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import db as db_module
import desktop_automation as da
import tools
from db import Database
from safety import PermissionLevel, SafetyGate, has_executable_extension


@pytest.fixture
def database(tmp_path):
    return Database(str(tmp_path / "skyfall.db"), retention_days=14)


def test_every_execution_layer_the_agent_uses_is_accepted_by_the_database(database):
    import agent
    database.create_task("t1", "demo")
    for number, layer in enumerate(sorted(set(agent.ACTION_LAYER.values())), start=1):
        database.log_step("t1", number, "some_action", layer, "L2_CONFIRM", "not_checked")


def test_old_database_is_migrated_so_new_layers_work_and_old_rows_survive(tmp_path):
    path = str(tmp_path / "old.db")
    first = Database(path)
    first.create_task("t1", "old task")
    first.log_step("t1", 1, "open_app", "WIN_API", "L1_AUTO", "passed")
    # Recreate the pre-V2.1 table (strict layer list) to mimic an existing user's database.
    ddl = re.search(r"CREATE TABLE IF NOT EXISTS task_steps \(.*?\n\);\n", db_module.SCHEMA, re.S).group(0)
    old_ddl = ddl.replace(",\n        'INPUT','VISUAL_INPUT','VOICE_LOCAL','CREATOR'", "").replace("IF NOT EXISTS ", "")
    assert "VOICE_LOCAL" not in old_ddl
    con = sqlite3.connect(path)
    con.execute("ALTER TABLE task_steps RENAME TO task_steps_new")
    con.execute(old_ddl)
    con.execute("INSERT INTO task_steps SELECT * FROM task_steps_new")
    con.execute("DROP TABLE task_steps_new")
    con.commit()
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("INSERT INTO task_steps (task_id, step_number, action_name, execution_layer, permission_level, created_at) "
                    "VALUES ('t1', 2, 'x', 'INPUT', 'L2_CONFIRM', 'now')")
    con.close()

    migrated = Database(path)
    migrated.log_step("t1", 2, "type_text", "INPUT", "L2_CONFIRM", "not_checked")
    con = sqlite3.connect(path)
    rows = con.execute("SELECT step_number, execution_layer FROM task_steps ORDER BY step_number").fetchall()
    con.close()
    assert rows == [(1, "WIN_API"), (2, "INPUT")]


def test_update_task_keeps_checkpoint_and_error_when_only_status_changes(database):
    database.create_task("t1", "demo")
    database.update_task("t1", "running", error_code="E_X", checkpoint={"step": 3})
    database.update_task("t1", "paused")
    con = sqlite3.connect(database.path)
    checkpoint, error = con.execute("SELECT checkpoint_json, last_error_code FROM tasks WHERE task_id='t1'").fetchone()
    con.close()
    assert '"step": 3' in checkpoint and error == "E_X"
    database.update_task("t1", "completed", error_code=None)       # explicit clear still works
    con = sqlite3.connect(database.path)
    assert con.execute("SELECT last_error_code FROM tasks WHERE task_id='t1'").fetchone()[0] is None
    con.close()


def test_monthly_budget_survives_startup_cleanup(database):
    database.create_task("t1", "demo", "PAID_BYOK")
    database.log_llm_call(provider="p", model="m", privacy_mode="PAID_BYOK", task_id="t1", cost_usd=0.6)
    now = datetime.now(timezone.utc)
    early = now.replace(day=1, hour=1, minute=0, second=0, microsecond=0)
    # Pretend the call happened early this month and the task is old enough to be purged.
    old_task_time = (now - timedelta(days=30)).isoformat()
    con = sqlite3.connect(database.path)
    con.execute("UPDATE llm_calls SET created_at=?", (early.isoformat(),))
    con.execute("UPDATE tasks SET status='completed', updated_at=?", (old_task_time,))
    con.commit()
    con.close()
    month = early.isoformat()[:7]
    database.cleanup_expired(1)          # a very short retention period
    assert database.get_monthly_spend_usd(month) == pytest.approx(0.6)


def test_old_cost_rows_from_previous_months_are_still_purged(database):
    database.create_task("t1", "demo", "PAID_BYOK")
    database.log_llm_call(provider="p", model="m", privacy_mode="PAID_BYOK", task_id="t1", cost_usd=0.5)
    ancient = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
    con = sqlite3.connect(database.path)
    con.execute("UPDATE llm_calls SET created_at=?, task_id=NULL", (ancient,))
    con.commit()
    con.close()
    database.cleanup_expired(14)
    assert database.get_monthly_spend_usd(ancient[:7]) == 0.0


@pytest.mark.parametrize("label", ["Delete account", "Pay now", "Send", "Submit order", "Uninstall", "Empty Recycle Bin"])
def test_clicking_risky_labels_needs_explicit_approval(database, label):
    gate = SafetyGate(database, "PRIVATE")
    for action in ("click_control", "click_control_in_app", "click_control_expect_text", "click_ocr_text"):
        assert gate.classify_permission(action, instruction=f"click control {label}", target=label) == PermissionLevel.L3_EXPLICIT


def test_ordinary_labels_still_need_only_a_yes(database):
    gate = SafetyGate(database, "PRIVATE")
    assert gate.classify_permission("click_control_in_app", instruction="x", target="Save") == PermissionLevel.L2_CONFIRM
    assert gate.classify_permission("click_control_in_app", instruction="x", target="Preview registration") == PermissionLevel.L2_CONFIRM


@pytest.mark.parametrize("name", ["a.docm", "b.XLSM", "c.chm", "d.iso", "e.vhdx", "f.appx", "g.rdp", "h.settingcontent-ms", "i.dll"])
def test_more_dangerous_extensions_need_approval(name):
    assert has_executable_extension(name)


@pytest.mark.parametrize("name", ["notes.txt", "photo.png", "report.pdf", "clip.mp4", "page.html"])
def test_plain_files_are_not_treated_as_executable(name):
    assert not has_executable_extension(name)


def _w(hwnd, title, process, pid):
    return (hwnd, object(), title, process, pid)


def test_process_match_beats_a_browser_tab_with_the_same_word_in_its_title(monkeypatch):
    monkeypatch.setattr(da, "_enumerate_windows", lambda: [
        _w(1, "Untitled - Notepad", "notepad.exe", 10),
        _w(2, "best notepad apps - Google Chrome", "chrome.exe", 20),
    ])
    assert da._resolve_window_target("notepad")[4] == 1


def test_title_text_is_only_a_fallback_when_no_process_matches(monkeypatch):
    monkeypatch.setattr(da, "_enumerate_windows", lambda: [_w(2, "Inbox - Gmail - Google Chrome", "chrome.exe", 20)])
    assert da._resolve_window_target("gmail")[4] == 2


def test_two_windows_of_one_app_are_still_ambiguous(monkeypatch):
    monkeypatch.setattr(da, "_enumerate_windows", lambda: [
        _w(2, "Gmail - Chrome", "chrome.exe", 20), _w(3, "YouTube - Chrome", "chrome.exe", 21)])
    with pytest.raises(da.DesktopAutomationError, match="ambiguous"):
        da._resolve_window_target("chrome")


def test_describe_target_names_the_window_that_will_be_acted_on(monkeypatch):
    monkeypatch.setattr(da, "_enumerate_windows", lambda: [_w(2, "Inbox - Gmail - Google Chrome", "chrome.exe", 20)])
    description = da.describe_target("gmail")
    assert description == 'window "Browser window" (chrome.exe)'
    assert "Inbox - Gmail - Google Chrome" not in description
    monkeypatch.setattr(da, "_enumerate_windows", lambda: [])
    assert da.describe_target("gmail") == ""


def test_search_roots_include_onedrive_redirected_folders(tmp_path):
    home, onedrive = tmp_path / "home", tmp_path / "OneDrive"
    (home / "Downloads").mkdir(parents=True)
    (onedrive / "Desktop").mkdir(parents=True)
    (onedrive / "Documents").mkdir()
    roots = tools.default_search_roots(home=home, environ={"OneDrive": str(onedrive)})
    assert set(roots) == {home / "Downloads", onedrive / "Desktop", onedrive / "Documents"}


def test_search_roots_fall_back_to_home_folders_when_none_exist(tmp_path):
    roots = tools.default_search_roots(home=tmp_path, environ={})
    assert roots == [tmp_path / "Desktop", tmp_path / "Documents", tmp_path / "Downloads"]
