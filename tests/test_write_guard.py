from __future__ import annotations

import pytest

from teams_mcp.config import Settings
from teams_mcp.errors import WriteRejectedError
from teams_mcp.write_guard import ReadStateWriteGuard, WriteGuard


def settings(*, enabled: bool, allowlist: frozenset[str]) -> Settings:
    return Settings(writes_enabled=enabled, write_allowlist=allowlist)


def test_writes_are_disabled_by_default() -> None:
    guard = WriteGuard(settings(enabled=False, allowlist=frozenset({"chat:abc"})))
    with pytest.raises(WriteRejectedError, match="disabled"):
        guard.authorize(target="chat:abc", content="hello", confirm=True)


def test_target_must_be_exactly_allowlisted() -> None:
    guard = WriteGuard(settings(enabled=True, allowlist=frozenset({"chat:abc"})))
    with pytest.raises(WriteRejectedError, match="not allowlisted"):
        guard.authorize(target="chat:abcd", content="hello", confirm=True)


def test_each_write_requires_confirmation() -> None:
    guard = WriteGuard(settings(enabled=True, allowlist=frozenset({"chat:abc"})))
    with pytest.raises(WriteRejectedError, match="confirm=true"):
        guard.authorize(target="chat:abc", content="hello", confirm=False)


def test_authorized_write_has_no_marker_and_digest() -> None:
    guard = WriteGuard(settings(enabled=True, allowlist=frozenset({"chat:abc"})))
    result = guard.authorize(target="chat:abc", content=" hello ", confirm=True)
    assert result.content == "hello"
    assert len(result.content_sha256) == 64


def test_authorize_edit_applies_same_gates_and_digest() -> None:
    guard = WriteGuard(settings(enabled=True, allowlist=frozenset({"chat:abc"})))
    result = guard.authorize_edit(
        target="chat:abc", message_id="1700000000000", content=" fixed ", confirm=True
    )
    assert result.content == "fixed"
    assert len(result.content_sha256) == 64
    with pytest.raises(WriteRejectedError, match="confirm=true"):
        guard.authorize_edit(
            target="chat:abc", message_id="1700000000000", content="fixed", confirm=False
        )
    with pytest.raises(WriteRejectedError, match="cannot be empty"):
        guard.authorize_edit(
            target="chat:abc", message_id="1700000000000", content=" ", confirm=True
        )
    with pytest.raises(WriteRejectedError, match="4,000"):
        guard.authorize_edit(
            target="chat:abc", message_id="1700000000000", content="x" * 4_001, confirm=True
        )


def test_authorize_delete_applies_all_gates() -> None:
    disabled = WriteGuard(settings(enabled=False, allowlist=frozenset({"chat:abc"})))
    with pytest.raises(WriteRejectedError, match="disabled"):
        disabled.authorize_delete(target="chat:abc", message_id="1", confirm=True)
    guard = WriteGuard(settings(enabled=True, allowlist=frozenset({"chat:abc"})))
    with pytest.raises(WriteRejectedError, match="not allowlisted"):
        guard.authorize_delete(target="chat:abcd", message_id="1", confirm=True)
    with pytest.raises(WriteRejectedError, match="confirm=true"):
        guard.authorize_delete(target="chat:abc", message_id="1", confirm=False)
    result = guard.authorize_delete(target="chat:abc", message_id="1700000000000", confirm=True)
    assert result.target == "chat:abc"
    assert result.message_id == "1700000000000"


def test_authorize_reaction_applies_all_gates() -> None:
    guard = WriteGuard(settings(enabled=True, allowlist=frozenset({"chat:abc"})))
    with pytest.raises(WriteRejectedError, match="not allowlisted"):
        guard.authorize_reaction(
            target="chat:abcd",
            message_id="1",
            reaction_key="like",
            remove=False,
            confirm=True,
        )
    with pytest.raises(WriteRejectedError, match="confirm=true"):
        guard.authorize_reaction(
            target="chat:abc",
            message_id="1",
            reaction_key="like",
            remove=False,
            confirm=False,
        )
    result = guard.authorize_reaction(
        target="chat:abc",
        message_id="1700000000000",
        reaction_key="like",
        remove=True,
        confirm=True,
    )
    assert result.message_id == "1700000000000"


def read_state_settings(*, enabled: bool, allowlist: frozenset[str]) -> Settings:
    return Settings(
        read_state_writes_enabled=enabled,
        read_state_allowlist=allowlist,
    )


def test_read_state_writes_are_disabled_by_default() -> None:
    guard = ReadStateWriteGuard(
        read_state_settings(enabled=False, allowlist=frozenset({"chat:abc"}))
    )
    with pytest.raises(WriteRejectedError, match="disabled"):
        guard.authorize(target="chat:abc", confirm=True)


def test_read_state_target_must_be_exactly_allowlisted() -> None:
    guard = ReadStateWriteGuard(
        read_state_settings(enabled=True, allowlist=frozenset({"chat:abc"}))
    )
    with pytest.raises(WriteRejectedError, match="not allowlisted"):
        guard.authorize(target="chat:abcd", confirm=True)


def test_read_state_write_requires_per_call_confirmation() -> None:
    guard = ReadStateWriteGuard(
        read_state_settings(enabled=True, allowlist=frozenset({"chat:abc"}))
    )
    with pytest.raises(WriteRejectedError, match="confirm=true"):
        guard.authorize(target="chat:abc", confirm=False)
