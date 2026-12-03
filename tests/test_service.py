from __future__ import annotations

import base64
import json
import re
import time
from typing import Any

import httpx
import pytest

from teams_mcp.api import TeamsApi
from teams_mcp.config import Settings
from teams_mcp.errors import TeamsMcpError, WriteRejectedError
from teams_mcp.models import CredentialBundle
from teams_mcp.service import TeamsService

SELF_UUID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
OTHER_UUID = "87654321-4321-4321-4321-cba987654321"


def _synthetic_token() -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"skypeid": f"orgid:{SELF_UUID}"}).encode()
    ).decode()
    return f"synthetic-header.{payload.rstrip('=')}.synthetic-signature"


def _raw_message(message_id: str, sender_uuid: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": message_id,
        "from": (
            f"https://apac.ng.msg.teams.microsoft.com/v1/users/ME/contacts/8:orgid:{sender_uuid}"
        ),
        "messagetype": "RichText/Html",
        "content": "<p>body</p>",
        "composetime": "1",
        **extra,
    }


class FakeAuth:
    settings = Settings()

    def __init__(self) -> None:
        self.bundle = CredentialBundle(
            refresh_token="refresh",
            client_id="client",
            tenant_id="tenant",
            skype_token=_synthetic_token(),
            skype_expires_at=time.time() + 3600,
            region="apac",
        )

    async def get_bundle(self) -> CredentialBundle:
        return self.bundle

    async def ensure_status(self) -> dict[str, object]:
        return {"authenticated": True, "usable": True}


class FakeApi:
    def __init__(self) -> None:
        self.read_state_writes: list[tuple[str, str, int]] = []
        self.search_calls: list[tuple[str, int, int]] = []
        self.findable: dict[tuple[str, str], dict[str, Any]] = {}
        self.updates: list[tuple[str, str, str]] = []
        self.deletes: list[tuple[str, str]] = []
        self.reactions: list[tuple[str, str, str, bool]] = []

    async def find_message(self, conversation_id: str, message_id: str) -> dict[str, Any] | None:
        return self.findable.get((conversation_id, message_id))

    async def update_message(self, conversation_id: str, message_id: str, content: str) -> object:
        self.updates.append((conversation_id, message_id, content))
        return {"edittime": "2026-12-03T00:00:00.000Z"}

    async def delete_message(self, conversation_id: str, message_id: str) -> object:
        self.deletes.append((conversation_id, message_id))
        return None

    async def set_message_reaction(
        self,
        conversation_id: str,
        message_id: str,
        reaction_key: str,
        *,
        remove: bool = False,
    ) -> object:
        self.reactions.append((conversation_id, message_id, reaction_key, remove))
        return None

    async def list_conversations(self, page_size: int = 500) -> list[dict[str, Any]]:
        del page_size
        return [
            {
                "id": "19:direct",
                "threadProperties": {"memberCount": "2"},
                "lastMessage": {"content": "<p>hello</p>", "composetime": "2"},
            },
            {
                "id": "19:meeting_abc@thread.v2",
                "threadProperties": {"topic": "Weekly"},
                "lastMessage": {"content": "meeting", "composetime": "3"},
            },
            {
                "id": "19:channel",
                "threadProperties": {"groupId": "team-1", "spaceThreadTopic": "Team One"},
            },
        ]

    async def message_pages(self, *_: object, **__: object) -> Any:
        yield [
            {
                "id": "recording",
                "messagetype": "RichText/Media_CallRecording",
                "content": (
                    '<RecordingStatus status="Success" />'
                    '<OriginalName v="Weekly" />'
                    '<item type="amsTranscript" uri="https://api.asm.skype.com/vtt" />'
                ),
            }
        ]

    async def transcript_vtt(self, url: str) -> str:
        assert url == "https://api.asm.skype.com/vtt"
        return "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n<v Alice>Hello</v>\n"

    async def teams_snapshot(self, *, force: bool = False) -> dict[str, object]:
        del force
        return {
            "chats": [
                {
                    "id": "19:direct",
                    "isRead": False,
                    "consumptionHorizon": {"originalArrivalTime": 1},
                    "lastMessage": {"id": "2"},
                },
                {
                    "id": "19:meeting_abc@thread.v2",
                    "isRead": True,
                    "consumptionHorizon": {"originalArrivalTime": 3},
                    "lastMessage": {"id": "3"},
                },
            ],
            "teams": [
                {
                    "id": "team-1",
                    "displayName": "Team One",
                    "channels": [
                        {
                            "id": "channel-1",
                            "displayName": "General",
                            "description": "General channel",
                            "isMessageRead": False,
                            "isImportantMessageRead": True,
                            "consumptionHorizon": {"originalArrivalTime": 1},
                            "lastMessage": {"id": "2"},
                        }
                    ],
                }
            ],
        }

    async def set_consumption_horizon(
        self,
        conversation_id: str,
        last_read_message_id: str,
        read_time_ms: int,
    ) -> object:
        self.read_state_writes.append((conversation_id, last_read_message_id, read_time_ms))
        return None

    async def channel_messages(self, *_: object, **__: object) -> object:
        return [
            {"id": "root-1", "content": "Root", "composetime": "1"},
            {
                "id": "reply-in-root-list",
                "content": "Reply",
                "rootMessageId": "root-1",
            },
        ]

    async def channel_replies(self, *_: object, **__: object) -> object:
        return [
            {
                "id": "reply-1",
                "content": "Reply",
                "rootMessageId": "root-1",
                "composetime": "2",
            }
        ]

    async def search_messages(self, query: str, *, size: int, offset: int) -> object:
        self.search_calls.append((query, size, offset))
        return {
            "EntitySets": [
                {
                    "ResultSets": [
                        {
                            "Total": 2,
                            "Results": [
                                {
                                    "HitHighlightedSummary": "see <c0>plan</c0>",
                                    "Source": {
                                        "ClientConversationId": "19:direct",
                                        "From": {"EmailAddress": {"Name": "Alice"}},
                                        "DateTimeSent": "2026-11-25T01:00:00Z",
                                        "HasAttachments": True,
                                    },
                                },
                                {
                                    "HitHighlightedSummary": "plan update",
                                    "Source": {
                                        "ClientConversationId": "channel-1;messageid=1700",
                                        "ChannelName": "General",
                                        "TeamName": "Team One",
                                        "From": {"EmailAddress": {"Name": "Bob"}},
                                    },
                                },
                                {"Source": {}},
                            ],
                        }
                    ]
                }
            ]
        }


