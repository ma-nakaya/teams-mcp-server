from __future__ import annotations

import pytest

from teams_mcp.server import mcp


@pytest.mark.asyncio
async def test_expected_mcp_tools_are_registered() -> None:
    tools = await mcp.list_tools()
    names = {tool.name for tool in tools}
    assert {
        "list_recent_chats",
        "read_chat",
        "search_messages",
        "list_teams",
        "list_channels",
        "read_channel_threads",
        "read_channel_thread",
        "list_meeting_chats",
        "read_meeting_chat",
        "read_meeting_transcript",
        "collect_meeting_recaps",
        "mark_chat_read",
        "mark_channel_read",
        "send_chat_message",
        "send_chat_file",
        "send_channel_post",
        "reply_channel_thread",
        "edit_chat_message",
        "delete_chat_message",
        "edit_channel_message",
        "delete_channel_message",
        "react_to_chat_message",
        "react_to_channel_message",
    } <= names
    by_name = {tool.name: tool for tool in tools}
    assert by_name["read_chat"].annotations is not None
    assert by_name["read_chat"].annotations.readOnlyHint is True
    assert by_name["search_messages"].annotations is not None
    assert by_name["search_messages"].annotations.readOnlyHint is True
    assert by_name["send_chat_message"].annotations is not None
    assert by_name["send_chat_message"].annotations.destructiveHint is True
    for name in (
        "edit_chat_message",
        "delete_chat_message",
        "edit_channel_message",
        "delete_channel_message",
        "react_to_chat_message",
        "react_to_channel_message",
    ):
        assert by_name[name].annotations is not None
        assert by_name[name].annotations.readOnlyHint is False
        assert by_name[name].annotations.destructiveHint is True
        assert by_name[name].inputSchema["properties"]["confirm"]["default"] is False
    assert set(by_name["edit_chat_message"].inputSchema["required"]) == {
        "chat_id",
        "message_id",
        "content",
    }
    assert set(by_name["delete_channel_message"].inputSchema["required"]) == {
        "team_id",
        "channel_id",
        "message_id",
    }
    assert by_name["mark_chat_read"].annotations is not None
    assert by_name["mark_chat_read"].annotations.readOnlyHint is False
    assert by_name["mark_chat_read"].annotations.destructiveHint is True


@pytest.mark.asyncio
async def test_download_tool_is_registered_as_non_destructive() -> None:
    tool = next(tool for tool in await mcp.list_tools() if tool.name == "download_attachment")
    assert tool.annotations is not None
    assert tool.annotations.destructiveHint is False
    assert tool.annotations.readOnlyHint is False
    assert set(tool.inputSchema["required"]) == {"url"}


@pytest.mark.asyncio
async def test_self_attachment_tool_requires_a_request_id_and_confirmation() -> None:
    tool = next(tool for tool in await mcp.list_tools() if tool.name == "send_chat_file")
    assert tool.annotations is not None
    assert tool.annotations.readOnlyHint is False
    assert tool.annotations.destructiveHint is True
    assert tool.annotations.idempotentHint is False
    assert set(tool.inputSchema["required"]) == {"chat_id", "file_path", "request_id"}
    assert tool.inputSchema["properties"]["confirm"]["default"] is False
