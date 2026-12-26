from orchestrator.learning import LearningStore
from orchestrator.state import StateStore
from skyfall_v4 import _handle_sle_command


class Session:
    def __init__(self, path):
        self.learning = LearningStore(StateStore(path))
    def set_learning_enabled(self, enabled, *, confirmation):
        self.learning.set_enabled(enabled, confirmation=confirmation)
    def search_learning(self, **kwargs):
        return self.learning.search_episodes(**kwargs)


def test_sle_cli_status_and_explicit_enable(tmp_path, monkeypatch, capsys):
    session = Session(tmp_path / "skyfall.db")
    assert _handle_sle_command(session, ":learn status") is True
    assert "disabled" in capsys.readouterr().out
    monkeypatch.setattr("builtins.input", lambda _prompt: "ENABLE SKYFALL LEARNING")
    assert _handle_sle_command(session, ":learn on") is True
    assert session.learning.enabled is True


def test_sle_cli_erase_requires_confirmation_and_disables_learning(tmp_path, monkeypatch, capsys):
    session = Session(tmp_path / "skyfall.db")
    session.set_learning_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    session.learning.record_episode(
        task_kind="v4_plan", app_id="skyfall.v4", outcome="success",
        summary="A generic test task completed.",
    )
    monkeypatch.setattr("builtins.input", lambda _prompt: "ERASE SKYFALL LEARNING")
    assert _handle_sle_command(session, ":learn erase") is True
    assert session.learning.enabled is False
    assert "erased" in capsys.readouterr().out
