"""Discord with no gateway connection: signing in, posting, and being signed out. Issue #215.

discord.py's real client against its REST API on loopback, because what can go wrong here is in
discord.py: a method that reads the cache, and finds nothing in it, on a client that never
connected.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from unittest.mock import MagicMock

import aiohttp
import discord
import pytest

from shannon.discord_bot.client import ShannonBot
from shannon.discord_bot.errors import (
    ChannelNotFoundError,
    DiscordGatewayError,
    DiscordPermissionError,
    DiscordUnreachableError,
    SignedOutError,
    ThreadNotFoundError,
    ThreadStartedEmptyError,
)
from shannon.discord_bot.panels import Accent, Block, BlockKind, Panel
from shannon.discord_bot.rest_client import RestThreadGateway, SignedInClient
from shannon.domain.errors import PermanentError
from tests.support.discord_api import FORUM, GUILD, TOKEN, DiscordApi, discord_api

CHANNEL = 99
PROMPTLY = 5

PANEL = Panel.of_text("**octocat** closed this")


@pytest.fixture
async def api(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[DiscordApi]:
    async with discord_api(monkeypatch) as api:
        api.channel(CHANNEL)
        yield api


@pytest.fixture
async def running(api: DiscordApi) -> AsyncIterator[tuple[SignedInClient, asyncio.Task[None]]]:
    client = SignedInClient()
    task = asyncio.create_task(client.start(TOKEN))
    await asyncio.wait_for(client.wait_until_ready(), timeout=PROMPTLY)
    api.asked.clear()
    yield client, task
    await client.close()
    await asyncio.wait({task})
    task.exception()


@pytest.fixture
def client(running: tuple[SignedInClient, asyncio.Task[None]]) -> SignedInClient:
    return running[0]


@pytest.fixture
def gateway(client: SignedInClient) -> RestThreadGateway:
    return RestThreadGateway(client)


class TestSigningIn:
    async def test_it_is_up_once_signed_in_and_until_it_is_closed(self, api: DiscordApi) -> None:
        client = SignedInClient()
        assert client.gateway_is_up() is False

        task = asyncio.create_task(client.start(TOKEN))
        await asyncio.wait_for(client.wait_until_ready(), timeout=PROMPTLY)

        assert client.gateway_is_up() is True
        assert client.is_ready() is True
        assert not task.done(), "the process takes this task ending for a bot that gave up"

        await client.close()
        await asyncio.wait_for(task, timeout=PROMPTLY)
        assert client.gateway_is_up() is False

    async def test_it_leaves_the_slash_commands_and_the_gateway_alone(
        self, api: DiscordApi
    ) -> None:
        """`ShannonBot` replaces the whole list of commands each time it signs in, and a client
        with none that did the same would delete them all."""
        client = SignedInClient()
        task = asyncio.create_task(client.start(TOKEN))
        await asyncio.wait_for(client.wait_until_ready(), timeout=PROMPTLY)
        await client.close()
        await task

        assert [(one.method, one.path) for one in api.asked] == [
            ("GET", "users/@me"),
            ("GET", "oauth2/applications/@me"),
        ]

    async def test_a_wrong_token_ends_it_before_it_was_ever_up(self, api: DiscordApi) -> None:
        client = SignedInClient()
        try:
            with pytest.raises(discord.LoginFailure):
                await asyncio.wait_for(client.start("wrong"), timeout=PROMPTLY)
            assert client.gateway_is_up() is False
        finally:
            await client.close()

    async def test_nothing_is_asked_of_discord_before_it_is_signed_in(
        self, api: DiscordApi
    ) -> None:
        gateway = RestThreadGateway(SignedInClient())

        with pytest.raises(SignedOutError):
            await gateway.post(thread_id=5, panel=PANEL)
        with pytest.raises(SignedOutError):
            await gateway.is_in(GUILD)

        assert api.asked == []


class TestBeingSignedOut:
    async def test_a_reset_token_ends_the_client_and_says_why(
        self,
        api: DiscordApi,
        running: tuple[SignedInClient, asyncio.Task[None]],
        gateway: RestThreadGateway,
    ) -> None:
        client, task = running
        api.token = "a-new-one"

        with pytest.raises(SignedOutError):
            await gateway.post(thread_id=5, panel=PANEL)

        assert client.gateway_is_up() is False
        with pytest.raises(SignedOutError, match="SHANNON_DISCORD_TOKEN"):
            await asyncio.wait_for(task, timeout=PROMPTLY)

    async def test_nothing_more_is_sent_with_a_token_discord_refused(
        self, api: DiscordApi, gateway: RestThreadGateway
    ) -> None:
        """Discord bans an address that goes on sending it requests it has to refuse."""
        api.token = "a-new-one"
        with pytest.raises(SignedOutError):
            await gateway.post(thread_id=5, panel=PANEL)
        api.asked.clear()

        with pytest.raises(SignedOutError):
            await gateway.post(thread_id=5, panel=PANEL)

        assert api.asked == []

    async def test_a_thread_opened_just_before_the_reset_is_not_lost(
        self, api: DiscordApi, gateway: RestThreadGateway
    ) -> None:
        """Its id has to be recorded, and the delivery still has to go back without an attempt."""
        # The first id the server gives out, so the thread opens and its message does not land.
        api.refuses["channels/1001/messages"] = 401

        with pytest.raises(SignedOutError) as raised:
            await gateway.create(channel_id=CHANNEL, name="x", panel=PANEL)

        assert isinstance(raised.value, ThreadStartedEmptyError)
        assert raised.value.thread_id == 1001
        assert 1001 in api.channels

    async def test_a_missing_permission_does_not_sign_it_out(
        self, api: DiscordApi, client: SignedInClient, gateway: RestThreadGateway
    ) -> None:
        api.refuses["channels/5"] = 403

        with pytest.raises(DiscordPermissionError):
            await gateway.post(thread_id=5, panel=PANEL)

        assert client.gateway_is_up() is True


class TestWritingWithNoConnection:
    async def test_a_thread_is_opened_in_a_text_channel(
        self, api: DiscordApi, gateway: RestThreadGateway
    ) -> None:
        opened = await gateway.create(channel_id=CHANNEL, name="#7 a title", panel=PANEL)

        assert opened.message_id is not None
        assert api.channels[opened.thread_id]["name"] == "#7 a title"
        assert api.messages[opened.message_id]["channel_id"] == str(opened.thread_id)

    async def test_a_thread_is_opened_in_a_forum(
        self, api: DiscordApi, gateway: RestThreadGateway
    ) -> None:
        api.channel(98, kind=FORUM)

        opened = await gateway.create(channel_id=98, name="#7 a title", panel=PANEL)

        assert api.channels[opened.thread_id]["parent_id"] == "98"
        assert opened.message_id in api.messages

    async def test_a_block_is_rewritten_and_its_thread_renamed(
        self, api: DiscordApi, gateway: RestThreadGateway
    ) -> None:
        opened = await gateway.create(channel_id=CHANNEL, name="before", panel=PANEL)
        api.asked.clear()

        updated = await gateway.update(
            thread_id=opened.thread_id, message_id=opened.message_id, name="after", panel=PANEL
        )

        assert updated == opened
        assert api.channels[opened.thread_id]["name"] == "after"
        assert ("PATCH", f"channels/{opened.thread_id}/messages/{opened.message_id}") in [
            (one.method, one.path) for one in api.asked
        ]

    async def test_a_comment_wakes_an_archived_thread_and_can_be_revised(
        self, api: DiscordApi, gateway: RestThreadGateway
    ) -> None:
        thread = api.thread(5, parent=CHANNEL, archived=True)
        assert await gateway.is_archived(thread_id=thread) is True

        message = await gateway.post(thread_id=thread, panel=PANEL)

        assert api.shut(thread) == (False, False)
        assert await gateway.revise(thread_id=thread, message_id=message, panel=PANEL) is True
        assert await gateway.revise(thread_id=thread, message_id=404, panel=PANEL) is False

        await gateway.archive(thread_id=thread)
        assert api.shut(thread) == (True, False)

    async def test_a_thread_is_shut_and_given_back(
        self, api: DiscordApi, gateway: RestThreadGateway
    ) -> None:
        thread = api.thread(5, parent=CHANNEL)

        await gateway.set_shut(thread_id=thread, shut=True)
        assert api.shut(thread) == (True, True)

        await gateway.set_shut(thread_id=thread, shut=False)
        assert api.shut(thread) == (False, False)

    async def test_a_thread_is_found_and_deleted(
        self, api: DiscordApi, gateway: RestThreadGateway
    ) -> None:
        thread = api.thread(5, parent=CHANNEL)
        assert await gateway.channel_of(thread_id=thread) == CHANNEL

        await gateway.delete(thread_id=thread)

        assert await gateway.channel_of(thread_id=thread) is None

    async def test_a_panel_drawn_as_a_card_is_posted_and_rewritten(
        self, api: DiscordApi, gateway: RestThreadGateway
    ) -> None:
        """Sent as components and not as text, which discord.py keeps a record of on the client."""
        card = Panel(accent=Accent.OPEN, blocks=(Block(BlockKind.BODY, "a block"),))
        assert not card.is_plain

        opened = await gateway.create(channel_id=CHANNEL, name="x", panel=card)

        assert opened.message_id is not None
        assert await gateway.revise(
            thread_id=opened.thread_id, message_id=opened.message_id, panel=card
        )
        sent = [one.body for one in api.asked if one.body and "components" in one.body]
        assert len(sent) == 2
        assert all("a block" in str(body["components"]) for body in sent)

    async def test_a_line_is_posted_in_a_channel(
        self, api: DiscordApi, gateway: RestThreadGateway
    ) -> None:
        message = await gateway.post_in_channel(channel_id=CHANNEL, panel=PANEL)

        assert api.messages[message]["channel_id"] == str(CHANNEL)

    async def test_what_is_gone_is_told_from_what_is_refused(
        self, api: DiscordApi, gateway: RestThreadGateway
    ) -> None:
        with pytest.raises(ChannelNotFoundError):
            await gateway.create(channel_id=404, name="x", panel=PANEL)
        with pytest.raises(ThreadNotFoundError):
            await gateway.post(thread_id=404, panel=PANEL)

    async def test_no_message_may_ring_everyone(
        self, api: DiscordApi, gateway: RestThreadGateway
    ) -> None:
        """GitHub's words are posted as they were written, so this is all that stops them."""
        opened = await gateway.create(channel_id=CHANNEL, name="x", panel=PANEL)
        await gateway.post(thread_id=opened.thread_id, panel=PANEL)
        await gateway.post(thread_id=opened.thread_id, panel=PANEL, notify=[555])

        allowed = [
            one.body["allowed_mentions"] for one in api.asked if one.path.endswith("/messages")
        ]
        assert len(allowed) == 3
        assert all("everyone" not in one["parse"] for one in allowed)
        assert allowed[-1]["users"] == [555]