def service() -> TeamsService:
    return TeamsService(FakeAuth(), FakeApi())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_search_returns_ids_that_read_tools_accept() -> None:
    api = FakeApi()
    result = await TeamsService(FakeAuth(), api).search_messages(  # type: ignore[arg-type]
        "  plan  ", limit=500, offset=-3
    )
    assert api.search_calls == [("plan", 50, 0)]
    assert result["total"] == 2
    assert result["count"] == 2
    chat, channel = result["results"]  # type: ignore[misc]
    assert chat == {
        "kind": "chat",
        "chat_id": "19:direct",
        "team_id": None,
        "channel_id": None,
        "root_message_id": None,
        "team_name": None,
        "channel_name": None,
        "sender_display_name": "Alice",
        "sent_at": "2026-11-25T01:00:00Z",
        "summary": "see plan",
        "has_attachments": True,
    }
    assert channel["kind"] == "channel"
    assert channel["chat_id"] is None
    assert channel["team_id"] == "team-1"
    assert channel["channel_id"] == "channel-1"
    assert channel["root_message_id"] == "1700"
    assert channel["channel_name"] == "General"


@pytest.mark.asyncio
async def test_search_rejects_empty_or_oversized_queries() -> None:
    for query in ("   ", "x" * 501):
        with pytest.raises(ValueError, match="query"):
            await service().search_messages(query)


@pytest.mark.asyncio
async def test_auth_status_reports_usable_session() -> None:
    assert await service().auth_status() == {"authenticated": True, "usable": True}


@pytest.mark.asyncio
async def test_lists_meeting_chats_and_teams_separately() -> None:
    subject = service()
    meetings = await subject.list_meeting_chats()
    teams = await subject.list_teams()
    assert meetings["count"] == 1
    assert meetings["chats"][0]["id"] == "19:meeting_abc@thread.v2"  # type: ignore[index]
    assert meetings["chats"][0]["read_state"] == "read"  # type: ignore[index]
    assert teams == {"count": 1, "teams": [{"id": "team-1", "name": "Team One"}]}


