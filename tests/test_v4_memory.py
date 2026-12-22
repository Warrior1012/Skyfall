"""M12 tests for explicit, opt-in local FTS5 memory."""
import pytest

from orchestrator.memory import MemoryStore, MemoryStoreError


def test_memory_is_disabled_by_default_and_persists_opt_in(tmp_path):
    path = tmp_path / "v4_memory.sqlite3"
    memory = MemoryStore(path)
    assert memory.enabled is False
    with pytest.raises(MemoryStoreError, match="disabled"):
        memory.remember("I prefer short technical notes")
    with pytest.raises(MemoryStoreError, match="ENABLE MEMORY"):
        memory.set_enabled(True, confirmation="yes")
    memory.set_enabled(True, confirmation="ENABLE MEMORY")
    assert MemoryStore(path).enabled is True


def test_explicit_note_is_searchable_and_never_auto_created(tmp_path):
    memory = MemoryStore(tmp_path / "memory.sqlite3")
    memory.set_enabled(True, confirmation="ENABLE MEMORY")
    note_id = memory.remember("Skyfall uses local Ollama and typed approvals for risky actions.")
    results = memory.search("typed approvals")
    assert len(results) == 1
    assert results[0].note_id == note_id
    assert "typed" in results[0].snippet.casefold()
    assert memory.search("a query that cannot match") == ()


@pytest.mark.parametrize("secret", [
    "api_key=sk-12345678901234567890",
    "password: mysecret123",
    "Bearer abcdefghijklmnop",
    "-----BEGIN PRIVATE KEY-----",
])
def test_memory_rejects_credential_like_notes(tmp_path, secret):
    memory = MemoryStore(tmp_path / "memory.sqlite3")
    memory.set_enabled(True, confirmation="ENABLE MEMORY")
    with pytest.raises(MemoryStoreError, match="secret"):
        memory.remember(secret)


def test_forget_and_clear_require_explicit_confirmation(tmp_path):
    memory = MemoryStore(tmp_path / "memory.sqlite3")
    memory.set_enabled(True, confirmation="ENABLE MEMORY")
    first = memory.remember("First durable note")
    second = memory.remember("Second durable note")
    with pytest.raises(MemoryStoreError, match="DELETE ALL MEMORY"):
        memory.clear(confirmation="YES")
    assert memory.forget(first) is True
    assert memory.forget(first) is False
    assert memory.search("first") == ()
    assert memory.clear(confirmation="DELETE ALL MEMORY") == 1
    assert memory.search("second") == ()


def test_disabling_memory_preserves_but_blocks_saved_notes(tmp_path):
    path = tmp_path / "memory.sqlite3"
    memory = MemoryStore(path)
    memory.set_enabled(True, confirmation="ENABLE MEMORY")
    memory.remember("Useful local project note")
    memory.set_enabled(False, confirmation="DISABLE MEMORY")
    assert memory.enabled is False
    with pytest.raises(MemoryStoreError, match="disabled"):
        memory.search("project note")
    memory.set_enabled(True, confirmation="ENABLE MEMORY")
    assert len(memory.search("project")) == 1


def test_memory_limits_and_validation(tmp_path):
    memory = MemoryStore(tmp_path / "memory.sqlite3")
    memory.set_enabled(True, confirmation="ENABLE MEMORY")
    with pytest.raises(MemoryStoreError, match="characters"):
        memory.remember("x" * 2001)
    with pytest.raises(MemoryStoreError, match="Search query"):
        memory.search(" ")
