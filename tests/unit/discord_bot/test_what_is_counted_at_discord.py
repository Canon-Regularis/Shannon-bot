"""What the metrics say about the work with Discord, read off the page after it. Issue #218.

discord.py's real client against its REST API on loopback. Whether aiohttp's trace is told of a
request, and what of it, is exactly what a stand-in for the client could not show.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable
from contextlib import suppress

import aiohttp
import discord
import pytest
from discord.http import Route

from shannon.discord_bot.client import ShannonBot
from shannon.discord_bot.errors import (
    SignedOutError,
)
from shannon.discord_bot.observing import operation_of, outcome_of, without_an_answer
from shannon.discord_bot.responses import refused
from shannon.discord_bot.rest_client import SignedInClient
from shannon.metrics import DiscordOperation, Outcome
from tests.support.discord_api import (
    TOKEN,
    DiscordApi,
    answering,
    discord_api,
)
from tests.support.numbers import Numbers

REQUESTS = "shannon_discord_requests_total"
TIMED = "shannon_discord_request_duration_seconds_count"

CHANNEL = 99
THREAD = 500
PROMPTLY = 5


@pytest.fixture
async def api(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[DiscordApi]:
    async with discord_api(monkeypatch) as api:
        api.channel(CHANNEL)
        api.thread(THREAD, parent=CHANNEL)
        yield api


@pytest.fixture
async def client(api: DiscordApi) -> AsyncIterator[SignedInClient]:
    client = SignedInClient()
    running = asyncio.create_task(client.start(TOKEN))
    await asyncio.wait_for(client.wait_until_ready(), timeout=PROMPTLY)
    yield client
    await client.close()
    await asyncio.wait({running})
    running.exception()


@pytest.fixture
def numbers(client: SignedInClient, numbers: Numbers) -> Numbers:
    """From 0, after the client has signed in."""
    return numbers


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """discord.py's waits between attempts, written down and not sat through."""
    waits: list[float] = []
    sleep = asyncio.sleep

    async def at_once(seconds: float, result: object = None) -> None:
        waits.append(seconds)
        await sleep(0)

    monkeypatch.setattr(asyncio, "sleep", at_once)
    return waits


def read(client: discord.Client) -> Awaitable[object]:
    return client.http.request(Route("GET", "/channels/{channel_id}", channel_id=CHANNEL))


class TestOneRequest:
    async def test_a_good_one_is_counted_and_timed(
        self, client: SignedInClient, numbers: Numbers
    ) -> None:
        await read(client)

        assert numbers.counted(REQUESTS) == {("channel", "ok"): 1}
        assert numbers.counted(TIMED) == {("channel",): 1}

    @pytest.mark.parametrize(
        ("status", "outcome"),
        [(400, "refused"), (403, "forbidden"), (404, "not_found"), (401, "unauthorized")],
    )
    async def test_a_refusal_is_counted_as_what_it_is(
        self,
        api: DiscordApi,
        client: SignedInClient,
        numbers: Numbers,
        status: int,
        outcome: str,
    ) -> None:
        api.refuses[f"channels/{CHANNEL}"] = status

        with suppress(discord.HTTPException, SignedOutError):
            await read(client)

        assert numbers.counted(REQUESTS) == {("channel", outcome): 1}

    async def test_every_attempt_discord_py_makes_by_itself_is_one(
        self, api: DiscordApi, client: SignedInClient, numbers: Numbers, no_sleep: list[float]
    ) -> None:
        api.first[f"channels/{CHANNEL}"] = [answering(502), answering(500)]

        await read(client)

        assert numbers.counted(REQUESTS) == {("channel", "server_error"): 2, ("channel", "ok"): 1}

    async def test_a_discord_that_is_not_there(
        self, api: DiscordApi, client: SignedInClient, numbers: Numbers
    ) -> None:
        await api.server.close()

        with pytest.raises(aiohttp.ClientError):
            await read(client)

        assert numbers.counted(REQUESTS) == {("channel", "unreachable"): 1}
        assert numbers.counted(TIMED) == {("channel",): 1}

    async def test_one_stopped_from_this_side_before_it_came_back(
        self, api: DiscordApi, client: SignedInClient, numbers: Numbers
    ) -> None:
        """As the delivery worker's deadline stops one."""
        api.holds[f"channels/{CHANNEL}"] = asyncio.Event()
        reading = asyncio.ensure_future(read(client))
        async with asyncio.timeout(PROMPTLY):
            while not any(one.path == f"channels/{CHANNEL}" for one in api.asked):
                await asyncio.sleep(0.01)

        reading.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reading
        api.holds[f"channels/{CHANNEL}"].set()

        assert numbers.counted(REQUESTS) == {("channel", "cancelled"): 1}

    async def test_signing_in_is_counted_in_both_kinds_of_process(
        self, api: DiscordApi, numbers: Numbers
    ) -> None:
        bot = ShannonBot(explain_error=lambda error: refused("no"))
        for one in (bot, SignedInClient()):
            await one.login(TOKEN)
            await one.close()

        # Two to sign in with, each. Only the bot has slash commands to tell Discord about.
        assert numbers.counted(REQUESTS) == {("sign_in", "ok"): 4, ("commands", "ok"): 1}


@pytest.mark.parametrize(
    ("address", "operation"),
    [
        ("/channels/1/messages", "message"),
        ("/channels/1/messages/2", "message"),
        ("/channels/1", "channel"),
        ("/channels/1/threads", "channel"),
        ("/guilds/1/members/2", "member"),
        ("/guilds/1?with_counts=0", "server"),
        ("/applications/1/commands", "commands"),
        ("/interactions/1/secret/callback", "reply"),
        ("/webhooks/1/secret/messages/@original", "reply"),
        ("/users/@me", "sign_in"),
        ("/oauth2/applications/@me", "sign_in"),
        ("/gateway/bot", "gateway"),
        ("/stickers/1", "other"),
        ("", "other"),
    ],
)
def test_an_address_says_what_it_is_for(address: str, operation: str) -> None:
    assert operation_of(f"https://discord.com/api/v10{address}") == operation


def test_a_file_is_fetched_from_an_address_outside_the_api() -> None:
    address = "https://cdn.discordapp.com/attachments/1/2/a.png"

    assert operation_of(address) is DiscordOperation.OTHER


def test_the_connection_for_events_is_asked_for_at_an_address_of_its_own() -> None:
    assert operation_of("wss://gateway.discord.gg/?encoding=json&v=10") is DiscordOperation.GATEWAY


@pytest.mark.parametrize(
    ("status", "outcome"),
    [(101, "ok"), (204, "ok"), (304, "redirected"), (418, "refused"), (503, "server_error")],
)
def test_a_status_nobody_planned_for_still_has_an_outcome(status: int, outcome: str) -> None:
    assert outcome_of(status) == outcome


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (TimeoutError(), Outcome.TIMEOUT),
        (aiohttp.ServerTimeoutError(), Outcome.TIMEOUT),
        (ConnectionResetError(), Outcome.UNREACHABLE),
        (ValueError(), Outcome.OTHER),
    ],
)
def test_one_that_never_came_back_says_why(error: Exception, outcome: Outcome) -> None:
    assert without_an_answer(error) is outcome