@pytest.mark.asyncio
async def test_filters_unread_chats_using_csa_state() -> None:
    chats = await service().list_recent_chats(unread_only=True)
    assert chats["count"] == 1
    assert chats["unread_only"] is True
    assert chats["chats"][0]["id"] == "19:direct"  # type: ignore[index]
    assert chats["chats"][0]["read_state"] == "unread"  # type: ignore[index]
    assert chats["chats"][0]["read_state_source"] == "csa"  # type: ignore[index]


@pytest.mark.asyncio
async def test_lists_channels_from_csa_snapshot() -> None:
    channels = await service().list_channels("team-1")
    assert channels == {
        "team_id": "team-1",
        "count": 1,
        "unread_only": False,
        "channels": [
            {
                "id": "channel-1",
                "team_id": "team-1",
                "name": "General",
                "description": "General channel",
                "read_state": "unread",
                "important_message_read_state": "read",
                "read_state_source": "csa",
            }
        ],
    }


@pytest.mark.asyncio
async def test_filters_unread_channels_using_csa_state() -> None:
    channels = await service().list_channels("team-1", unread_only=True)
    assert channels["count"] == 1
    assert channels["unread_only"] is True
    assert channels["channels"][0]["read_state"] == "unread"  # type: ignore[index]


def read_state_settings(*targets: str) -> Settings:
    return Settings(
        read_state_writes_enabled=True,
        read_state_allowlist=frozenset(targets),
    )


@pytest.mark.asyncio
async def test_marks_chat_read_to_explicit_latest_boundary() -> None:
    api = FakeApi()
    subject = TeamsService(
        FakeAuth(),
        api,  # type: ignore[arg-type]
        read_state_settings("chat:19:direct"),
    )
    result = await subject.mark_chat_read(
        "19:direct",
        through_latest=True,
        confirm=True,
    )
    assert result["status"] == "marked_read"
    assert result["through_message_id"] == "2"
    assert result["write_performed"] is True
    assert api.read_state_writes[0][0:2] == ("19:direct", "2")


@pytest.mark.asyncio
async def test_does_not_move_chat_read_horizon_backwards() -> None:
    api = FakeApi()
    subject = TeamsService(
        FakeAuth(),
        api,  # type: ignore[arg-type]
        read_state_settings("chat:19:direct"),
    )
    result = await subject.mark_chat_read(
        "19:direct",
        through_message_id="1",
        confirm=True,
    )
    assert result["status"] == "already_read"
    assert result["write_performed"] is False
    assert api.read_state_writes == []


@pytest.mark.asyncio
async def test_marks_channel_read_with_separate_allowlist_target() -> None:
    api = FakeApi()
    subject = TeamsService(
        FakeAuth(),
        api,  # type: ignore[arg-type]
        read_state_settings("channel:team-1/channel-1"),
    )
    result = await subject.mark_channel_read(
        "team-1",
        "channel-1",
        through_message_id="2",
        confirm=True,
    )
    assert result["status"] == "marked_read"
    assert api.read_state_writes[0][0:2] == ("channel-1", "2")


@pytest.mark.asyncio
async def test_read_state_write_requires_exactly_one_boundary() -> None:
    api = FakeApi()
    subject = TeamsService(
        FakeAuth(),
        api,  # type: ignore[arg-type]
        read_state_settings("chat:19:direct"),
    )
    with pytest.raises(TeamsMcpError, match="exactly one"):
        await subject.mark_chat_read("19:direct", confirm=True)
    with pytest.raises(TeamsMcpError, match="exactly one"):
        await subject.mark_chat_read(
            "19:direct",
            through_message_id="2",
            through_latest=True,
            confirm=True,
        )
    assert api.read_state_writes == []


@pytest.mark.asyncio
async def test_builds_channel_thread_without_duplicate_reply_roots() -> None:
    result = await service().read_channel_threads("team-1", "channel-1")
    assert result["thread_count"] == 1
    thread = result["threads"][0]  # type: ignore[index]
    assert thread["root"]["id"] == "root-1"
    assert [reply["id"] for reply in thread["replies"]] == ["reply-1"]


@pytest.mark.asyncio
async def test_reads_transcript_and_keeps_ai_recap_separate() -> None:
    result = await service().read_meeting_transcript("19:meeting_abc@thread.v2")
    assert result["status"] == "available"
    assert result["entries"] == [
        {
            "speaker": "Alice",
            "start_time": "00:00:01.000",
            "end_time": "00:00:02.000",
            "text": "Hello",
        }
    ]
    assert result["ai_recap"]["status"] == "not_implemented"  # type: ignore[index]


