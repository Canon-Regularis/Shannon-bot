"""Discord's REST API on loopback, for discord.py's real HTTP client to talk to. Issue #215.

Holds one server with its channels, threads and messages, and writes down every request. It keeps
the rules the gateway is written around: an archived thread takes no edit that leaves it archived,
and a token Discord does not know is answered 401. Whatever it has no route for is a 404, and is
written down like the rest, so a request nobody expected is seen.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest
from aiohttp import test_utils, web
from discord.http import Route

TOKEN = "not-a-real-token"
GUILD = 1
TEXT = 0
PUBLIC_THREAD = 11
FORUM = 15

_BOT = {"id": "1", "username": "shannon", "discriminator": "0", "avatar": None}


@dataclass(frozen=True, slots=True)
class Asked:
    method: str
    path: str
    body: Any


class DiscordApi:
    def __init__(self) -> None:
        self.token = TOKEN
        self.asked: list[Asked] = []
        self.guilds: set[int] = {GUILD}
        self.channels: dict[int, dict[str, Any]] = {}
        self.messages: dict[int, dict[str, Any]] = {}
        # A status a path answers with, whatever is asked of it.
        self.refuses: dict[str, int] = {}
        # Answers a path gives once each, before it goes back to its own.
        self.first: dict[str, list[web.Response]] = {}
        # Paths that answer nothing until their event is set.
        self.holds: dict[str, asyncio.Event] = {}
        # Paths that send the start of an answer, and the rest when their event is set.
        self.stalls: dict[str, asyncio.Event] = {}
        self._last_id = 1000
        app = web.Application()
        app.router.add_route("*", "/api/v10/{tail:.*}", self._answer)
        self.server = test_utils.TestServer(app)

    def channel(self, channel_id: int, *, kind: int = TEXT) -> int:
        self.channels[channel_id] = {
            "id": str(channel_id),
            "type": kind,
            "guild_id": str(GUILD),
            "name": "pull-requests",
            "position": 0,
            "permission_overwrites": [],
            "parent_id": None,
            "nsfw": False,
            "available_tags": [],
            "flags": 0,
        }
        return channel_id

    def thread(self, thread_id: int, *, parent: int, name: str = "a thread", **meta: bool) -> int:
        self.channels[thread_id] = {
            "id": str(thread_id),
            "type": PUBLIC_THREAD,
            "guild_id": str(GUILD),
            "parent_id": str(parent),
            "owner_id": "1",
            "name": name,
            "message_count": 0,
            "member_count": 1,
            "rate_limit_per_user": 0,
            "flags": 0,
            "thread_metadata": {
                "archived": False,
                "locked": False,
                "auto_archive_duration": 10080,
                "archive_timestamp": "2026-08-11T10:00:00+00:00",
                **meta,
            },
        }
        return thread_id

    def shut(self, thread_id: int) -> tuple[bool, bool]:
        """Whether the thread is archived, and whether it is locked."""
        meta = self.channels[thread_id]["thread_metadata"]
        return meta["archived"], meta["locked"]

    def _next_id(self) -> int:
        self._last_id += 1
        return self._last_id

    def _message(self, channel_id: int, body: Mapping[str, Any]) -> dict[str, Any]:
        message_id = self._next_id()
        self.messages[message_id] = {
            "id": str(message_id),
            "channel_id": str(channel_id),
            "author": _BOT,
            "content": body.get("content") or "",
            "timestamp": "2026-08-11T10:00:00+00:00",
            "edited_timestamp": None,
            "tts": False,
            "mention_everyone": False,
            "mentions": [],
            "mention_roles": [],
            "attachments": [],
            "embeds": [],
            "pinned": False,
            "type": 0,
            "flags": body.get("flags") or 0,
            "components": [],
        }
        return self.messages[message_id]

    async def _answer(self, request: web.Request) -> web.StreamResponse:
        tail = request.match_info["tail"]
        raw = await request.read()
        body = json.loads(raw) if raw else None
        self.asked.append(Asked(request.method, tail, body))
        if tail in self.holds:
            await self.holds[tail].wait()
        if tail in self.stalls:
            slow = web.StreamResponse(headers={"Content-Type": "application/json"})
            await slow.prepare(request)
            await slow.write(b"{")
            await self.stalls[tail].wait()
            await slow.write(b"}")
            return slow
        if self.first.get(tail):
            return self.first[tail].pop(0)
        if request.headers.get("Authorization") != f"Bot {self.token}":
            return _json({"message": "401: Unauthorized", "code": 0}, 401)
        if tail in self.refuses:
            return _json({"message": "refused", "code": 0}, self.refuses[tail])
        if tail == "users/@me":
            return _json(_BOT)
        if tail == "oauth2/applications/@me":
            return _json(_application())
        return self._about(request.method, tail.split("/"), body or {})

    def _about(self, method: str, path: list[str], body: dict[str, Any]) -> web.Response:
        match path:
            case ["applications", _, "commands"]:
                # The slash commands a bot has when it starts, and it was given none here.
                return _json([])
            case ["guilds", guild_id] if int(guild_id) in self.guilds:
                return _json({"id": guild_id, "name": "a server", "owner_id": "2"})
            case ["channels", channel_id] if int(channel_id) in self.channels:
                return self._channel(method, int(channel_id), body)
            case ["channels", channel_id, "threads"] if int(channel_id) in self.channels:
                return self._open(int(channel_id), body)
            case ["channels", channel_id, "messages"] if int(channel_id) in self.channels:
                return _json(self._message(int(channel_id), body))
            case ["channels", _, "messages", message_id] if int(message_id) in self.messages:
                message = self.messages[int(message_id)]
                if method == "PATCH":
                    message["content"] = body.get("content") or ""
                return _json(message)
            case _:
                return _json({"message": "Unknown", "code": 10003}, 404)

    def _channel(self, method: str, channel_id: int, body: dict[str, Any]) -> web.Response:
        channel = self.channels[channel_id]
        if method == "DELETE":
            del self.channels[channel_id]
        elif method == "PATCH":
            meta = channel["thread_metadata"]
            if meta["archived"] and body.get("archived") is not False:
                return _json({"message": "Thread is archived", "code": 50083}, 400)
            meta.update({key: body[key] for key in ("archived", "locked") if key in body})
            channel["name"] = body.get("name", channel["name"])
        return _json(channel)

    def _open(self, channel_id: int, body: dict[str, Any]) -> web.Response:
        thread_id = self.thread(self._next_id(), parent=channel_id, name=body["name"])
        opened = dict(self.channels[thread_id])
        if "message" in body:
            opened["message"] = self._message(thread_id, body["message"])
        return _json(opened, 201)


def _application() -> dict[str, Any]:
    return {
        "id": "1",
        "name": "shannon",
        "description": "",
        "icon": None,
        "summary": "",
        "bot_public": False,
        "bot_require_code_grant": False,
        "verify_key": "",
        "flags": 0,
        "owner": _BOT,
    }


def _json(
    payload: object, status: int = 200, headers: Mapping[str, str] | None = None
) -> web.Response:
    """discord.py reads a body as JSON only when its content type is exactly this, no charset."""
    return web.Response(
        body=json.dumps(payload).encode(),
        status=status,
        headers={"Content-Type": "application/json", **(headers or {})},
    )


def answering(status: int, **headers: str) -> web.Response:
    """A plain answer with this status, and with each header named as `x_ratelimit_scope` is."""
    return _json(
        {"message": "said so", "code": 0},
        status,
        {name.replace("_", "-"): value for name, value in headers.items()},
    )


def limited(wait: float, *, scope: str = "user") -> web.Response:
    """A 429 as Discord gives one. The `Via` is its proxy's, and a Cloudflare ban has none."""
    return _json(
        {"message": "limited", "retry_after": wait, "global": scope == "global"},
        429,
        {"Via": "1.1 google", "Retry-After": f"{wait:g}", "X-RateLimit-Scope": scope},
    )


@asynccontextmanager
async def discord_api(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[DiscordApi]:
    """The server, with discord.py pointed at it."""
    api = DiscordApi()
    await api.server.start_server()
    monkeypatch.setattr(Route, "BASE", str(api.server.make_url("/api/v10")))
    try:
        yield api
    finally:
        await api.server.close()
