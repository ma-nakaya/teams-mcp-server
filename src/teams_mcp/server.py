from __future__ import annotations

from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ToolAnnotations

from .api import TeamsApi
from .auth import AuthManager
from .config import Settings, configure_logging
from .files import file_tool_result
from .service import TeamsService

settings = Settings()
auth = AuthManager(settings)
api = TeamsApi(auth, settings)
service = TeamsService(auth, api, settings)

READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)
# Reads remote content but creates a local file, so it is not marked read-only.
DOWNLOAD = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=True,
)
WRITE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=True,
)

mcp = FastMCP(
    "Teams (local, no Graph)",
    instructions=(
        "Local Microsoft Teams access through unsupported Teams web APIs. "
        "teams_auth_status refreshes an expired session when possible; only request a new sign-in "
        "when it returns usable=false and reauthentication_required=true. "
        "Never request or expose auth tokens. Writes are disabled by default and require an "
        "allowlisted target plus confirm=true. Reading content never marks it read. Read-state "
        "changes use a separate disabled-by-default gate and an explicit message boundary."
    ),
)


@mcp.tool(annotations=READ_ONLY)
async def teams_auth_status() -> dict[str, object]:
    """期限切れなら安全に自動更新し、利用可能な認証状態だけを返します。"""
    return await service.auth_status()


@mcp.tool(annotations=READ_ONLY)
async def list_recent_chats(
    kind: Literal["all", "direct", "group", "meeting", "self"] = "all",
    limit: int = 50,
    unread_only: bool = False,
) -> dict[str, object]:
    """既読状態つきでDM、グループ、会議チャットを一覧化します。"""
    return await service.list_recent_chats(
        kind=kind,
        limit=limit,
        unread_only=unread_only,
    )


@mcp.tool(annotations=READ_ONLY)
async def read_chat(
    chat_id: str,
    limit: int = 100,
    before_ms: int | None = None,
) -> dict[str, object]:
    """DMまたはグループチャットのメッセージ本文を読みます。"""
    return await service.read_chat(chat_id, limit=limit, before_ms=before_ms)


@mcp.tool(annotations=READ_ONLY)
async def search_messages(query: str, limit: int = 25, offset: int = 0) -> dict[str, object]:
    """チャットとチャネルのメッセージをキーワードで検索します。

    チャットの結果は chat_id を read_chat へ、チャネルの結果は team_id、channel_id、
    root_message_id を read_channel_thread へ渡して前後を読めます。既読は変えません。
    """
    return await service.search_messages(query, limit=limit, offset=offset)


@mcp.tool(annotations=READ_ONLY)
async def list_teams() -> dict[str, object]:
    """参加中のチームを一覧化します。"""
    return await service.list_teams()


@mcp.tool(annotations=READ_ONLY)
async def list_channels(team_id: str, unread_only: bool = False) -> dict[str, object]:
    """既読状態つきで指定チームのチャネルを一覧化します。"""
    return await service.list_channels(team_id, unread_only=unread_only)


@mcp.tool(annotations=READ_ONLY)
async def read_channel_threads(
    team_id: str,
    channel_id: str,
    thread_limit: int = 25,
    reply_limit: int = 50,
) -> dict[str, object]:
    """チャネルの親投稿と返信をスレッド構造で読みます。"""
    return await service.read_channel_threads(
        team_id,
        channel_id,
        thread_limit=thread_limit,
        reply_limit=reply_limit,
    )


@mcp.tool(annotations=READ_ONLY)
async def read_channel_thread(
    team_id: str,
    channel_id: str,
    root_message_id: str,
    reply_limit: int = 100,
) -> dict[str, object]:
    """指定したチャネル親投稿への返信を読みます。"""
    return await service.read_channel_thread(
        team_id,
        channel_id,
        root_message_id,
        reply_limit=reply_limit,
    )


@mcp.tool(annotations=READ_ONLY)
async def list_meeting_chats(
    limit: int = 50,
    unread_only: bool = False,
) -> dict[str, object]:
    """既読状態つきで会議チャットを一覧化します。"""
    return await service.list_meeting_chats(limit=limit, unread_only=unread_only)


