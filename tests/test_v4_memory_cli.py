"""Tests for the CLI's explicit local-memory command surface."""
from orchestrator.memory import MemoryStore
from skyfall_v4 import _handle_memory_command


def test_cli_memory_enable_save_recall_and_forget_are_explicit(tmp_path, monkeypatch, capsys):
    memory = MemoryStore(tmp_path / "memory.sqlite3")
    answers = iter(["ENABLE MEMORY", "SAVE MEMORY", "DELETE MEMORY 1"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    assert _handle_memory_command(memory, ":memory on") is True
    assert _handle_memory_command(memory, ":remember Skyfall uses typed L3 approvals") is True
    assert memory.search("typed approvals")[0].note_id == 1
    assert _handle_memory_command(memory, ":recall typed approvals") is True
    assert "typed" in capsys.readouterr().out.casefold()
    assert _handle_memory_command(memory, ":forget 1") is True
    assert memory.search("typed approvals") == ()


def test_cli_memory_commands_do_not_silently_enable_storage(tmp_path, monkeypatch, capsys):
    memory = MemoryStore(tmp_path / "memory.sqlite3")
    monkeypatch.setattr("builtins.input", lambda _prompt="": "SAVE MEMORY")
    assert _handle_memory_command(memory, ":remember a note") is True
    assert memory.enabled is False
    assert "disabled" in capsys.readouterr().out.casefold()


def test_non_memory_input_is_left_for_the_task_planner(tmp_path):
    memory = MemoryStore(tmp_path / "memory.sqlite3")
    assert _handle_memory_command(memory, "Create a portfolio page") is False
