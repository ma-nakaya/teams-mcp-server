from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator
from html import escape
from typing import Any, Literal
from urllib.parse import quote, urljoin, urlsplit
from uuid import uuid4

import httpx

from .auth import AuthManager
from .config import Settings, new_http_client
from .errors import ApiError
from .models import CredentialBundle

Route = Literal["chat", "csa", "substrate", "transcript", "public"]
_CHAT_HOST = re.compile(r"^(amer|emea|apac)\.ng\.msg\.teams\.microsoft\.com$")
_TRANSCRIPT_HOST_SUFFIXES = (
    ".asm.skype.com",
    ".asyncgw.teams.microsoft.com",
    ".teams.microsoft.com",
)
_UNAUTHENTICATED_DOWNLOAD_SUFFIXES = (
    ".blob.core.windows.net",
    ".azureedge.net",
    ".azurefd.net",
)


def _host_matches(host: str, suffixes: tuple[str, ...]) -> bool:
    return any(host == suffix.removeprefix(".") or host.endswith(suffix) for suffix in suffixes)


_MARKDOWN_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://(?:[^\s()]|\([^\s()]*\))+)\)")


def format_message_html(content: str) -> str:
    """Render plain text as Teams RichText/Html.

    The whole body is HTML-escaped first so message text can never inject
    markup; then Markdown links become anchors and newlines become <br>.
    URLs are matched after escaping, so an ``&`` in a URL stays ``&amp;``,
    which is the correct form inside an href attribute.
    """
    escaped = escape(content.replace("\r\n", "\n").replace("\r", "\n"))
    linked = _MARKDOWN_LINK.sub(
        lambda match: f'<a href="{match.group(2)}">{match.group(1)}</a>', escaped
    )
    return linked.replace("\n", "<br>")


_REACTION_ALIASES = {
    "like": "like",
    "👍": "like",
    "heart": "heart",
    "❤️": "heart",
    "❤": "heart",
    "laugh": "laugh",
    "😆": "laugh",
    "surprised": "surprised",
    "😮": "surprised",
    "sad": "sad",
    "😢": "sad",
    "angry": "angry",
    "😡": "angry",
}
# Non-standard reactions use the Teams emoji ID form: one or more hex unicode
# segments followed by a name, e.g. "1f525_fire". A bare name such as "horse"
# is not a valid ID and would render as a broken image, so it is rejected.
_EMOJI_ID = re.compile(r"[0-9a-f]{4,6}(?:_[0-9a-f]{4,6})*_[a-z][a-z0-9]*")


def resolve_reaction_key(reaction: str) -> str:
    """Resolve a reaction name or emoji to the Teams emoji ID the API expects.

    Accepts the standard reaction names (``like``, ``heart``, ``laugh``,
    ``surprised``, ``sad``, ``angry``), their emoji characters, or an explicit
    Teams emoji ID such as ``1f525_fire``.
    """
    cleaned = reaction.strip().replace("\ufe0f", "")
    alias = _REACTION_ALIASES.get(cleaned) or _REACTION_ALIASES.get(cleaned.lower())
    if alias is not None:
        return alias
    if _EMOJI_ID.fullmatch(cleaned):
        return cleaned
    raise ValueError(
        "reaction must be a standard reaction name (like, heart, laugh, surprised, "
        "sad, angry), its emoji, or a Teams emoji ID such as 1f525_fire"
    )


def _request_id(response: httpx.Response) -> str | None:
    for name in ("x-ms-request-id", "request-id", "x-request-id", "client-request-id"):
        value = response.headers.get(name)
        if value:
            return str(value)[:200]
    return None