@mcp.tool(annotations=READ_ONLY)
async def read_meeting_chat(
    chat_id: str,
    limit: int = 200,
    before_ms: int | None = None,
) -> dict[str, object]:
    """会議チャットのメッセージを読みます。"""
    return await service.read_meeting_chat(chat_id, limit=limit, before_ms=before_ms)


@mcp.tool(annotations=READ_ONLY)
async def read_meeting_transcript(
    chat_id: str,
    max_entries: int = 2_000,
    include_raw_vtt: bool = False,
) -> dict[str, object]:
    """会議チャット内の録画メタデータからVTT文字起こしを取得します。"""
    return await service.read_meeting_transcript(
        chat_id,
        max_entries=max_entries,
        include_raw_vtt=include_raw_vtt,
    )


@mcp.tool(annotations=READ_ONLY)
async def collect_meeting_recaps(
    limit_chats: int = 10,
    max_entries_per_meeting: int = 500,
) -> dict[str, object]:
    """最近の会議の文字起こしを収集します。AIリキャップとの区別も返します。"""
    return await service.collect_meeting_recaps(
        limit_chats=limit_chats,
        max_entries_per_meeting=max_entries_per_meeting,
    )


@mcp.tool(annotations=READ_ONLY)
async def collect_meeting_artifacts(
    limit_chats: int = 10,
    max_entries_per_meeting: int = 500,
) -> dict[str, object]:
    """collect_meeting_recapsの意味が明確な別名です。"""
    return await service.collect_meeting_recaps(
        limit_chats=limit_chats,
        max_entries_per_meeting=max_entries_per_meeting,
    )


@mcp.tool(annotations=DOWNLOAD)
async def download_attachment(url: str) -> Annotated[CallToolResult, dict[str, object]]:
    """Teams の添付 (SharePoint/OneDrive の url) をローカルへ保存します。

    read_chat などが返す attachments[].url を渡します。GET だけを行い、Teams 側は
    変更しません。保存先は TEAMS_DOWNLOAD_DIR で、既存ファイルは上書きしません。
    """
    return await file_tool_result(service.download_attachment(url))


@mcp.tool(annotations=WRITE)
async def mark_chat_read(
    chat_id: str,
    through_message_id: str | None = None,
    through_latest: bool = False,
    confirm: bool = False,
) -> dict[str, object]:
    """許可済みチャットを指定メッセージまで既読にします。自動既読は行いません。"""
    return await service.mark_chat_read(
        chat_id,
        through_message_id=through_message_id,
        through_latest=through_latest,
        confirm=confirm,
    )


@mcp.tool(annotations=WRITE)
async def mark_channel_read(
    team_id: str,
    channel_id: str,
    through_message_id: str | None = None,
    through_latest: bool = False,
    confirm: bool = False,
) -> dict[str, object]:
    """許可済みチャネルを指定メッセージまで既読にします。自動既読は行いません。"""
    return await service.mark_channel_read(
        team_id,
        channel_id,
        through_message_id=through_message_id,
        through_latest=through_latest,
        confirm=confirm,
    )


@mcp.tool(annotations=WRITE)
async def send_chat_file(
    chat_id: str,
    file_path: str,
    request_id: str,
    confirm: bool = False,
) -> Annotated[CallToolResult, dict[str, object]]:
    """Send a local PDF to the authenticated self chat only; requires confirm=true.

    Use a UUID request_id for this one operation and reuse it after uncertainty.
    Never retry an uncertain send with a new ID. No read state is changed.
    """
    return await file_tool_result(
        service.send_chat_file(chat_id, file_path, request_id, confirm=confirm)
    )


@mcp.tool(annotations=WRITE)
async def send_chat_message(
    chat_id: str,
    content: str,
    confirm: bool = False,
) -> dict[str, object]:
    """許可済みDM/チャットへ送信します。confirm=trueが必須です。"""
    return await service.send_chat_message(chat_id, content, confirm=confirm)


@mcp.tool(annotations=WRITE)
async def send_channel_post(
    team_id: str,
    channel_id: str,
    content: str,
    confirm: bool = False,
) -> dict[str, object]:
    """許可済みチャネルへ親投稿を送信します。confirm=trueが必須です。"""
    return await service.send_channel_post(team_id, channel_id, content, confirm=confirm)