def write_settings(*targets: str) -> Settings:
    return Settings(writes_enabled=True, write_allowlist=frozenset(targets))


def write_service(api: FakeApi, *targets: str) -> TeamsService:
    return TeamsService(FakeAuth(), api, write_settings(*targets))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_edits_own_chat_message() -> None:
    api = FakeApi()
    api.findable[("19:direct", "100")] = _raw_message("100", SELF_UUID)
    subject = write_service(api, "chat:19:direct")
    result = await subject.edit_chat_message("19:direct", "100", " fixed ", confirm=True)
    assert result["status"] == "edited"
    assert result["message_id"] == "100"
    assert api.updates == [("19:direct", "100", "fixed")]


@pytest.mark.asyncio
async def test_edit_rejects_other_users_message_before_writing() -> None:
    api = FakeApi()
    api.findable[("19:direct", "100")] = _raw_message("100", OTHER_UUID)
    subject = write_service(api, "chat:19:direct")
    with pytest.raises(TeamsMcpError, match="Only messages you sent") as excinfo:
        await subject.edit_chat_message("19:direct", "100", "fixed", confirm=True)
    assert excinfo.value.code == "not_own_message"
    assert api.updates == []


@pytest.mark.asyncio
async def test_edit_missing_message_reports_not_found() -> None:
    api = FakeApi()
    subject = write_service(api, "chat:19:direct")
    with pytest.raises(TeamsMcpError, match="not found") as excinfo:
        await subject.edit_chat_message("19:direct", "404", "fixed", confirm=True)
    assert excinfo.value.code == "message_not_found"
    assert api.updates == []


@pytest.mark.asyncio
async def test_deletes_own_chat_message() -> None:
    api = FakeApi()
    api.findable[("19:direct", "100")] = _raw_message("100", SELF_UUID)
    subject = write_service(api, "chat:19:direct")
    result = await subject.delete_chat_message("19:direct", "100", confirm=True)
    assert result["status"] == "deleted"
    assert api.deletes == [("19:direct", "100")]


@pytest.mark.asyncio
async def test_delete_rejects_other_users_and_already_deleted() -> None:
    api = FakeApi()
    api.findable[("19:direct", "100")] = _raw_message("100", OTHER_UUID)
    api.findable[("19:direct", "101")] = _raw_message(
        "101", SELF_UUID, properties={"deletetime": "1700000000000"}
    )
    subject = write_service(api, "chat:19:direct")
    with pytest.raises(TeamsMcpError, match="Only messages you sent"):
        await subject.delete_chat_message("19:direct", "100", confirm=True)
    with pytest.raises(TeamsMcpError, match="already been deleted") as excinfo:
        await subject.delete_chat_message("19:direct", "101", confirm=True)
    assert excinfo.value.code == "message_deleted"
    assert api.deletes == []


@pytest.mark.asyncio
async def test_message_writes_require_allowlist_and_confirmation() -> None:
    api = FakeApi()
    api.findable[("19:direct", "100")] = _raw_message("100", SELF_UUID)
    subject = write_service(api, "chat:19:direct")
    with pytest.raises(WriteRejectedError, match="confirm=true"):
        await subject.delete_chat_message("19:direct", "100", confirm=False)
    with pytest.raises(WriteRejectedError, match="not allowlisted"):
        await subject.edit_chat_message("19:other", "100", "fixed", confirm=True)
    assert api.updates == []
    assert api.deletes == []


class _LiveAuth:
    """Auth double usable by both TeamsApi and TeamsService."""

    settings = Settings()

    def __init__(self) -> None:
        self.bundle = CredentialBundle(
            refresh_token="refresh",
            client_id="client",
            tenant_id="tenant",
            skype_token=_synthetic_token(),
            skype_expires_at=time.time() + 3600,
            region="apac",
        )

    async def get_bundle(self) -> CredentialBundle:
        return self.bundle

    async def refresh(
        self, known_bundle: CredentialBundle | None = None, *, force: bool = False
    ) -> CredentialBundle:
        del known_bundle, force
        return self.bundle

    async def get_csa_token(self, *, force: bool = False) -> str:
        del force
        return "csa-secret"

    async def get_substrate_token(self, *, force: bool = False) -> str:
        del force
        return "substrate-secret"


