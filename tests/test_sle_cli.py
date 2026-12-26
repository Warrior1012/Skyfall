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
    output = capsys.readouterr().out
    assert "disabled" in output
    assert "0/10000 episodes" in output
    assert "0/20000 facts" in output
    assert "0/5000 skill drafts" in output
    assert "Planner memory recall: paused" in output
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


def test_sle_cli_feedback_and_selective_forgetting(tmp_path, monkeypatch, capsys):
    session = Session(tmp_path / "skyfall.db")
    session.set_learning_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    episode_id = session.learning.record_episode(
        task_kind="v4_plan", app_id="skyfall.v4", outcome="success",
        summary="A generic test task completed.",
    )
    assert _handle_sle_command(session, f":learn feedback {episode_id} helpful") is True
    assert session.learning.get_episode_feedback(episode_id).rating == 1
    monkeypatch.setattr(
        "builtins.input", lambda _prompt: f"FORGET SKYFALL EPISODE {episode_id}"
    )
    assert _handle_sle_command(session, f":learn forget episode {episode_id}") is True
    assert session.learning.get_episode(episode_id) is None
    assert "deleted" in capsys.readouterr().out


def test_sle_cli_can_verify_fact_with_explicit_confirmation(tmp_path, monkeypatch, capsys):
    session = Session(tmp_path / "skyfall.db")
    session.set_learning_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    fact_id = session.learning.add_fact(
        subject="notepad", predicate="supports", object_text="plain text",
        confidence=0.4, provenance="local_reflection",
    )
    monkeypatch.setattr("builtins.input", lambda _prompt: f"VERIFY SKYFALL FACT {fact_id}")
    assert _handle_sle_command(session, f":learn verify {fact_id}") is True
    assert session.learning.search_facts(query="notepad")[0].verified is True
    assert "user-verified" in capsys.readouterr().out


def test_sle_cli_can_forget_skill_with_exact_id_confirmation(tmp_path, monkeypatch, capsys):
    session = Session(tmp_path / "skyfall.db")
    session.set_learning_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    skill_id = session.learning.create_skill_draft(
        name="temporary_skill",
        specification={"preconditions": ["ready"], "steps": ["use a menu"]},
        confidence=0.3,
        provenance="local_reflection",
    )
    monkeypatch.setattr(
        "builtins.input", lambda _prompt: f"FORGET SKYFALL SKILL {skill_id}"
    )
    assert _handle_sle_command(session, f":learn forget skill {skill_id}") is True
    assert session.learning.list_skills() == ()
    assert "deleted" in capsys.readouterr().out


def test_sle_cli_skill_review_shows_non_executable_specification(tmp_path, capsys):
    session = Session(tmp_path / "skyfall.db")
    session.set_learning_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    skill_id = session.learning.create_skill_draft(
        name="reviewable_skill",
        specification={
            "preconditions": ["app is ready"],
            "steps": ["choose the export menu"],
            "postconditions": ["file exists"],
        },
        confidence=0.4,
        provenance="local_reflection",
    )
    assert _handle_sle_command(session, f":learn skill {skill_id}") is True
    output = capsys.readouterr().out
    assert skill_id in output
    assert "not executable" in output
    assert "choose the export menu" in output


def test_sle_cli_fact_search_prints_fact_id_for_review(tmp_path, capsys):
    session = Session(tmp_path / "skyfall.db")
    session.set_learning_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    fact_id = session.learning.add_fact(
        subject="notepad", predicate="supports", object_text="plain text",
        confidence=0.4, provenance="local_reflection",
    )
    assert _handle_sle_command(session, ":learn facts notepad") is True
    assert fact_id in capsys.readouterr().out


def test_sle_cli_can_read_skill_episodes_after_learning_is_paused(tmp_path, capsys):
    session = Session(tmp_path / "skyfall.db")
    session.set_learning_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    session.learning.record_episode(
        task_kind="presentation_create", app_id="skyfall.v4", outcome="success",
        summary="Manually recorded presentation skill note for a recall test.",
        provenance="manual_note",
    )
    session.set_learning_enabled(False, confirmation="DISABLE SKYFALL LEARNING")
    assert _handle_sle_command(session, ":learn episodes presentation_create") is True
    output = capsys.readouterr().out
    assert "presentation_create" in output
    assert "recall test" in output


def test_sle_cli_manual_fact_addition_starts_unverified(tmp_path, monkeypatch, capsys):
    session = Session(tmp_path / "skyfall.db")
    session.set_learning_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    answers = iter(["presentation", "prefers", "paper layout"])
    monkeypatch.setattr("builtins.input", lambda _prompt: next(answers))
    assert _handle_sle_command(session, ":learn fact-add") is True
    output = capsys.readouterr().out
    assert "Unverified fact added:" in output
    fact = session.learning.search_facts(query="presentation")[0]
    assert fact.verified is False
    assert fact.provenance == "user_manual"
    assert "Verify it with" in output


def test_sle_cli_manual_fact_addition_is_blocked_when_learning_is_paused(tmp_path, monkeypatch, capsys):
    session = Session(tmp_path / "skyfall.db")
    session.set_learning_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    session.set_learning_enabled(False, confirmation="DISABLE SKYFALL LEARNING")
    def unexpected_prompt(_prompt):
        raise AssertionError("Paused SLE must not prompt for fact content.")
    monkeypatch.setattr("builtins.input", unexpected_prompt)
    assert _handle_sle_command(session, ":learn fact-add") is True
    output = capsys.readouterr().out
    assert "SLE is paused" in output
    assert session.learning.search_facts(query="presentation") == ()


def test_sle_cli_paused_verify_and_retire_do_not_prompt(tmp_path, monkeypatch, capsys):
    session = Session(tmp_path / "skyfall.db")
    session.set_learning_enabled(True, confirmation="ENABLE SKYFALL LEARNING")
    fact_id = session.learning.add_fact(
        subject="presentation", predicate="prefers", object_text="paper layout",
        confidence=0.5, provenance="user_manual",
    )
    skill_id = session.learning.create_skill_draft(
        name="review_only_skill",
        specification={"preconditions": ["ready"], "steps": ["select menu"]},
        confidence=0.3, provenance="local_reflection",
    )
    session.set_learning_enabled(False, confirmation="DISABLE SKYFALL LEARNING")

    def unexpected_prompt(_prompt):
        raise AssertionError("Paused SLE must not prompt for a blocked write.")

    monkeypatch.setattr("builtins.input", unexpected_prompt)
    assert _handle_sle_command(session, f":learn verify {fact_id}") is True
    assert "SLE is paused" in capsys.readouterr().out
    assert session.learning.get_skill(skill_id).status == "draft"

    assert _handle_sle_command(session, f":learn retire {skill_id}") is True
    output = capsys.readouterr().out
    assert "SLE is paused" in output
    assert session.learning.get_skill(skill_id).status == "draft"
    assert session.learning.search_facts(query="presentation")[0].verified is False
