from __future__ import annotations

import json
import time
from collections.abc import Callable

import httpx
import pytest

from teams_mcp.api import TeamsApi, format_message_html, resolve_reaction_key
from teams_mcp.config import Settings
from teams_mcp.errors import ApiError
from teams_mcp.models import CredentialBundle


class FakeAuth:
    def __init__(self) -> None:
        self.settings = Settings()
        self.bundle = CredentialBundle(
            refresh_token="refresh",
            client_id="client",
            tenant_id="tenant",
            skype_token="skype-secret",
            skype_expires_at=time.time() + 3600,
            region="apac",
        )
        self.refresh_calls = 0

    async def get_bundle(self) -> CredentialBundle:
        return self.bundle

    async def refresh(
        self, known_bundle: CredentialBundle | None = None, *, force: bool = False
    ) -> CredentialBundle:
        del known_bundle, force
        self.refresh_calls += 1
        self.bundle.skype_token = "refreshed-secret"
        return self.bundle

    async def get_csa_token(self, *, force: bool = False) -> str:
        del force
        return "csa-secret"

    async def get_substrate_token(self, *, force: bool = False) -> str:
        del force
        return "substrate-secret"


def client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_rejects_token_delivery_to_unknown_hosts() -> None:
    bundle = FakeAuth().bundle
    with pytest.raises(ApiError, match="unknown chat host"):
        TeamsApi._validate_url("https://evil.example/v1/messages", "chat", bundle)
    with pytest.raises(ApiError, match="unknown transcript host"):
        TeamsApi._validate_url("https://evil.example/transcript", "transcript", bundle)
    with pytest.raises(ApiError, match="Substrate token to an unknown host"):
        TeamsApi._validate_url("https://evil.example/WorkingSetFiles", "substrate", bundle)


@pytest.mark.asyncio
async def test_search_posts_teams_query_to_substrate_with_bearer() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url == "https://substrate.office.com/search/api/v2/query"
        assert request.headers["Authorization"] == "Bearer substrate-secret"
        assert "Authentication" not in request.headers
        body = json.loads(request.content)
        assert body["Scenario"] == {"Name": "teams"}
        (entity,) = body["EntityRequests"]
        assert entity == {
            "EntityType": "Message",
            "ContentSources": ["Teams"],
            "Query": {"QueryString": "plan"},
            "Size": 10,
            "From": 20,
        }
        return httpx.Response(200, json={"EntitySets": []})

    async with client(handler) as http:
        api = TeamsApi(FakeAuth(), http=http)  # type: ignore[arg-type]
        assert await api.search_messages("plan", size=10, offset=20) == {"EntitySets": []}


@pytest.mark.asyncio
async def test_chat_request_uses_authentication_header() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authentication"] == "skypetoken=skype-secret"
        assert "Authorization" not in request.headers
        return httpx.Response(200, json={"conversations": []})

    auth = FakeAuth()
    async with client(handler) as http:
        api = TeamsApi(auth, http=http)  # type: ignore[arg-type]
        assert await api.list_conversations() == []


@pytest.mark.asyncio
async def test_sets_consumption_horizon_with_chat_auth_and_exact_payload() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.headers["Authentication"] == "skypetoken=skype-secret"
        assert request.url.params["name"] == "consumptionhorizon"
        assert "/users/ME/conversations/19%3Achat%40thread.v2/properties" in str(request.url)
        assert request.content == b'{"consumptionhorizon":"1700000000000;1700000000100;0"}'
        return httpx.Response(200)

    auth = FakeAuth()
    async with client(handler) as http:
        api = TeamsApi(auth, http=http)  # type: ignore[arg-type]
        assert (
            await api.set_consumption_horizon(
                "19:chat@thread.v2",
                "1700000000000",
                1700000000100,
            )
            is None
        )


@pytest.mark.asyncio
async def test_401_refreshes_once() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(401)
        assert request.headers["Authentication"] == "skypetoken=refreshed-secret"
        return httpx.Response(200, json={"conversations": []})

    auth = FakeAuth()
    async with client(handler) as http:
        api = TeamsApi(auth, http=http)  # type: ignore[arg-type]
        await api.list_conversations()
    assert auth.refresh_calls == 1
    assert attempts == 2


@pytest.mark.asyncio
async def test_csa_request_uses_resource_bearer_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer csa-secret"
        assert "X-Skypetoken" not in request.headers
        return httpx.Response(200, json={"teams": []})

    auth = FakeAuth()
    async with client(handler) as http:
        api = TeamsApi(auth, http=http)  # type: ignore[arg-type]
        assert await api.teams_snapshot() == {"teams": []}


@pytest.mark.asyncio
async def test_substrate_request_uses_only_substrate_bearer_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer substrate-secret"
        assert "Authentication" not in request.headers
        return httpx.Response(200, json={"value": []})

    auth = FakeAuth()
    async with client(handler) as http:
        api = TeamsApi(auth, http=http)  # type: ignore[arg-type]
        response = await api._json(
            "GET",
            "https://substrate.office.com/api/beta/me/WorkingSetFiles",
            "substrate",
        )
    assert response == {"value": []}


