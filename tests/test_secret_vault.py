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
    assert vault.peek(reference) == value
    assert len(vault) == 1
    assert vault.take(reference) == value
    assert len(vault) == 0
    with pytest.raises(SecretVaultError, match="missing, expired, or already consumed"):
        vault.take(reference)


def test_string_handle_can_be_used_without_persisting_value():
    vault = SessionVault()
    reference = vault.put("sensitive value")
    serialized = {"secret_ref": reference.token}

    assert "sensitive value" not in repr(serialized)
    assert serialized["secret_ref"].startswith("sv1:")
    assert vault.take(serialized["secret_ref"]) == "sensitive value"


def test_expired_secret_is_rejected_and_removed():
    now = [100.0]
    vault = SessionVault(ttl_seconds=10, now=lambda: now[0])
    reference = vault.put("short-lived")
    now[0] = 111.0

    with pytest.raises(SecretVaultError, match="expired"):
        vault.take(reference)
    assert len(vault) == 0


def test_clear_discards_all_session_values():
    vault = SessionVault()
    first = vault.put("one")
    second = vault.put("two")
    vault.clear()

    assert len(vault) == 0
    with pytest.raises(SecretVaultError):
        vault.take(first)
    with pytest.raises(SecretVaultError):
        vault.take(second)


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
    assert vault.take(first) == "private-value"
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
