"""End-to-end: drive the real agent.main() loop with typed and spoken sessions (no Windows needed)."""
import builtins
import sqlite3
import sys
from types import SimpleNamespace

import pytest

import agent
import voice_session as voice_session_module
from voice_input import VoiceInputError


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "_is_windows", lambda: True)
    monkeypatch.setattr(agent, "_set_per_monitor_dpi_awareness", lambda: None)
    monkeypatch.setattr(agent, "DB_PATH", str(tmp_path / "skyfall.db"))
    monkeypatch.setattr(agent.StopController, "start_global_hotkey", lambda self, **_kw: False)
    monkeypatch.setenv("SKYFALL_CREATOR_DIR", str(tmp_path / "creator"))
    monkeypatch.setattr(sys, "argv", ["agent.py"])
    return SimpleNamespace(db=str(tmp_path / "skyfall.db"), creator=tmp_path / "creator")


def type_inputs(monkeypatch, *lines):
    queue = list(lines)

    def fake_input(prompt=""):
        if not queue:
            raise EOFError
        return queue.pop(0)

    monkeypatch.setattr(builtins, "input", fake_input)
    return queue


def rows(path, sql):
    con = sqlite3.connect(path)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def test_typed_creator_command_runs_after_a_yes_and_is_audited_as_creator(env, monkeypatch, capsys):
    left = type_inputs(monkeypatch, "make html landing CLI Test tagline hello", "YES", "exit")
    agent.main()
    assert left == []
    pages = list((env.creator / "html").glob("*.html"))
    assert len(pages) == 1 and "CLI Test" in pages[0].read_text(encoding="utf-8")
    steps = rows(env.db, "SELECT action_name, execution_layer, permission_level, verification_status, status FROM task_steps")
    assert steps == [("html_page", "CREATOR", "L2_CONFIRM", "passed", "ok")]
    assert rows(env.db, "SELECT status FROM tasks") == [("completed",)]
    assert "Created a landing page" in capsys.readouterr().out


def test_declining_the_confirmation_creates_nothing(env, monkeypatch):
    type_inputs(monkeypatch, "make html landing CLI Test", "NO", "exit")
    agent.main()
    assert not (env.creator / "html").exists() or not list((env.creator / "html").glob("*.html"))
    assert rows(env.db, "SELECT status FROM tasks") != [("completed",)]


def test_hard_blocked_wording_is_stopped_before_anything_runs(env, monkeypatch, capsys):
    type_inputs(monkeypatch, "make html landing please format drive C now", "YES", "exit")
    agent.main()
    assert "Blocked" in capsys.readouterr().out
    assert not (env.creator / "html").exists() or not list((env.creator / "html").glob("*.html"))


def test_creator_errors_are_shown_cleanly_and_audited(env, monkeypatch, capsys):
    type_inputs(monkeypatch, 'video info "/definitely/not/here.mp4"', "YES", "exit")
    agent.main()
    out = capsys.readouterr().out
    assert "Creator tool:" in out and "Traceback" not in out
    assert rows(env.db, "SELECT status, error_code FROM task_steps") == [("failed", "E_CRT_01")]


def test_unknown_and_unsupported_commands_do_nothing(env, monkeypatch, capsys):
    type_inputs(monkeypatch, "video delete everything", "make me a sandwich", "exit")
    agent.main()
    assert capsys.readouterr().out.count("Nothing was executed") >= 2
    assert rows(env.db, "SELECT COUNT(*) FROM task_steps") == [(0,)]


def test_exit_voice_without_a_session_is_harmless(env, monkeypatch, capsys):
    type_inputs(monkeypatch, "exit voice session", "exit")
    agent.main()
    assert "No voice session is active" in capsys.readouterr().out


# --------------------------------------------------------------- spoken sessions with fakes
class FakeSession:
    def __init__(self, *commands):
        self.commands = list(commands)

    def next_instruction(self):
        return self.commands.pop(0)


class FakeWatcher:
    def __init__(self, log):
        self.log = log

    def start(self):
        self.log.append("watcher-start")
        return self

    def stop(self):
        self.log.append("watcher-stop")


class FakeVoiceUI:
    def __init__(self, answer="YES"):
        self.answer, self.log, self.watcher = answer, [], None

    def confirm(self, level, action, target):
        self.log.append(("confirm", level.value, action))
        return self.answer

    def choose_path(self, matches, stop_check=None):
        return None

    def choose_file(self, matches, stop_check=None):
        return None

    def say(self, text):
        self.log.append(("say", text))

    def report(self, action, result):
        self.log.append(("report", action))

    def error(self, message, spoken=None):
        self.log.append(("error", spoken or message))


def install_fake_voice(monkeypatch, session, ui, events):
    monkeypatch.setattr(voice_session_module, "preflight", lambda: None)
    monkeypatch.setattr(voice_session_module, "start_voice_runtime",
                        lambda stop, **_kw: (session, ui, lambda: FakeWatcher(events)))


def test_voice_session_runs_spoken_commands_with_spoken_confirmation_and_a_stop_watcher(env, monkeypatch):
    events, ui = [], FakeVoiceUI("YES")
    install_fake_voice(monkeypatch, FakeSession("make html links Voice Test", None), ui, events)
    left = type_inputs(monkeypatch, "voice session", "YES", "exit")     # the typed YES only starts the microphone
    agent.main()
    assert left == []
    assert len(list((env.creator / "html").glob("*.html"))) == 1
    assert events == ["watcher-start", "watcher-stop"]
    assert ("confirm", "L2_CONFIRM", "html_page") in ui.log and ("report", "html_page") in ui.log
    assert any(item[0] == "say" and "voice control is on" in item[1].casefold() for item in ui.log)
    assert rows(env.db, "SELECT execution_layer FROM task_steps") == [("CREATOR",)]