@pytest.mark.asyncio
async def test_transcript_redirect_drops_token_for_blob_storage() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "api.asm.skype.com":
            return httpx.Response(
                302,
                headers={"Location": "https://safe.blob.core.windows.net/c/vtt?s=signed"},
            )
        return httpx.Response(200, text="WEBVTT")

    auth = FakeAuth()
    async with client(handler) as http:
        api = TeamsApi(auth, http=http)  # type: ignore[arg-type]
        assert await api.transcript_vtt("https://api.asm.skype.com/v1/t") == "WEBVTT"
    assert requests[0].headers["Authorization"] == "skype_token skype-secret"
    assert "Authorization" not in requests[1].headers


def test_format_message_html_converts_newlines_to_br() -> None:
    assert format_message_html("1行目\n2行目") == "1行目<br>2行目"
    assert format_message_html("a\r\nb\rc") == "a<br>b<br>c"


def test_format_message_html_converts_markdown_link() -> None:
    assert (
        format_message_html("詳細は [ドキュメント](https://example.com/doc) を参照")
        == '詳細は <a href="https://example.com/doc">ドキュメント</a> を参照'
    )


def test_format_message_html_escapes_markup_outside_links() -> None:
    assert (
        format_message_html("<script>alert(1)</script>") == "&lt;script&gt;alert(1)&lt;/script&gt;"
    )
    assert (
        format_message_html("[a<b](https://example.com/?x=1&y=2)")
        == '<a href="https://example.com/?x=1&amp;y=2">a&lt;b</a>'
    )


def test_format_message_html_leaves_non_url_brackets_alone() -> None:
    assert format_message_html("[注] 相対リンク (docs/page)") == "[注] 相対リンク (docs/page)"


def test_format_message_html_keeps_balanced_parentheses_in_url() -> None:
    assert (
        format_message_html("[wiki](https://en.wikipedia.org/wiki/Function_(mathematics))")
        == '<a href="https://en.wikipedia.org/wiki/Function_(mathematics)">wiki</a>'
    )


_MESSAGE_URL = (
    "https://apac.ng.msg.teams.microsoft.com/v1/users/ME/conversations/"
    "19%3Achat%40thread.v2/messages/1700000000000"
)


@pytest.mark.asyncio
async def test_update_message_puts_edited_payload_with_skypeeditedid() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.headers["Authentication"] == "skypetoken=skype-secret"
        assert str(request.url) == _MESSAGE_URL
        assert json.loads(request.content) == {
            "content": "直した<br>本文",
            "messagetype": "RichText/Html",
            "contenttype": "text",
            "skypeeditedid": "1700000000000",
            "imdisplayname": "Teams User",
        }
        return httpx.Response(200, json={"edittime": "2026-12-03T00:00:00.000Z"})

    auth = FakeAuth()
    async with client(handler) as http:
        api = TeamsApi(auth, http=http)  # type: ignore[arg-type]
        result = await api.update_message("19:chat@thread.v2", "1700000000000", "直した\n本文")
    assert result == {"edittime": "2026-12-03T00:00:00.000Z"}


@pytest.mark.asyncio
async def test_delete_message_issues_delete_and_accepts_empty_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.headers["Authentication"] == "skypetoken=skype-secret"
        assert str(request.url) == _MESSAGE_URL
        return httpx.Response(204)

    auth = FakeAuth()
    async with client(handler) as http:
        api = TeamsApi(auth, http=http)  # type: ignore[arg-type]
        assert await api.delete_message("19:chat@thread.v2", "1700000000000") is None


@pytest.mark.asyncio
async def test_add_reaction_puts_emotions_property() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.headers["Authentication"] == "skypetoken=skype-secret"
        assert request.url.params["name"] == "emotions"
        assert str(request.url).startswith(_MESSAGE_URL + "/properties?")
        assert json.loads(request.content) == {
            "emotions": {"key": "like", "value": "1700000000000"}
        }
        return httpx.Response(200)

    auth = FakeAuth()
    async with client(handler) as http:
        api = TeamsApi(auth, http=http)  # type: ignore[arg-type]
        assert await api.set_message_reaction("19:chat@thread.v2", "1700000000000", "like") is None


@pytest.mark.asyncio
async def test_remove_reaction_deletes_emotions_property_with_same_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "DELETE"
        assert request.url.params["name"] == "emotions"
        assert json.loads(request.content) == {
            "emotions": {"key": "heart", "value": "1700000000000"}
        }
        return httpx.Response(200)

    auth = FakeAuth()
    async with client(handler) as http:
        api = TeamsApi(auth, http=http)  # type: ignore[arg-type]
        assert (
            await api.set_message_reaction(
                "19:chat@thread.v2", "1700000000000", "heart", remove=True
            )
            is None
        )


