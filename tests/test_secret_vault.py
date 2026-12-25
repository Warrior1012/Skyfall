import pytest

from orchestrator.secret_vault import SecretParamRef, SecretVaultError, SessionVault


def test_secret_is_retrievable_once_and_not_in_reference_repr():
    vault = SessionVault()
    value = "private customer message"
    reference = vault.put(value)

    assert isinstance(reference, SecretParamRef)
    assert value not in repr(reference)
    assert value not in repr(vault)
    assert len(vault) == 1
    capability = vault.issue_local_sink_capability("windows_host.text_entry")
    assert vault.peek_for_local_sink(
        reference, caller_skill="windows_host.text_entry", capability=capability,
    ) == value
    assert len(vault) == 1
    assert vault.take_for_local_sink(
        reference, caller_skill="windows_host.text_entry", capability=capability,
    ) == value
    assert len(vault) == 0
    with pytest.raises(SecretVaultError, match="missing, expired, or already consumed"):
        vault.take_for_local_sink(
            reference, caller_skill="windows_host.text_entry", capability=capability,
        )


def test_string_handle_can_be_used_without_persisting_value():
    vault = SessionVault()
    reference = vault.put("sensitive value")
    serialized = {"secret_ref": reference.token}

    assert "sensitive value" not in repr(serialized)
    assert serialized["secret_ref"].startswith("sv1:")
    capability = vault.issue_local_sink_capability("windows_host.text_entry")
    assert vault.take_for_local_sink(
        serialized["secret_ref"], caller_skill="windows_host.text_entry", capability=capability,
    ) == "sensitive value"


def test_expired_secret_is_rejected_and_removed():
    now = [100.0]
    vault = SessionVault(ttl_seconds=10, now=lambda: now[0])
    reference = vault.put("short-lived")
    now[0] = 111.0

    capability = vault.issue_local_sink_capability("windows_host.text_entry")
    with pytest.raises(SecretVaultError, match="expired"):
        vault.take_for_local_sink(
            reference, caller_skill="windows_host.text_entry", capability=capability,
        )
    assert len(vault) == 0


def test_clear_discards_all_session_values():
    vault = SessionVault()
    first = vault.put("one")
    second = vault.put("two")
    vault.clear()

    assert len(vault) == 0
    capability = vault.issue_local_sink_capability("windows_host.text_entry")
    with pytest.raises(SecretVaultError):
        vault.take_for_local_sink(first, caller_skill="windows_host.text_entry", capability=capability)
    with pytest.raises(SecretVaultError):
        vault.take_for_local_sink(second, caller_skill="windows_host.text_entry", capability=capability)


@pytest.mark.parametrize("value", ["", "x" * 2001, "bad\x00value"])
def test_invalid_secret_value_is_rejected(value):
    with pytest.raises(SecretVaultError):
        SessionVault().put(value)


def test_invalid_reference_is_rejected():
    with pytest.raises(SecretVaultError):
        SecretParamRef("not-a-secret-reference")

def test_vault_owned_bytearray_is_overwritten_on_take_and_clear():
    vault = SessionVault()
    first = vault.put("private-value")
    first_buffer = vault._values[first.token][0]
    assert bytes(first_buffer) == b"private-value"
    capability = vault.issue_local_sink_capability("windows_host.text_entry")
    assert vault.take_for_local_sink(
        first, caller_skill="windows_host.text_entry", capability=capability,
    ) == "private-value"
    assert first_buffer == bytearray(len(first_buffer))

    second = vault.put("another-private-value")
    second_buffer = vault._values[second.token][0]
    vault.clear()
    assert second_buffer == bytearray(len(second_buffer))


def test_expiration_overwrites_vault_owned_buffer():
    now = [100.0]
    vault = SessionVault(ttl_seconds=10, now=lambda: now[0])
    reference = vault.put("short-lived")
    buffer = vault._values[reference.token][0]
    now[0] = 111.0

    assert len(vault) == 0
    assert buffer == bytearray(len(buffer))


def test_direct_secret_reads_and_wrong_sink_capabilities_are_rejected():
    vault = SessionVault()
    reference = vault.put("do-not-expose")
    capability = vault.issue_local_sink_capability("windows_host.text_entry")

    with pytest.raises(SecretVaultError, match="Direct secret reads"):
        vault.take(reference)
    with pytest.raises(SecretVaultError, match="Direct secret previews"):
        vault.peek(reference)
    with pytest.raises(SecretVaultError, match="not an approved local secret sink"):
        vault.issue_local_sink_capability("mcp.serializer")
    with pytest.raises(SecretVaultError, match="matching local secret-sink capability"):
        vault.take_for_local_sink(
            reference, caller_skill="mcp.serializer", capability=capability,
        )
    assert vault.take_for_local_sink(
        reference, caller_skill="windows_host.text_entry", capability=capability,
    ) == "do-not-expose"


def test_json_payload_is_held_as_reference_and_requires_named_skill_capability():
    import json

    vault = SessionVault()
    private = {"path": "C:/private/customer-notes.txt", "content": "PRIVATE-CONTENT"}
    reference = vault.put_payload(json.dumps(private), max_bytes=4096)
    assert "PRIVATE-CONTENT" not in repr(reference)
    assert "PRIVATE-CONTENT" not in repr(vault)

    capability = vault.issue_local_sink_capability("v4_skill:research_fetch_url")
    decoded = json.loads(vault.peek_for_local_sink(
        reference,
        caller_skill="v4_skill:research_fetch_url",
        capability=capability,
    ))
    assert decoded == private
    assert vault.take_for_local_sink(
        reference,
        caller_skill="v4_skill:research_fetch_url",
        capability=capability,
    ) == json.dumps(private)
    vault.clear()


def test_secret_sink_capability_cannot_be_reused_for_another_skill():
    vault = SessionVault()
    reference = vault.put_payload('{"value":"private"}')
    capability = vault.issue_local_sink_capability("v4_skill:research_fetch_url")
    with pytest.raises(SecretVaultError, match="matching local secret-sink capability"):
        vault.peek_for_local_sink(
            reference,
            caller_skill="v4_skill:coding_propose_edit",
            capability=capability,
        )