def test_the_two_clients_let_a_message_ring_the_same_people() -> None:
    bot = ShannonBot(explain_error=lambda error: PANEL)
    client = SignedInClient()

    assert bot.allowed_mentions is not None
    assert client.allowed_mentions is not None
    assert client.allowed_mentions.to_dict() == bot.allowed_mentions.to_dict()


async def test_a_cancelled_write_leaves_this_client_usable_too(client: SignedInClient) -> None:
    """The gate of #290. The worker's deadline cancels writes here as it does in the main one."""
    gate = client.http._global_over
    gate.clear()
    waiting = asyncio.create_task(client.fetch_guild(GUILD))
    await asyncio.sleep(0)

    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    assert gate.is_set()


class TestWhetherTheBotIsInAServer:
    """What decides whether a refusal is final. The main process reads it off its cache."""

    async def test_a_server_it_is_in(self, gateway: RestThreadGateway) -> None:
        assert await gateway.is_in(GUILD) is True

    @pytest.mark.parametrize("status", [403, 404])
    async def test_a_server_it_was_taken_out_of(
        self, api: DiscordApi, gateway: RestThreadGateway, status: int
    ) -> None:
        api.refuses[f"guilds/{GUILD}"] = status

        assert await gateway.is_in(GUILD) is False

    async def test_a_discord_that_will_not_say_is_not_an_answer(
        self, api: DiscordApi, gateway: RestThreadGateway
    ) -> None:
        """Raised as something that may pass, or an outage would make a refusal final."""
        api.refuses[f"guilds/{GUILD}"] = 400

        with pytest.raises(DiscordGatewayError) as raised:
            await gateway.is_in(GUILD)

        assert not isinstance(raised.value, PermanentError)

    @pytest.mark.parametrize("kind", [ConnectionResetError, "a page"])
    async def test_why_is_one_short_line(
        self,
        client: SignedInClient,
        gateway: RestThreadGateway,
        monkeypatch: pytest.MonkeyPatch,
        kind: type[Exception] | str,
    ) -> None:
        """Issue #216. It goes into the log and into `last_error`, and can be a whole web page."""
        page = "a line of a page\n" * 200

        async def fetch(guild_id: int, *, with_counts: bool = True) -> discord.Guild:
            if isinstance(kind, str):
                raise discord.HTTPException(MagicMock(status=502), page)
            raise kind(page)

        monkeypatch.setattr(client, "fetch_guild", fetch)

        with pytest.raises(DiscordGatewayError) as raised:
            await gateway.is_in(GUILD)

        assert "\n" not in str(raised.value)
        assert len(str(raised.value)) < 450

    @pytest.mark.parametrize("error", [ConnectionResetError(), aiohttp.ServerDisconnectedError()])
    async def test_a_discord_that_cannot_be_reached_is_not_one_either(
        self,
        client: SignedInClient,
        gateway: RestThreadGateway,
        monkeypatch: pytest.MonkeyPatch,
        error: Exception,
    ) -> None:
        def fails(raised: Exception) -> Callable[..., Awaitable[discord.Guild]]:
            async def fetch(guild_id: int, *, with_counts: bool = True) -> discord.Guild:
                raise raised

            return fetch

        monkeypatch.setattr(client, "fetch_guild", fails(error))

        with pytest.raises(DiscordUnreachableError):
            await gateway.is_in(GUILD)
