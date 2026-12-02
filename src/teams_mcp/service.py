from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Literal

from .api import TeamsApi, resolve_reaction_key
from .auth import AuthManager
from .config import Settings
from .downloads import SharePointDownloader
from .errors import TeamsMcpError
from .file_api import _self_mri
from .files import SelfFileSender
from .models import Channel, Message, ReadState, Team, Thread
from .parsers import (
    parse_chat,
    parse_message,
    parse_search_hit,
    parse_vtt,
    recording_artifact,
)
from .read_boundary import resolve_read_boundary
from .records import as_record, first_string, record_rows
from .write_guard import ReadStateWriteGuard, WriteGuard

ChatFilter = Literal["all", "direct", "group", "meeting", "self"]
MAX_SEARCH_QUERY = 500


def _message_time(message: Message) -> str:
    return message.compose_time or message.original_arrival_time or ""


def _thread_replies(raw: object, channel_id: str, root_message_id: str) -> list[Message]:
    """Parse a reply page, dropping the root post the service echoes back, oldest first."""
    replies = [
        parse_message(item, channel_id)
        for item in record_rows(raw, "messages", "replies", "value")
        if first_string(item, "id", "messageId") != root_message_id
    ]
    replies.sort(key=_message_time)
    return replies


_MRI_IN_TEXT = re.compile(
    r"(?:8:)?orgid:([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
    re.IGNORECASE,
)


def _sender_mri(value: str | None) -> str | None:
    """Extract the sender's normalized MRI from a raw ``from`` value.

    Message payloads carry the sender as a URL ending in ``8:orgid:<uuid>``,
    so unlike :func:`teams_mcp.file_api._normalize_mri` this searches inside
    the string instead of matching it whole.
    """
    if not value:
        return None
    match = _MRI_IN_TEXT.search(value)
    return f"8:orgid:{match.group(1).lower()}" if match else None


def _read_state(value: object) -> ReadState:
    if value is True:
        return "read"
    if value is False:
        return "unread"
    return "unknown"