@mcp.tool(annotations=WRITE)
async def reply_channel_thread(
    team_id: str,
    channel_id: str,
    root_message_id: str,
    content: str,
    confirm: bool = False,
) -> dict[str, object]:
    """許可済みチャネルスレッドへ返信します。confirm=trueが必須です。"""
    return await service.reply_channel_thread(
        team_id,
        channel_id,
        root_message_id,
        content,
        confirm=confirm,
    )


@mcp.tool(annotations=WRITE)
async def edit_chat_message(
    chat_id: str,
    message_id: str,
    content: str,
    confirm: bool = False,
) -> dict[str, object]:
    """自分の送信メッセージの本文を書き換えます。confirm=trueが必須です。

    編集できるのは自分が送信したメッセージだけです。message_id は read_chat が
    返す id を渡します。本文は送信時と同じ形式に整形されます。
    """
    return await service.edit_chat_message(chat_id, message_id, content, confirm=confirm)


@mcp.tool(annotations=WRITE)
async def delete_chat_message(
    chat_id: str,
    message_id: str,
    confirm: bool = False,
) -> dict[str, object]:
    """自分の送信メッセージを削除します。confirm=trueが必須です。

    削除は取り消せません。削除できるのは自分が送信したメッセージだけです。
    message_id は read_chat が返す id を渡します。
    """
    return await service.delete_chat_message(chat_id, message_id, confirm=confirm)


@mcp.tool(annotations=WRITE)
async def edit_channel_message(
    team_id: str,
    channel_id: str,
    message_id: str,
    content: str,
    root_message_id: str | None = None,
    confirm: bool = False,
) -> dict[str, object]:
    """チャネルで自分の送信メッセージの本文を書き換えます。confirm=trueが必須です。

    編集できるのは自分が送信したメッセージだけです。返信を編集する場合は
    root_message_id に親投稿の id も渡します。本文は送信時と同じ形式に整形されます。
    """
    return await service.edit_channel_message(
        team_id,
        channel_id,
        message_id,
        content,
        confirm=confirm,
        root_message_id=root_message_id,
    )


@mcp.tool(annotations=WRITE)
async def delete_channel_message(
    team_id: str,
    channel_id: str,
    message_id: str,
    root_message_id: str | None = None,
    confirm: bool = False,
) -> dict[str, object]:
    """チャネルで自分の送信メッセージを削除します。confirm=trueが必須です。

    削除は取り消せません。削除できるのは自分が送信したメッセージだけです。
    返信を削除する場合は root_message_id に親投稿の id も渡します。
    """
    return await service.delete_channel_message(
        team_id,
        channel_id,
        message_id,
        confirm=confirm,
        root_message_id=root_message_id,
    )


@mcp.tool(annotations=WRITE)
async def react_to_chat_message(
    chat_id: str,
    message_id: str,
    reaction: str,
    remove: bool = False,
    confirm: bool = False,
) -> dict[str, object]:
    """チャットのメッセージに自分のリアクションを付けます。confirm=trueが必須です。

    reaction は標準名(like、heart、laugh、surprised、sad、angry)、その絵文字、
    または Teams の絵文字 ID(例: 1f525_fire)を渡します。remove=true で外します。
    他人のメッセージにも付けられます。
    """
    return await service.react_to_chat_message(
        chat_id,
        message_id,
        reaction,
        remove=remove,
        confirm=confirm,
    )


@mcp.tool(annotations=WRITE)
async def react_to_channel_message(
    team_id: str,
    channel_id: str,
    message_id: str,
    reaction: str,
    root_message_id: str | None = None,
    remove: bool = False,
    confirm: bool = False,
) -> dict[str, object]:
    """チャネルのメッセージに自分のリアクションを付けます。confirm=trueが必須です。

    reaction は標準名(like、heart、laugh、surprised、sad、angry)、その絵文字、
    または Teams の絵文字 ID(例: 1f525_fire)を渡します。remove=true で外します。
    返信へのリアクションでは root_message_id に親投稿の id も渡します。
    """
    return await service.react_to_channel_message(
        team_id,
        channel_id,
        message_id,
        reaction,
        remove=remove,
        confirm=confirm,
        root_message_id=root_message_id,
    )


def main() -> None:
    configure_logging(settings.log_level)
    settings.validate()
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