def test_spoken_no_cancels_and_never_starts_the_watcher(env, monkeypatch):
    events, ui = [], FakeVoiceUI("")
    install_fake_voice(monkeypatch, FakeSession("make html links Voice Test", None), ui, events)
    type_inputs(monkeypatch, "voice session", "YES", "exit")
    agent.main()
    assert events == []
    assert not (env.creator / "html").exists() or not list((env.creator / "html").glob("*.html"))


def test_blocked_and_failed_actions_are_spoken_safely(env, monkeypatch):
    events, ui = [], FakeVoiceUI("YES")
    install_fake_voice(monkeypatch, FakeSession("make html landing format drive C now", 'video info "/nope/x.mp4"', None), ui, events)
    type_inputs(monkeypatch, "voice session", "YES", "exit")
    agent.main()
    spoken_errors = [item[1] for item in ui.log if item[0] == "error"]
    assert "That was blocked for safety." in spoken_errors
    assert any("does not exist" in text for text in spoken_errors)
    assert events.count("watcher-start") == events.count("watcher-stop") == 1    # stopped even after a failure


def test_voice_session_returns_to_typing_after_exit_and_unknown_spoken_commands_are_refused(env, monkeypatch, capsys):
    events, ui = [], FakeVoiceUI("YES")
    install_fake_voice(monkeypatch, FakeSession("make me a sandwich", None), ui, events)
    type_inputs(monkeypatch, "voice session", "YES", "make html links After Voice", "YES", "exit")
    agent.main()
    out = capsys.readouterr().out
    assert "Nothing was executed" in out
    assert any(item == ("say", "Voice control is off. You can type commands again.") for item in ui.log)
    assert len(list((env.creator / "html").glob("*.html"))) == 1                # typed command worked afterwards


def test_voice_flag_starts_the_session_immediately(env, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["agent.py", "--voice"])
    events, ui = [], FakeVoiceUI("YES")
    install_fake_voice(monkeypatch, FakeSession(None), ui, events)
    left = type_inputs(monkeypatch, "YES", "exit")
    agent.main()
    assert left == [] and any(item[0] == "say" and "voice control is on" in item[1].casefold() for item in ui.log)


def test_missing_voice_packages_give_a_clear_message_and_nothing_starts(env, monkeypatch, capsys):
    def failing():
        raise VoiceInputError("Voice packages missing: torch. Run: pip install -r requirements-voice.txt")

    monkeypatch.setattr(voice_session_module, "preflight", failing)
    type_inputs(monkeypatch, "voice session", "YES", "exit")
    agent.main()
    assert "Voice session not started: Voice packages missing" in capsys.readouterr().out


def test_declining_the_microphone_consent_never_starts_a_session(env, monkeypatch, capsys):
    started = []
    monkeypatch.setattr(voice_session_module, "preflight", lambda: started.append(1))
    type_inputs(monkeypatch, "voice session", "NO", "exit")
    agent.main()
    assert started == [] and "Voice session not started" in capsys.readouterr().out


# --------------------------------------------------------------- Ctrl+C is an emergency stop for ONE task
def test_ctrl_c_during_a_task_cancels_it_records_it_and_keeps_the_session(env, monkeypatch, capsys):
    real_run, calls = agent.creator.run, []

    def interrupt_the_first_task(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return real_run(*args, **kwargs)

    monkeypatch.setattr(agent.creator, "run", interrupt_the_first_task)
    left = type_inputs(monkeypatch, "make html landing First", "YES", "make html landing Second", "YES", "exit")
    agent.main()                                         # must not raise KeyboardInterrupt
    assert left == []                                    # the later commands WERE read
    assert rows(env.db, "SELECT status, last_error_code FROM tasks ORDER BY rowid") == [("cancelled", "E_SEC_02"), ("completed", None)]
    assert rows(env.db, "SELECT status, error_code FROM task_steps WHERE action_name='html_page' ORDER BY rowid")[0] == ("skipped", "E_SEC_02")
    assert len(list((env.creator / "html").glob("*.html"))) == 1      # only the second page exists
    assert "cancelled by Ctrl+C" in capsys.readouterr().out


def test_no_task_is_ever_left_running_after_ctrl_c_in_a_voice_session(env, monkeypatch):
    events, ui = [], FakeVoiceUI("YES")
    install_fake_voice(monkeypatch, FakeSession("make html links One", "make html links Two", None), ui, events)
    calls, real_run = [], agent.creator.run

    def interrupt_first(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return real_run(*a, **k)

    monkeypatch.setattr(agent.creator, "run", interrupt_first)
    type_inputs(monkeypatch, "voice session", "YES", "exit")
    agent.main()
    assert rows(env.db, "SELECT COUNT(*) FROM tasks WHERE status='running'") == [(0,)]
    assert events == ["watcher-start", "watcher-stop", "watcher-start", "watcher-stop"]     # watcher stopped both times
    assert ("error", "Cancelled.") in ui.log and len(list((env.creator / "html").glob("*.html"))) == 1