class TeamsService:
    def __init__(
        self,
        auth: AuthManager,
        api: TeamsApi,
        settings: Settings | None = None,
    ) -> None:
        self.auth = auth
        self.api = api
        self.settings = settings or auth.settings
        self.writes = WriteGuard(self.settings)
        self.read_state_writes = ReadStateWriteGuard(self.settings)

    async def auth_status(self) -> dict[str, object]:
        return await self.auth.ensure_status()

    async def list_recent_chats(
        self,
        *,
        kind: ChatFilter = "all",
        limit: int = 50,
        unread_only: bool = False,
    ) -> dict[str, object]:
        if kind not in {"all", "direct", "group", "meeting", "self"}:
            raise ValueError("kind must be all, direct, group, meeting, or self")
        limit = min(max(limit, 1), 200)
        conversations, snapshot = await asyncio.gather(
            self.api.list_conversations(),
            self.api.teams_snapshot(),
        )
        csa_chats = {
            chat_id: raw
            for raw in record_rows(snapshot, "chats")
            if (chat_id := first_string(raw, "id"))
        }
        chats = []
        for raw in conversations:
            chat = parse_chat(raw)
            if chat is None:
                continue
            csa = csa_chats.get(chat.id)
            if csa is not None:
                chat.read_state = _read_state(csa.get("isRead"))
                if chat.read_state != "unknown":
                    chat.read_state_source = "csa"
            chats.append(chat)
        if kind != "all":
            chats = [chat for chat in chats if chat.kind == kind]
        if unread_only:
            chats = [chat for chat in chats if chat.read_state == "unread"]
        chats.sort(key=lambda item: item.last_message_at or "", reverse=True)
        selected = chats[:limit]
        return {
            "count": len(selected),
            "unread_only": unread_only,
            "chats": [chat.to_dict() for chat in selected],
        }

    async def read_chat(
        self,
        chat_id: str,
        *,
        limit: int = 100,
        before_ms: int | None = None,
        max_pages: int = 5,
    ) -> dict[str, object]:
        limit = min(max(limit, 1), 500)
        messages: list[Message] = []
        seen: set[str] = set()
        async for page in self.api.message_pages(
            chat_id,
            page_size=min(limit, 200),
            max_pages=max_pages,
            before_ms=before_ms,
        ):
            for raw in page:
                message = parse_message(raw, chat_id)
                key = message.id or json.dumps(raw, sort_keys=True, default=str)
                if key in seen:
                    continue
                seen.add(key)
                messages.append(message)
                if len(messages) >= limit:
                    break
            if len(messages) >= limit:
                break
        messages.sort(key=_message_time)
        return {
            "chat_id": chat_id,
            "count": len(messages),
            "messages": [message.to_dict() for message in messages],
        }

    async def list_teams(self) -> dict[str, object]:
        teams: list[Team] = []
        snapshot = await self.api.teams_snapshot()
        for raw in record_rows(snapshot, "teams"):
            team_id = first_string(raw, "id", "teamId")
            if not team_id:
                continue
            if raw.get("isDeleted") is True:
                continue
            teams.append(
                Team(
                    id=team_id,
                    name=first_string(raw, "displayName", "name") or "Unknown team",
                )
            )
        teams.sort(key=lambda team: team.name.casefold())
        return {"count": len(teams), "teams": [team.to_dict() for team in teams]}

    async def list_channels(self, team_id: str, *, unread_only: bool = False) -> dict[str, object]:
        snapshot = await self.api.teams_snapshot()
        selected = next(
            (
                team
                for team in record_rows(snapshot, "teams")
                if first_string(team, "id", "teamId") == team_id
            ),
            None,
        )
        if selected is None:
            return {
                "team_id": team_id,
                "count": 0,
                "unread_only": unread_only,
                "channels": [],
            }
        channels: list[Channel] = []
        for item in record_rows(selected, "channels"):
            if item.get("isDeleted") is True:
                continue
            channel_id = first_string(item, "id", "channelId", "threadId")
            if not channel_id:
                continue
            read_state = _read_state(item.get("isMessageRead"))
            important_state = _read_state(item.get("isImportantMessageRead"))
            channel = Channel(
                id=channel_id,
                team_id=team_id,
                name=first_string(item, "name", "displayName", "topic") or "Unknown channel",
                description=first_string(item, "description"),
                read_state=read_state,
                important_message_read_state=important_state,
                read_state_source=(
                    "csa"
                    if read_state != "unknown" or important_state != "unknown"
                    else "unavailable"
                ),
            )
            if not unread_only or channel.read_state == "unread":
                channels.append(channel)
        return {
            "team_id": team_id,
            "count": len(channels),
            "unread_only": unread_only,
            "channels": [c.to_dict() for c in channels],
        }

    async def read_channel_thread(
        self,
        team_id: str,
        channel_id: str,
        root_message_id: str,
        *,
        reply_limit: int = 100,
    ) -> dict[str, object]:
        raw = await self.api.channel_replies(
            team_id, channel_id, root_message_id, limit=min(max(reply_limit, 1), 100)
        )
        replies = _thread_replies(raw, channel_id, root_message_id)
        return {
            "team_id": team_id,
            "channel_id": channel_id,
            "root_message_id": root_message_id,
            "reply_count": len(replies),
            "replies": [message.to_dict() for message in replies],
        }

    async def read_channel_threads(
        self,
        team_id: str,
        channel_id: str,
        *,
        thread_limit: int = 25,
        reply_limit: int = 50,
    ) -> dict[str, object]:
        thread_limit = min(max(thread_limit, 1), 50)
        raw = await self.api.channel_messages(team_id, channel_id, limit=thread_limit)
        parsed = [parse_message(item, channel_id) for item in record_rows(raw, "messages", "value")]
        roots = [
            message
            for message in parsed
            if message.root_message_id is None and message.parent_message_id is None
        ][:thread_limit]
        semaphore = asyncio.Semaphore(4)

        async def load(root: Message) -> Thread:
            async with semaphore:
                raw_replies = await self.api.channel_replies(
                    team_id, channel_id, root.id, limit=min(max(reply_limit, 1), 100)
                )
            return Thread(root=root, replies=_thread_replies(raw_replies, channel_id, root.id))

        threads = await asyncio.gather(*(load(root) for root in roots))
        threads.sort(key=lambda thread: _message_time(thread.root))
        return {
            "team_id": team_id,
            "channel_id": channel_id,
            "thread_count": len(threads),
            "threads": [thread.to_dict() for thread in threads],
        }

    async def search_messages(
        self, query: str, *, limit: int = 25, offset: int = 0
    ) -> dict[str, object]:
        query = query.strip()
        if not query or len(query) > MAX_SEARCH_QUERY:
            raise ValueError(f"query must be 1-{MAX_SEARCH_QUERY} characters")
        limit = min(max(limit, 1), 50)
        offset = max(offset, 0)
        raw, snapshot = await asyncio.gather(
            self.api.search_messages(query, size=limit, offset=offset),
            self.api.teams_snapshot(),
        )
        team_of_channel = {
            channel_id: team_id
            for team in record_rows(snapshot, "teams")
            if (team_id := first_string(team, "id", "teamId"))
            for channel in record_rows(team, "channels")
            if (channel_id := first_string(channel, "id", "channelId", "threadId"))
        }
        result_set = next(
            (
                rows
                for entity_set in record_rows(as_record(raw).get("EntitySets"))
                for rows in record_rows(entity_set.get("ResultSets"))
            ),
            {},
        )
        hits = []
        for item in record_rows(result_set.get("Results")):
            hit = parse_search_hit(item)
            if hit is None:
                continue
            if hit.channel_id:
                hit.team_id = team_of_channel.get(hit.channel_id)
            hits.append(hit)
        total = result_set.get("Total")
        return {
            "query": query,
            "offset": offset,
            "total": total if isinstance(total, int) else None,
            "count": len(hits),
            "results": [hit.to_dict() for hit in hits],
        }

    async def list_meeting_chats(
        self, *, limit: int = 50, unread_only: bool = False
    ) -> dict[str, object]:
        return await self.list_recent_chats(
            kind="meeting",
            limit=limit,
            unread_only=unread_only,
        )

    async def mark_chat_read(
        self,
        chat_id: str,
        *,
        through_message_id: str | None = None,
        through_latest: bool = False,
        confirm: bool,
    ) -> dict[str, object]:
        target = f"chat:{chat_id}"
        self.read_state_writes.authorize(target=target, confirm=confirm)
        snapshot = await self.api.teams_snapshot(force=True)
        raw = next(
            (
                item
                for item in record_rows(snapshot, "chats")
                if first_string(item, "id") == chat_id
            ),
            None,
        )
        if raw is None:
            raise TeamsMcpError("The chat was not found in the Teams snapshot.", "chat_not_found")
        boundary, current = resolve_read_boundary(
            raw,
            through_message_id=through_message_id,
            through_latest=through_latest,
        )
        if current is not None and int(boundary) <= int(current):
            return {
                "status": "already_read",
                "target": target,
                "through_message_id": boundary,
                "write_performed": False,
            }
        read_time_ms = int(time.time() * 1000)
        await self.api.set_consumption_horizon(chat_id, boundary, read_time_ms)
        return {
            "status": "marked_read",
            "target": target,
            "through_message_id": boundary,
            "read_time_ms": read_time_ms,
            "write_performed": True,
        }

    async def mark_channel_read(
        self,
        team_id: str,
        channel_id: str,
        *,
        through_message_id: str | None = None,
        through_latest: bool = False,
        confirm: bool,
    ) -> dict[str, object]:
        target = f"channel:{team_id}/{channel_id}"
        self.read_state_writes.authorize(target=target, confirm=confirm)
        snapshot = await self.api.teams_snapshot(force=True)
        team = next(
            (
                item
                for item in record_rows(snapshot, "teams")
                if first_string(item, "id", "teamId") == team_id
            ),
            None,
        )
        raw = next(
            (
                item
                for item in record_rows(team or {}, "channels")
                if first_string(item, "id", "channelId", "threadId") == channel_id
            ),
            None,
        )
        if raw is None:
            raise TeamsMcpError(
                "The channel was not found in the Teams snapshot.",
                "channel_not_found",
            )
        boundary, current = resolve_read_boundary(
            raw,
            through_message_id=through_message_id,
            through_latest=through_latest,
        )
        if current is not None and int(boundary) <= int(current):
            return {
                "status": "already_read",
                "target": target,
                "through_message_id": boundary,
                "write_performed": False,
            }
        read_time_ms = int(time.time() * 1000)
        await self.api.set_consumption_horizon(channel_id, boundary, read_time_ms)
        return {
            "status": "marked_read",
            "target": target,
            "through_message_id": boundary,
            "read_time_ms": read_time_ms,
            "write_performed": True,
        }

    async def read_meeting_chat(
        self, chat_id: str, *, limit: int = 200, before_ms: int | None = None
    ) -> dict[str, object]:
        return await self.read_chat(chat_id, limit=limit, before_ms=before_ms, max_pages=10)

    async def read_meeting_transcript(
        self,
        chat_id: str,
        *,
        max_pages: int = 20,
        max_entries: int = 2_000,
        include_raw_vtt: bool = False,
    ) -> dict[str, object]:
        max_entries = min(max(max_entries, 1), 10_000)
        artifact: dict[str, str] | None = None
        source_message_id: str | None = None
        async for page in self.api.message_pages(
            chat_id, page_size=200, max_pages=min(max(max_pages, 1), 20)
        ):
            for raw in page:
                message_type = first_string(raw, "messagetype", "messageType")
                if message_type != "RichText/Media_CallRecording":
                    continue
                content = first_string(raw, "content") or ""
                artifact = recording_artifact(content)
                if artifact:
                    source_message_id = first_string(raw, "id", "messageId")
                    break
            if artifact:
                break
        if artifact is None:
            return {
                "chat_id": chat_id,
                "status": "not_found",
                "reason": (
                    "No successful meeting-recording message with an AMS transcript was found."
                ),
                "entries": [],
            }
        raw_vtt = await self.api.transcript_vtt(artifact["transcript_url"])
        entries = parse_vtt(raw_vtt)
        truncated = len(entries) > max_entries
        entries = entries[:max_entries]
        result: dict[str, object] = {
            "chat_id": chat_id,
            "status": "available",
            "meeting_title": artifact["meeting_title"],
            "source_message_id": source_message_id,
            "entry_count": len(entries),
            "truncated": truncated,
            "entries": [entry.to_dict() for entry in entries],
            "ai_recap": {
                "status": "not_implemented",
                "reason": (
                    "AI notes/recap are separate from the transcript and no stable internal "
                    "endpoint has been validated."
                ),
            },
        }
        if include_raw_vtt:
            result["raw_vtt"] = raw_vtt
        return result

    async def collect_meeting_recaps(
        self, *, limit_chats: int = 10, max_entries_per_meeting: int = 500
    ) -> dict[str, object]:
        chats_result = await self.list_meeting_chats(limit=min(max(limit_chats, 1), 25))
        chats = chats_result["chats"]
        if not isinstance(chats, list):
            chats = []
        semaphore = asyncio.Semaphore(3)

        async def collect(chat: dict[str, Any]) -> dict[str, object]:
            async with semaphore:
                try:
                    result = await self.read_meeting_transcript(
                        str(chat["id"]), max_entries=max_entries_per_meeting
                    )
                except TeamsMcpError as exc:
                    result = {"chat_id": str(chat["id"]), "status": "error", "error": str(exc)}
            result["chat"] = chat
            return result

        artifacts = await asyncio.gather(
            *(collect(chat) for chat in chats if isinstance(chat, dict) and chat.get("id"))
        )
        return {
            "count": len(artifacts),
            "meetings": artifacts,
            "note": (
                "The tool returns meeting transcripts. Teams AI recap/notes are reported "
                "separately and are not synthesized or mislabeled."
            ),
        }

    async def send_chat_message(
        self, chat_id: str, content: str, *, confirm: bool
    ) -> dict[str, object]:
        authorized = self.writes.authorize(
            target=f"chat:{chat_id}", content=content, confirm=confirm
        )
        response = await self.api.post_chat_message(chat_id, authorized.content)
        return {
            "status": "sent",
            "target": authorized.target,
            "content_sha256": authorized.content_sha256,
            "response": response,
        }

    async def download_attachment(self, url: str) -> dict[str, object]:
        return await SharePointDownloader(self.api, self.settings).download(url)

    async def send_chat_file(
        self, chat_id: str, file_path: str, request_id: str, *, confirm: bool
    ) -> dict[str, object]:
        return await SelfFileSender(self.api, self.settings).send(
            chat_id, file_path, request_id, confirm=confirm
        )

    async def send_channel_post(
        self, team_id: str, channel_id: str, content: str, *, confirm: bool
    ) -> dict[str, object]:
        target = f"channel:{team_id}/{channel_id}"
        authorized = self.writes.authorize(target=target, content=content, confirm=confirm)
        response = await self.api.post_channel_message(team_id, channel_id, authorized.content)
        return {
            "status": "sent",
            "target": target,
            "content_sha256": authorized.content_sha256,
            "response": response,
        }

    async def reply_channel_thread(
        self,
        team_id: str,
        channel_id: str,
        root_message_id: str,
        content: str,
        *,
        confirm: bool,
    ) -> dict[str, object]:
        target = f"channel:{team_id}/{channel_id}"
        authorized = self.writes.authorize(target=target, content=content, confirm=confirm)
        response = await self.api.post_channel_message(
            team_id,
            channel_id,
            authorized.content,
            root_message_id=root_message_id,
        )
        return {
            "status": "sent",
            "target": target,
            "root_message_id": root_message_id,
            "content_sha256": authorized.content_sha256,
            "response": response,
        }

    async def _verified_own_message(self, conversation_id: str, message_id: str) -> Message:
        """Load a message and prove the signed-in user sent it and it is live.

        The Chat Service also rejects edits and deletes of other people's
        messages, but failing locally gives a stable error and avoids a
        pointless write attempt.
        """
        raw = await self.api.find_message(conversation_id, message_id)
        if raw is None:
            raise TeamsMcpError(
                "The target message was not found in this conversation.",
                "message_not_found",
            )
        message = parse_message(raw, conversation_id)
        bundle = await self.auth.get_bundle()
        if _sender_mri(message.sender_id) != _self_mri(bundle):
            raise TeamsMcpError(
                "Only messages you sent yourself can be edited or deleted.",
                "not_own_message",
            )
        if message.is_deleted:
            raise TeamsMcpError(
                "The target message has already been deleted.",
                "message_deleted",
            )
        return message

    @staticmethod
    def _channel_conversation_id(channel_id: str, root_message_id: str | None) -> str:
        return f"{channel_id};messageid={root_message_id}" if root_message_id else channel_id

    async def edit_chat_message(
        self, chat_id: str, message_id: str, content: str, *, confirm: bool
    ) -> dict[str, object]:
        target = f"chat:{chat_id}"
        authorized = self.writes.authorize_edit(
            target=target, message_id=message_id, content=content, confirm=confirm
        )
        await self._verified_own_message(chat_id, message_id)
        response = await self.api.update_message(chat_id, message_id, authorized.content)
        return {
            "status": "edited",
            "target": target,
            "message_id": message_id,
            "content_sha256": authorized.content_sha256,
            "response": response,
        }

    async def delete_chat_message(
        self, chat_id: str, message_id: str, *, confirm: bool
    ) -> dict[str, object]:
        target = f"chat:{chat_id}"
        authorized = self.writes.authorize_delete(
            target=target, message_id=message_id, confirm=confirm
        )
        await self._verified_own_message(chat_id, message_id)
        response = await self.api.delete_message(chat_id, authorized.message_id)
        return {
            "status": "deleted",
            "target": target,
            "message_id": message_id,
            "response": response,
        }

    async def edit_channel_message(
        self,
        team_id: str,
        channel_id: str,
        message_id: str,
        content: str,
        *,
        confirm: bool,
        root_message_id: str | None = None,
    ) -> dict[str, object]:
        target = f"channel:{team_id}/{channel_id}"
        authorized = self.writes.authorize_edit(
            target=target, message_id=message_id, content=content, confirm=confirm
        )
        conversation_id = self._channel_conversation_id(channel_id, root_message_id)
        await self._verified_own_message(conversation_id, message_id)
        response = await self.api.update_message(conversation_id, message_id, authorized.content)
        return {
            "status": "edited",
            "target": target,
            "message_id": message_id,
            "root_message_id": root_message_id,
            "content_sha256": authorized.content_sha256,
            "response": response,
        }

    async def delete_channel_message(
        self,
        team_id: str,
        channel_id: str,
        message_id: str,
        *,
        confirm: bool,
        root_message_id: str | None = None,
    ) -> dict[str, object]:
        target = f"channel:{team_id}/{channel_id}"
        authorized = self.writes.authorize_delete(
            target=target, message_id=message_id, confirm=confirm
        )
        conversation_id = self._channel_conversation_id(channel_id, root_message_id)
        await self._verified_own_message(conversation_id, message_id)
        response = await self.api.delete_message(conversation_id, authorized.message_id)
        return {
            "status": "deleted",
            "target": target,
            "message_id": message_id,
            "root_message_id": root_message_id,
            "response": response,
        }

    async def react_to_chat_message(
        self,
        chat_id: str,
        message_id: str,
        reaction: str,
        *,
        remove: bool = False,
        confirm: bool,
    ) -> dict[str, object]:
        target = f"chat:{chat_id}"
        reaction_key = resolve_reaction_key(reaction)
        authorized = self.writes.authorize_reaction(
            target=target,
            message_id=message_id,
            reaction_key=reaction_key,
            remove=remove,
            confirm=confirm,
        )
        response = await self.api.set_message_reaction(
            chat_id, authorized.message_id, reaction_key, remove=remove
        )
        return {
            "status": "reaction_removed" if remove else "reaction_added",
            "target": target,
            "message_id": message_id,
            "reaction": reaction_key,
            "response": response,
        }

    async def react_to_channel_message(
        self,
        team_id: str,
        channel_id: str,
        message_id: str,
        reaction: str,
        *,
        remove: bool = False,
        confirm: bool,
        root_message_id: str | None = None,
    ) -> dict[str, object]:
        target = f"channel:{team_id}/{channel_id}"
        reaction_key = resolve_reaction_key(reaction)
        authorized = self.writes.authorize_reaction(
            target=target,
            message_id=message_id,
            reaction_key=reaction_key,
            remove=remove,
            confirm=confirm,
        )
        conversation_id = self._channel_conversation_id(channel_id, root_message_id)
        response = await self.api.set_message_reaction(
            conversation_id, authorized.message_id, reaction_key, remove=remove
        )
        return {
            "status": "reaction_removed" if remove else "reaction_added",
            "target": target,
            "message_id": message_id,
            "root_message_id": root_message_id,
            "reaction": reaction_key,
            "response": response,
        }
