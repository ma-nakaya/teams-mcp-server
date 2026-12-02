from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass

from .config import Settings
from .errors import WriteRejectedError

logger = logging.getLogger("teams_mcp.audit")


@dataclass(frozen=True, slots=True)
class AuthorizedWrite:
    target: str
    content: str
    content_sha256: str


@dataclass(frozen=True, slots=True)
class AuthorizedReadStateWrite:
    target: str


@dataclass(frozen=True, slots=True)
class AuthorizedMessageAction:
    target: str
    message_id: str


class WriteGuard:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _gate(self, target: str, confirm: bool) -> None:
        if not self.settings.writes_enabled:
            raise WriteRejectedError(
                "Writes are disabled. Set TEAMS_WRITES_ENABLED=true after reviewing the target.",
                "writes_disabled",
            )
        if target not in self.settings.write_allowlist:
            raise WriteRejectedError(
                f"Write target is not allowlisted: {target}",
                "target_not_allowlisted",
            )
        if not confirm:
            raise WriteRejectedError(
                "This write requires confirm=true on the individual MCP call.",
                "confirmation_required",
            )

    @staticmethod
    def _validate_content(content: str) -> tuple[str, str]:
        normalized = content.strip()
        if not normalized:
            raise WriteRejectedError("Message content cannot be empty.", "content_empty")
        if len(normalized) > 4_000:
            raise WriteRejectedError(
                "Message content exceeds 4,000 characters.", "content_too_long"
            )
        return normalized, hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def authorize(self, *, target: str, content: str, confirm: bool) -> AuthorizedWrite:
        self._gate(target, confirm)
        normalized, digest = self._validate_content(content)
        logger.info(
            "teams_write_authorized target=%s length=%d sha256=%s",
            target,
            len(normalized),
            digest,
        )
        return AuthorizedWrite(target=target, content=normalized, content_sha256=digest)

    def authorize_edit(
        self, *, target: str, message_id: str, content: str, confirm: bool
    ) -> AuthorizedWrite:
        self._gate(target, confirm)
        normalized, digest = self._validate_content(content)
        logger.info(
            "teams_write_authorized target=%s message_id=%s action=edit length=%d sha256=%s",
            target,
            message_id,
            len(normalized),
            digest,
        )
        return AuthorizedWrite(target=target, content=normalized, content_sha256=digest)

    def authorize_delete(
        self, *, target: str, message_id: str, confirm: bool
    ) -> AuthorizedMessageAction:
        self._gate(target, confirm)
        logger.info(
            "teams_write_authorized target=%s message_id=%s action=delete",
            target,
            message_id,
        )
        return AuthorizedMessageAction(target=target, message_id=message_id)

    def authorize_reaction(
        self,
        *,
        target: str,
        message_id: str,
        reaction_key: str,
        remove: bool,
        confirm: bool,
    ) -> AuthorizedMessageAction:
        self._gate(target, confirm)
        logger.info(
            "teams_write_authorized target=%s message_id=%s action=%s reaction=%s",
            target,
            message_id,
            "remove_reaction" if remove else "add_reaction",
            reaction_key,
        )
        return AuthorizedMessageAction(target=target, message_id=message_id)


class ReadStateWriteGuard:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def authorize(self, *, target: str, confirm: bool) -> AuthorizedReadStateWrite:
        if not self.settings.read_state_writes_enabled:
            raise WriteRejectedError(
                "Read-state writes are disabled. Set "
                "TEAMS_READ_STATE_WRITES_ENABLED=true after reviewing the target.",
                "read_state_writes_disabled",
            )
        if target not in self.settings.read_state_allowlist:
            raise WriteRejectedError(
                f"Read-state target is not allowlisted: {target}",
                "read_state_target_not_allowlisted",
            )
        if not confirm:
            raise WriteRejectedError(
                "This read-state write requires confirm=true on the individual MCP call.",
                "confirmation_required",
            )
        logger.info("teams_read_state_write_authorized target=%s", target)
        return AuthorizedReadStateWrite(target=target)