class TeamsApi:
    def __init__(
        self,
        auth: AuthManager,
        settings: Settings | None = None,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self.auth = auth
        self.settings = settings or auth.settings
        self._http = http
        self._owned_http: httpx.AsyncClient | None = None
        self._snapshot_cache: tuple[float, dict[str, Any]] | None = None

    async def __aenter__(self) -> TeamsApi:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owned_http is not None:
            await self._owned_http.aclose()
            self._owned_http = None

    def client(self) -> httpx.AsyncClient:
        """Return the shared HTTP client (injected, or created on first use)."""
        if self._http is not None:
            return self._http
        if self._owned_http is None:
            self._owned_http = new_http_client(self.settings)
        return self._owned_http

    @staticmethod
    def _chat_base(bundle: CredentialBundle) -> str:
        if bundle.region not in {"amer", "emea", "apac"}:
            raise ApiError("The stored Teams region is invalid.", "region_invalid")
        return f"https://{bundle.region}.ng.msg.teams.microsoft.com/v1"

    @staticmethod
    def _validate_url(url: str, route: Route, bundle: CredentialBundle | None = None) -> None:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or parsed.username or parsed.password:
            raise ApiError("Refusing a non-HTTPS or credential-bearing URL.", "url_rejected")
        if route == "chat":
            if not _CHAT_HOST.fullmatch(host):
                raise ApiError(
                    "Refusing to send a Teams token to an unknown chat host.", "host_rejected"
                )
            if bundle is not None and host != urlsplit(TeamsApi._chat_base(bundle)).hostname:
                raise ApiError(
                    "The chat URL does not match the authenticated region.", "region_mismatch"
                )
        elif route == "csa":
            if host != "teams.microsoft.com":
                raise ApiError(
                    "Refusing to send a Teams token to an unknown CSA host.", "host_rejected"
                )
        elif route == "substrate":
            if host != "substrate.office.com":
                raise ApiError(
                    "Refusing to send a Substrate token to an unknown host.",
                    "host_rejected",
                )
        elif route == "transcript":
            if host != "teams.microsoft.com" and not _host_matches(host, _TRANSCRIPT_HOST_SUFFIXES):
                raise ApiError(
                    "Refusing to send a Teams token to an unknown transcript host.", "host_rejected"
                )
        elif route == "public":
            if not _host_matches(host, _UNAUTHENTICATED_DOWNLOAD_SUFFIXES):
                raise ApiError("Refusing an unknown transcript redirect host.", "host_rejected")

    @staticmethod
    def _headers(
        route: Route,
        bundle: CredentialBundle | None,
        *,
        resource_token: str | None = None,
    ) -> dict[str, str]:
        if route == "public":
            return {}
        if bundle is None:
            raise ApiError("Authenticated route called without credentials.", "auth_internal")
        if route == "chat":
            return {"Authentication": f"skypetoken={bundle.skype_token}"}
        if route in {"csa", "substrate"}:
            if resource_token is None:
                raise ApiError("Resource route called without its bearer token.", "auth_internal")
            return {"Authorization": f"Bearer {resource_token}"}
        return {"Authorization": f"skype_token {bundle.skype_token}"}

    async def _request(
        self,
        method: str,
        url: str,
        route: Route,
        *,
        json_body: object | None = None,
        retry_auth: bool = True,
    ) -> httpx.Response:
        bundle = None if route == "public" else await self.auth.get_bundle()
        resource_token: str | None = None
        if route == "csa":
            resource_token = await self.auth.get_csa_token()
        elif route == "substrate":
            resource_token = await self.auth.get_substrate_token()
        self._validate_url(url, route, bundle)
        headers = self._headers(route, bundle, resource_token=resource_token)
        if json_body is not None:
            headers["Content-Type"] = "application/json"

        for attempt in range(4):
            try:
                response = await self.client().request(
                    method,
                    url,
                    headers=headers,
                    json=json_body,
                )
            except httpx.HTTPError as exc:
                if attempt < 3:
                    await asyncio.sleep(0.2 * 2**attempt)
                    continue
                raise ApiError(
                    "Teams request failed at the network layer.", "network_error"
                ) from exc

            if len(response.content) > self.settings.max_response_bytes:
                raise ApiError(
                    "Teams response exceeded the configured size limit.", "response_too_large"
                )
            if response.status_code == 401 and retry_auth and bundle is not None:
                if route == "csa":
                    resource_token = await self.auth.get_csa_token(force=True)
                elif route == "substrate":
                    resource_token = await self.auth.get_substrate_token(force=True)
                else:
                    bundle = await self.auth.refresh(bundle, force=True)
                headers = self._headers(route, bundle, resource_token=resource_token)
                if json_body is not None:
                    headers["Content-Type"] = "application/json"
                retry_auth = False
                continue
            if response.status_code == 429 and attempt < 3:
                retry_after = response.headers.get("Retry-After", "1")
                try:
                    delay = min(max(float(retry_after), 0.1), 30.0)
                except ValueError:
                    delay = 1.0
                await asyncio.sleep(delay)
                continue
            if response.status_code >= 500 and attempt < 3:
                await asyncio.sleep(0.2 * 2**attempt)
                continue
            if response.is_redirect and route in {"transcript", "public"}:
                return response
            if not response.is_success:
                raise ApiError(
                    f"Teams returned HTTP {response.status_code}.",
                    f"http_{response.status_code}",
                    status_code=response.status_code,
                    request_id=_request_id(response),
                )
            return response
        raise ApiError("Teams request failed after retries.", "max_retries")

    async def _json(
        self,
        method: str,
        url: str,
        route: Route,
        *,
        json_body: object | None = None,
    ) -> object:
        response = await self._request(method, url, route, json_body=json_body)
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except json.JSONDecodeError as exc:
            raise ApiError("Teams returned malformed JSON.", "invalid_json") from exc

    async def user_properties(self) -> dict[str, Any]:
        bundle = await self.auth.get_bundle()
        value = await self._json("GET", f"{self._chat_base(bundle)}/users/ME/properties", "chat")
        return value if isinstance(value, dict) else {}

    async def list_conversations(self, page_size: int = 500) -> list[dict[str, Any]]:
        bundle = await self.auth.get_bundle()
        size = min(max(page_size, 1), 500)
        url = (
            f"{self._chat_base(bundle)}/users/ME/conversations"
            f"?view=msnp24Equivalent&pageSize={size}"
        )
        value = await self._json("GET", url, "chat")
        if not isinstance(value, dict) or not isinstance(value.get("conversations"), list):
            return []
        return [item for item in value["conversations"] if isinstance(item, dict)]

    async def set_consumption_horizon(
        self,
        conversation_id: str,
        last_read_message_id: str,
        read_time_ms: int,
    ) -> object:
        bundle = await self.auth.get_bundle()
        encoded = quote(conversation_id, safe="")
        value = await self._json(
            "PUT",
            (
                f"{self._chat_base(bundle)}/users/ME/conversations/{encoded}/properties"
                "?name=consumptionhorizon"
            ),
            "chat",
            json_body={
                "consumptionhorizon": f"{last_read_message_id};{read_time_ms};0",
            },
        )
        self._snapshot_cache = None
        return value

    async def message_pages(
        self,
        conversation_id: str,
        *,
        page_size: int = 100,
        max_pages: int = 1,
        before_ms: int | None = None,
        start_ms: int | None = None,
    ) -> AsyncIterator[list[dict[str, Any]]]:
        bundle = await self.auth.get_bundle()
        encoded = quote(conversation_id, safe="")
        size = min(max(page_size, 1), 200)
        if before_ms is None and start_ms is None:
            url = (
                f"{self._chat_base(bundle)}/users/ME/conversations/"
                f"{encoded}/messages?pageSize={size}"
            )
        else:
            start = max(start_ms, 1) if start_ms is not None else 1
            query = f"startTime={start}&pageSize={size}"
            if before_ms is not None:
                query = f"startTime={start}&endTime={max(before_ms, 1)}&pageSize={size}"
            url = f"{self._chat_base(bundle)}/users/ME/conversations/{encoded}/messages?{query}"
        seen: set[str] = set()
        for _ in range(min(max(max_pages, 1), 20)):
            if url in seen:
                break
            seen.add(url)
            value = await self._json("GET", url, "chat")
            if not isinstance(value, dict):
                break
            messages = value.get("messages")
            yield (
                [item for item in messages if isinstance(item, dict)]
                if isinstance(messages, list)
                else []
            )
            metadata = value.get("_metadata")
            backward = metadata.get("backwardLink") if isinstance(metadata, dict) else None
            if not isinstance(backward, str) or not backward:
                break
            url = urljoin(self._chat_base(bundle), backward)
            self._validate_url(url, "chat", bundle)

    async def teams_snapshot(self, *, force: bool = False) -> dict[str, Any]:
        cached = self._snapshot_cache
        if not force and cached is not None and cached[0] > time.monotonic():
            return cached[1]
        value = await self._json(
            "GET",
            (
                "https://teams.microsoft.com/api/csa/api/v1/teams/users/me"
                "?isPrefetch=false&enableMembershipSummary=true"
            ),
            "csa",
        )
        if not isinstance(value, dict):
            raise ApiError("Teams CSA returned an invalid snapshot.", "snapshot_invalid")
        self._snapshot_cache = (time.monotonic() + 60, value)
        return value

    async def search_messages(self, query: str, *, size: int, offset: int) -> object:
        """Search the signed-in user's Teams messages through substrate search."""
        return await self._json(
            "POST",
            "https://substrate.office.com/search/api/v2/query",
            "substrate",
            json_body={
                "EntityRequests": [
                    {
                        "EntityType": "Message",
                        "ContentSources": ["Teams"],
                        "Query": {"QueryString": query},
                        "Size": size,
                        "From": offset,
                    }
                ],
                "Cvid": str(uuid4()),
                "LogicalId": str(uuid4()),
                "Scenario": {"Name": "teams"},
            },
        )

    async def channel_messages(self, team_id: str, channel_id: str, *, limit: int = 50) -> object:
        del team_id
        messages: list[dict[str, Any]] = []
        async for page in self.message_pages(
            channel_id,
            page_size=min(max(limit, 1), 200),
            max_pages=3,
        ):
            messages.extend(page)
            if len(messages) >= limit:
                break
        return messages[:limit]

    async def channel_replies(
        self,
        team_id: str,
        channel_id: str,
        root_message_id: str,
        *,
        limit: int = 50,
    ) -> object:
        del team_id
        conversation_id = f"{channel_id};messageid={root_message_id}"
        messages: list[dict[str, Any]] = []
        async for page in self.message_pages(
            conversation_id,
            page_size=min(max(limit + 1, 1), 200),
            max_pages=3,
        ):
            messages.extend(page)
            if len(messages) >= limit + 1:
                break
        return messages[: limit + 1]

    async def post_chat_message(self, conversation_id: str, content: str) -> object:
        bundle = await self.auth.get_bundle()
        encoded = quote(conversation_id, safe="")
        now_ms = str(int(time.time() * 1000))
        return await self._json(
            "POST",
            f"{self._chat_base(bundle)}/users/ME/conversations/{encoded}/messages",
            "chat",
            json_body={
                "content": format_message_html(content),
                "messagetype": "RichText/Html",
                "contenttype": "text",
                "clientmessageid": now_ms,
                "imdisplayname": bundle.display_name,
                "properties": {"importance": "", "subject": None},
            },
        )

    async def post_channel_message(
        self,
        team_id: str,
        channel_id: str,
        content: str,
        *,
        root_message_id: str | None = None,
    ) -> object:
        del team_id
        conversation_id = (
            f"{channel_id};messageid={root_message_id}" if root_message_id else channel_id
        )
        return await self.post_chat_message(conversation_id, content)

    async def _scan_pages(
        self,
        pages: AsyncIterator[list[dict[str, Any]]],
        message_id: str,
    ) -> dict[str, Any] | None:
        async for page in pages:
            for item in page:
                if str(item.get("id") or "") == message_id:
                    return item
        return None

    async def find_message(
        self,
        conversation_id: str,
        message_id: str,
        *,
        max_pages: int = 20,
    ) -> dict[str, Any] | None:
        """Return the raw message with this ID, or None when it does not exist.

        Chat Service message IDs are the message's arrival time in
        milliseconds, so a numeric ID anchors a history window ending at that
        timestamp: the target is the newest message in the window and is found
        directly, however old it is.

        That window alone is not reliable: once a message has been updated
        after it was sent (an edit, for example), the time-ranged listing no
        longer returns it in the window ending at its arrival time, even
        though the message is still there and still appears in the unfiltered
        listing. (Observed on a real account both for an edited message and
        for one long unedited message; in both cases the window held far
        fewer messages than one page, so paging depth was not the cause.)
        A numeric ID therefore falls back to a forward window covering every
        position the message could have moved to — from its arrival until
        now — and finally to a bounded scan of the unfiltered listing, the
        same view the read paths use. Non-numeric IDs use that scan directly.
        """
        if message_id.isascii() and message_id.isdigit():
            arrival_ms = int(message_id)
            found = await self._scan_pages(
                self.message_pages(
                    conversation_id,
                    page_size=200,
                    max_pages=3,
                    before_ms=arrival_ms + 1,
                ),
                message_id,
            )
            if found is not None:
                return found
            now_ms = int(time.time() * 1000)
            if now_ms > arrival_ms:
                found = await self._scan_pages(
                    self.message_pages(
                        conversation_id,
                        page_size=200,
                        max_pages=max_pages,
                        start_ms=arrival_ms,
                        before_ms=now_ms + 1,
                    ),
                    message_id,
                )
                if found is not None:
                    return found
        return await self._scan_pages(
            self.message_pages(
                conversation_id,
                page_size=200,
                max_pages=max_pages,
            ),
            message_id,
        )

    async def update_message(
        self,
        conversation_id: str,
        message_id: str,
        content: str,
    ) -> object:
        bundle = await self.auth.get_bundle()
        encoded = quote(conversation_id, safe="")
        encoded_id = quote(message_id, safe="")
        return await self._json(
            "PUT",
            (f"{self._chat_base(bundle)}/users/ME/conversations/{encoded}/messages/{encoded_id}"),
            "chat",
            json_body={
                "content": format_message_html(content),
                "messagetype": "RichText/Html",
                "contenttype": "text",
                "skypeeditedid": message_id,
                "imdisplayname": bundle.display_name,
            },
        )

    async def delete_message(self, conversation_id: str, message_id: str) -> object:
        bundle = await self.auth.get_bundle()
        encoded = quote(conversation_id, safe="")
        encoded_id = quote(message_id, safe="")
        return await self._json(
            "DELETE",
            (f"{self._chat_base(bundle)}/users/ME/conversations/{encoded}/messages/{encoded_id}"),
            "chat",
        )

    async def set_message_reaction(
        self,
        conversation_id: str,
        message_id: str,
        reaction_key: str,
        *,
        remove: bool = False,
    ) -> object:
        bundle = await self.auth.get_bundle()
        encoded = quote(conversation_id, safe="")
        encoded_id = quote(message_id, safe="")
        return await self._json(
            "DELETE" if remove else "PUT",
            (
                f"{self._chat_base(bundle)}/users/ME/conversations/{encoded}"
                f"/messages/{encoded_id}/properties?name=emotions"
            ),
            "chat",
            json_body={"emotions": {"key": reaction_key, "value": message_id}},
        )

    async def transcript_vtt(self, url: str) -> str:
        response = await self._request("GET", url, "transcript")
        redirects = 0
        while response.is_redirect and redirects < 2:
            location = response.headers.get("Location")
            if not location:
                raise ApiError("Transcript redirect had no destination.", "redirect_invalid")
            url = urljoin(url, location)
            host = (urlsplit(url).hostname or "").lower()
            route: Route = (
                "transcript" if _host_matches(host, _TRANSCRIPT_HOST_SUFFIXES) else "public"
            )
            self._validate_url(url, route)
            response = await self._request("GET", url, route)
            redirects += 1
        if response.is_redirect:
            raise ApiError("Too many transcript redirects.", "redirect_limit")
        return response.text