@pytest.mark.asyncio
async def test_find_message_uses_window_anchored_at_message_timestamp() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        # The window ends just after the target's own arrival timestamp, so
        # the target is on the first page however old the message is.
        assert request.url.params["endTime"] == "1700000000001"
        return httpx.Response(
            200,
            json={
                "messages": [
                    {"id": "1699999999999"},
                    {"id": "1700000000000", "content": "x"},
                ]
            },
        )

    auth = FakeAuth()
    async with client(handler) as http:
        api = TeamsApi(auth, http=http)  # type: ignore[arg-type]
        found = await api.find_message("19:chat@thread.v2", "1700000000000")
    assert found == {"id": "1700000000000", "content": "x"}


@pytest.mark.asyncio
async def test_find_message_returns_none_when_window_has_no_match() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"messages": [{"id": "1699999999999"}]})

    auth = FakeAuth()
    async with client(handler) as http:
        api = TeamsApi(auth, http=http)  # type: ignore[arg-type]
        assert await api.find_message("19:chat@thread.v2", "1700000000000") is None
    # The arrival-anchored window is tried first; the wider fallbacks only
    # run after it misses, and none of them may invent a match.
    assert requests[0].url.params["endTime"] == "1700000000001"
    assert len(requests) > 1


class _RangedListing:
    """Model of the Chat Service message listing used by find_message tests.

    The time-ranged listing is keyed on a per-message index time that moves
    when the message is updated after sending, while the unfiltered listing
    always returns every message. ``indexed_ms`` stands in for that index
    time; the payloads themselves carry no trace of it.
    """

    def __init__(self) -> None:
        self.entries: list[tuple[int, dict[str, object]]] = []
        self.requests: list[httpx.Request] = []

    def add(self, indexed_ms: int, raw: dict[str, object]) -> None:
        self.entries.append((indexed_ms, raw))

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        params = request.url.params
        if "startTime" in params or "endTime" in params:
            start = int(params.get("startTime", "0"))
            end = int(params.get("endTime", "99999999999999"))
            visible = [raw for ms, raw in self.entries if start <= ms < end]
        else:
            visible = [raw for _, raw in self.entries]
        visible.sort(key=lambda raw: str(raw["id"]), reverse=True)
        return httpx.Response(200, json={"messages": visible})


@pytest.mark.asyncio
async def test_find_message_finds_message_moved_out_of_arrival_window() -> None:
    # The target was sent at 1700000000000 and later updated, which moved
    # its index time to 1700000500000: the window ending at its arrival no
    # longer contains it, but the forward window from its arrival does.
    listing = _RangedListing()
    listing.add(1699999999999, {"id": "1699999999999"})
    listing.add(1700000500000, {"id": "1700000000000", "content": "edited"})

    auth = FakeAuth()
    async with client(listing.handler) as http:
        api = TeamsApi(auth, http=http)  # type: ignore[arg-type]
        found = await api.find_message("19:chat@thread.v2", "1700000000000")
    assert found == {"id": "1700000000000", "content": "edited"}
    starts = [r.url.params.get("startTime") for r in listing.requests]
    assert "1700000000000" in starts


@pytest.mark.asyncio
async def test_find_message_falls_back_to_unfiltered_scan() -> None:
    # A message missing from the time-ranged listing entirely must still be
    # found through the unfiltered listing, where it remains visible.
    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if "startTime" in params or "endTime" in params:
            return httpx.Response(200, json={"messages": []})
        return httpx.Response(200, json={"messages": [{"id": "1700000000000", "content": "x"}]})

    auth = FakeAuth()
    async with client(handler) as http:
        api = TeamsApi(auth, http=http)  # type: ignore[arg-type]
        found = await api.find_message("19:chat@thread.v2", "1700000000000")
    assert found == {"id": "1700000000000", "content": "x"}


@pytest.mark.asyncio
async def test_find_message_falls_back_to_recent_scan_for_non_numeric_ids() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if "endTime" not in request.url.params:
            return httpx.Response(
                200,
                json={
                    "messages": [{"id": "1700000000001"}],
                    "_metadata": {
                        "backwardLink": (
                            "/v1/users/ME/conversations/19%3Achat%40thread.v2/messages"
                            "?startTime=1&endTime=1700000000001&pageSize=200"
                        )
                    },
                },
            )
        return httpx.Response(200, json={"messages": [{"id": "abc123", "content": "x"}]})

    auth = FakeAuth()
    async with client(handler) as http:
        api = TeamsApi(auth, http=http)  # type: ignore[arg-type]
        found = await api.find_message("19:chat@thread.v2", "abc123")
    assert found == {"id": "abc123", "content": "x"}


def test_resolve_reaction_key_accepts_names_emoji_and_ids() -> None:
    assert resolve_reaction_key("like") == "like"
    assert resolve_reaction_key("Heart") == "heart"
    assert resolve_reaction_key("👍") == "like"
    assert resolve_reaction_key("❤️") == "heart"
    assert resolve_reaction_key("😆") == "laugh"
    assert resolve_reaction_key("1f525_fire") == "1f525_fire"


def test_resolve_reaction_key_rejects_bare_names_and_empty() -> None:
    with pytest.raises(ValueError, match="reaction must be"):
        resolve_reaction_key("horse")
    with pytest.raises(ValueError, match="reaction must be"):
        resolve_reaction_key("  ")