class _ChatServiceStore:
    """In-memory model of the Chat Service behind the edit-then-delete bug.

    Updating a message moves its index time in the time-ranged listing, so
    the window ending at its arrival time stops returning it, while the
    unfiltered listing keeps returning it — the behaviour observed on a
    real account, where deleting an edited message reported
    message_not_found.
    """

    EDIT_SHIFT_MS = 60_000

    def __init__(self, raw: dict[str, Any]) -> None:
        self.raw = raw
        self.indexed_ms = int(str(raw["id"]))
        self.deleted = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        message_match = re.search(r"/messages/(\d+)$", path)
        if request.method == "GET" and path.endswith("/messages"):
            params = request.url.params
            if "startTime" in params or "endTime" in params:
                start = int(params.get("startTime", "0"))
                end = int(params.get("endTime", "99999999999999"))
                visible = [self.raw] if start <= self.indexed_ms < end else []
            else:
                visible = [self.raw]
            return httpx.Response(200, json={"messages": visible})
        if request.method == "PUT" and message_match:
            body = json.loads(request.content)
            self.raw = {**self.raw, "content": body["content"]}
            self.indexed_ms += self.EDIT_SHIFT_MS
            return httpx.Response(200, json={})
        if request.method == "DELETE" and message_match:
            self.deleted = True
            return httpx.Response(200, json={})
        return httpx.Response(404)


@pytest.mark.asyncio
async def test_edit_then_delete_with_real_api_listing() -> None:
    message_id = "1700000000000"
    store = _ChatServiceStore(_raw_message(message_id, SELF_UUID))
    auth = _LiveAuth()
    transport = httpx.MockTransport(store.handler)
    async with httpx.AsyncClient(transport=transport) as http:
        api = TeamsApi(auth, http=http)  # type: ignore[arg-type]
        subject = TeamsService(auth, api, write_settings("chat:48:notes"))  # type: ignore[arg-type]
        edited = await subject.edit_chat_message("48:notes", message_id, "edited", confirm=True)
        assert edited["status"] == "edited"
        deleted = await subject.delete_chat_message("48:notes", message_id, confirm=True)
        assert deleted["status"] == "deleted"
    assert store.deleted


@pytest.mark.asyncio
async def test_reaction_add_and_remove_resolve_keys() -> None:
    api = FakeApi()
    subject = write_service(api, "chat:19:direct")
    added = await subject.react_to_chat_message("19:direct", "100", "👍", confirm=True)
    assert added["status"] == "reaction_added"
    assert added["reaction"] == "like"
    removed = await subject.react_to_chat_message(
        "19:direct", "100", "heart", remove=True, confirm=True
    )
    assert removed["status"] == "reaction_removed"
    assert api.reactions == [
        ("19:direct", "100", "like", False),
        ("19:direct", "100", "heart", True),
    ]
    with pytest.raises(ValueError, match="reaction must be"):
        await subject.react_to_chat_message("19:direct", "100", "horse", confirm=True)


@pytest.mark.asyncio
async def test_channel_edit_and_delete_use_thread_conversation_for_replies() -> None:
    api = FakeApi()
    thread_id = "channel-1;messageid=root-1"
    api.findable[(thread_id, "200")] = _raw_message("200", SELF_UUID)
    api.findable[("channel-1", "root-1")] = _raw_message("root-1", SELF_UUID)
    subject = write_service(api, "channel:team-1/channel-1")
    edited = await subject.edit_channel_message(
        "team-1", "channel-1", "200", "fixed", confirm=True, root_message_id="root-1"
    )
    assert edited["status"] == "edited"
    assert api.updates == [(thread_id, "200", "fixed")]
    deleted = await subject.delete_channel_message("team-1", "channel-1", "root-1", confirm=True)
    assert deleted["status"] == "deleted"
    assert api.deletes == [("channel-1", "root-1")]


@pytest.mark.asyncio
async def test_channel_reaction_targets_thread_conversation() -> None:
    api = FakeApi()
    subject = write_service(api, "channel:team-1/channel-1")
    result = await subject.react_to_channel_message(
        "team-1",
        "channel-1",
        "200",
        "1f525_fire",
        confirm=True,
        root_message_id="root-1",
    )
    assert result["reaction"] == "1f525_fire"
    assert api.reactions == [("channel-1;messageid=root-1", "200", "1f525_fire", False)]
