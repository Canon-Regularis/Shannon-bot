"""Installing commands, and the step that actually puts them in front of anybody.

`install` only remembers them. `setup_hook` is what adds them to the tree and tells Discord, and
it runs once at connect, which is nowhere a test had ever been. A command that never reaches the
tree does not fail: it stops existing in Discord and nothing anywhere says so.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import AsyncIterator, Awaitable, Sequence

import aiohttp
import discord
import pytest
from aiohttp import test_utils, web
from discord import app_commands
from discord.http import HTTPClient, Route

from shannon.discord_bot.capture import CapturedMessage
from shannon.discord_bot.client import ShannonBot, build_intents
from shannon.discord_bot.responses import refused
from tests.fakes.discord_objects import FakeAuthor, FakeChannel, FakeInteraction, a_message
from tests.support.commands import backstop
from tests.support.numbers import Numbers

THREAD = 9001


def a_command(name: str) -> app_commands.Command:
    async def run(interaction: object) -> None: ...

    return app_commands.Command(name=name, description=name, callback=run)


@pytest.fixture
def bot() -> ShannonBot:
    return ShannonBot(explain_error=lambda error: refused(str(error)))


async def test_every_installed_command_reaches_the_tree(
    bot: ShannonBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[object] = []

    async def fake_sync(*_: object, **__: object) -> list[object]:
        synced.append(sorted(command.name for command in bot.tree.get_commands()))
        return []

    monkeypatch.setattr(bot.tree, "sync", fake_sync)
    bot.install(a_command("pr"), a_command("issue"))

    await bot.setup_hook()

    assert sorted(command.name for command in bot.tree.get_commands()) == ["issue", "pr"]
    # Told to Discord after they are in the tree, not before, or the sync uploads an empty set.
    assert synced == [["issue", "pr"]]


async def test_installing_nothing_still_tells_discord(
    bot: ShannonBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running without commands is a real state: it is what an unfinished deploy looks like.

    The sync still has to happen, because it is what removes the commands a previous version
    registered and this one no longer has.
    """
    calls = 0

    async def fake_sync(*_: object, **__: object) -> list[object]:
        nonlocal calls
        calls += 1
        return []

    monkeypatch.setattr(bot.tree, "sync", fake_sync)

    await bot.setup_hook()

    assert calls == 1


async def test_the_ready_hook_survives_not_knowing_who_it_is(
    bot: ShannonBot, caplog: pytest.LogCaptureFixture
) -> None:
    """discord.py calls this on every connect, including reconnects, and raising in it puts a
    traceback in the log each time rather than the line saying the gateway is back.

    `user` is None until the READY payload has been read, which is exactly when this runs.
    """
    with caplog.at_level("INFO", logger="shannon.discord_bot.client"):
        await bot.on_ready()

    assert "connected to Discord" in caplog.text


class TestWhatTheGatewayIsAskedFor:
    """A privileged intent is a setup step that fails the whole process when it is missed.

    `members` was asked for and never used. What made it worth removing rather than leaving
    alone is what discord.py does with it: it turns on `chunk_guilds_at_startup`, so every
    server's whole member list is pulled over the gateway before READY, and READY is what the
    delivery worker waits on before it will write anything to Discord.
    """

    def test_nothing_privileged_is_asked_for_by_default(self) -> None:
        intents = build_intents()

        assert intents.members is False, "a Developer Portal toggle nothing here reads"
        assert intents.presences is False
        assert intents.message_content is False

    def test_members_stays_off_even_where_messages_are_read(self) -> None:
        """The two are unrelated and only one of them was ever wanted. Issue #103 turns the
        second on; nothing about that makes the first any more useful than it was."""
        intents = build_intents(capture_messages=True)

        assert intents.members is False
        assert intents.presences is False

    def test_message_content_is_asked_for_when_a_deployment_wants_it(self) -> None:
        """The one privileged thing this bot ever asks for, and the cost is paid knowingly:
        without it every message arrives with `content` empty, so issue #103 cannot work at all.

        Behind a setting because it is a Developer Portal toggle, and a missed toggle closes the
        identify with 4014, which ends the bot task and halts the whole process.
        """
        assert build_intents(capture_messages=True).message_content is True

    def test_guilds_is_asked_for_because_the_permission_gate_needs_the_role_cache(self) -> None:
        """`interaction.user.roles` resolves ids against the guild's roles, and that is where
        they come from. It is not privileged, and it is on by default; this says why."""
        assert build_intents().guilds is True

    def test_the_client_does_not_chunk_every_server_before_it_is_ready(self) -> None:
        """discord.py reads `members` as a request to chunk, so this follows from the first
        test rather than being set anywhere. Pinned because it is the expensive half."""
        client = ShannonBot(explain_error=lambda error: refused("no"))

        assert client._connection._chunk_guilds is False

    def test_reading_messages_does_not_make_it_chunk_either(self) -> None:
        """What makes `message_content` affordable where `members` was not, and the claim
        `build_intents` now rests its case on. Chunking is what delays READY, and READY is what
        the delivery worker waits for before it writes anything."""
        client = ShannonBot(explain_error=lambda error: refused("no"), capture_messages=True)

        assert client._connection._chunk_guilds is False


class TestWhetherDiscordCanBeReached:
    """What the health check asks, and what it used to ask instead.

    `is_ready` reports whether the client's cache has ever been filled. discord.py sets it once,
    when READY arrives, and clears it only in `close`, so a gateway that came up and later fell
    over still reads as ready for the life of the process. The health check built on it could
    report the connection never being made, which is the case it was written for, and could never
    report the connection being lost, which is the more likely one: discord.py reconnects for
    ever by design, so a client whose reconnection keeps failing sits there answering healthy and
    delivering nothing.
    """

    async def test_a_client_that_has_never_connected_is_down(self) -> None:
        assert ShannonBot(explain_error=lambda error: refused("no")).gateway_is_up() is False

    async def test_it_comes_up_when_the_cache_is_filled(self) -> None:
        bot = ShannonBot(explain_error=lambda error: refused("no"))
        _pretend_the_cache_is_filled(bot)

        await bot.on_ready()

        assert bot.gateway_is_up() is True

    async def test_it_goes_down_when_the_connection_does(self) -> None:
        """The half `is_ready` cannot answer."""
        bot = ShannonBot(explain_error=lambda error: refused("no"))
        _pretend_the_cache_is_filled(bot)
        await bot.on_ready()

        await bot.on_disconnect()

        assert bot.is_ready() is True, "discord.py stopped latching, so this proves nothing"
        assert bot.gateway_is_up() is False, "a gateway that has gone still reads as up"

    async def test_it_comes_back_on_a_resumed_session(self) -> None:
        """A reconnection that resumes sends this and no READY, so watching only for READY would
        leave a gateway that is up reading as down until something forced a fresh session."""
        bot = ShannonBot(explain_error=lambda error: refused("no"))
        _pretend_the_cache_is_filled(bot)
        await bot.on_ready()
        await bot.on_disconnect()

        await bot.on_resumed()

        assert bot.gateway_is_up() is True


class TestWhatIsCountedAboutTheConnection:
    """Issue #218."""

    UP = "shannon_discord_connected"
    EVENTS = "shannon_discord_connection_events_total"

    async def test_a_bot_that_is_starting_is_not_connected_yet(
        self, bot: ShannonBot, numbers: Numbers, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_sync(*_: object, **__: object) -> list[object]:
            return []

        monkeypatch.setattr(bot.tree, "sync", fake_sync)

        await bot.setup_hook()

        assert numbers.of(self.UP) == 0
        assert numbers.counted(self.EVENTS) == {}

    async def test_it_follows_the_connection(self, bot: ShannonBot, numbers: Numbers) -> None:
        seen: list[float | None] = []
        _pretend_the_cache_is_filled(bot)

        for happened in (bot.on_ready, bot.on_disconnect, bot.on_resumed):
            await happened()
            seen.append(numbers.of(self.UP))

        assert seen == [1, 0, 1]
        assert numbers.counted(self.EVENTS) == {("opened",): 1, ("lost",): 1, ("resumed",): 1}

    async def test_one_that_stays_away_was_lost_once(
        self, bot: ShannonBot, numbers: Numbers
    ) -> None:
        """discord.py says it again for every attempt to come back that fails, and for one that was
        never up."""
        await bot.on_disconnect()
        assert numbers.counted(self.EVENTS) == {}
        _pretend_the_cache_is_filled(bot)
        await bot.on_ready()

        for _ in range(3):
            await bot.on_disconnect()

        assert numbers.counted(self.EVENTS) == {("opened",): 1, ("lost",): 1}


class FakeDiscord:
    """Discord's REST API on loopback, for discord.py's real HTTP client to talk to.

    A write to channel 1 meets a global rate limit of half a minute. A read of channel 404 answers
    Not Found, once the test lets it. Everything else answers at once.
    """

    def __init__(self) -> None:
        self.limited = asyncio.Event()
        self.asked_404 = asyncio.Event()
        self.answer_404 = asyncio.Event()
        app = web.Application()
        app.router.add_route("*", "/api/v10/{tail:.*}", self._answer)
        self.server = test_utils.TestServer(app)

    async def _answer(self, request: web.Request) -> web.Response:
        tail = request.match_info["tail"]
        if tail == "users/@me":
            return _json({"id": "1", "username": "shannon", "discriminator": "0", "avatar": None})
        if tail == "channels/1/messages":
            self.limited.set()
            # Without a Via header discord.py takes a 429 for a Cloudflare ban, and raises.
            return _json(
                {"message": "limited", "retry_after": 30, "global": True},
                status=429,
                headers={"Via": "1.1 google"},
            )
        if tail == "channels/404":
            self.asked_404.set()
            await self.answer_404.wait()
            return _json({"message": "Unknown Channel", "code": 10003}, status=404)
        return _json({"id": tail.rsplit("/", 1)[-1]})


def _json(
    payload: object, *, status: int = 200, headers: dict[str, str] | None = None
) -> web.Response:
    """discord.py reads a body as JSON only when its content type is exactly this, no charset."""
    return web.Response(
        body=json.dumps(payload).encode(),
        status=status,
        headers={"Content-Type": "application/json", **(headers or {})},
    )


@pytest.fixture
async def fake_discord(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FakeDiscord]:
    fake = FakeDiscord()
    await fake.server.start_server()
    monkeypatch.setattr(Route, "BASE", str(fake.server.make_url("/api/v10")))
    yield fake
    fake.answer_404.set()
    await fake.server.close()


def _gate(http: HTTPClient) -> asyncio.Event:
    return http._global_over  # pyright: ignore[reportPrivateUsage]


async def _shut_by_a_cancelled_write(http: HTTPClient, fake: FakeDiscord) -> None:
    """A write that meets the global limit, cancelled while discord.py sleeps it out."""
    write = asyncio.create_task(
        http.request(Route("POST", "/channels/{channel_id}/messages", channel_id=1), json={})
    )
    await asyncio.wait_for(fake.limited.wait(), timeout=5)
    async with asyncio.timeout(5):
        while _gate(http).is_set():
            await asyncio.sleep(0.01)
    write.cancel()
    with pytest.raises(asyncio.CancelledError):
        await write


def _a_read(http: HTTPClient, channel_id: int) -> Awaitable[object]:
    return http.request(Route("GET", "/channels/{channel_id}", channel_id=channel_id))


class TestACancelledWriteDuringAGlobalRateLimit:
    """discord.py 2.7.1 shuts a gate on a global 429, sleeps out the limit and opens it again,
    with no try/finally. Cancelled in that sleep, as the delivery worker's deadline cancels a
    write, it left the gate shut and every later request waiting for good (#290)."""

    async def test_leaves_discord_reachable(self, fake_discord: FakeDiscord) -> None:
        http = ShannonBot(explain_error=lambda error: refused("no")).http
        await http.static_login("not-a-real-token")
        try:
            await _shut_by_a_cancelled_write(http, fake_discord)

            assert _gate(http).is_set(), "the cancelled write left the gate shut"
            assert await asyncio.wait_for(_a_read(http, 2), timeout=5) == {"id": "2"}
        finally:
            await http.close()

    async def test_still_wedges_discord_pys_own_client(self, fake_discord: FakeDiscord) -> None:
        """The control. When this fails, discord.py opens the gate in a `finally` of its own, and
        `reopen_the_global_gate_when_cancelled` in shannon/discord_bot/client.py can go."""
        http = HTTPClient(asyncio.get_running_loop())
        await http.static_login("not-a-real-token")
        try:
            await _shut_by_a_cancelled_write(http, fake_discord)
            read = asyncio.ensure_future(_a_read(http, 2))
            done, _ = await asyncio.wait({read}, timeout=0.5)

            assert not done, "discord.py now reopens the gate itself: the wrapper can go (#290)"
            read.cancel()
            _gate(http).set()
        finally:
            await http.close()

    async def test_the_gate_is_still_where_the_wrapper_looks(
        self, fake_discord: FakeDiscord
    ) -> None:
        """The wrapper reaches into discord.py for a private attribute. Renamed, it would fail
        only on the day a cancel lands in a global rate limit, so this fails first."""
        http = HTTPClient(asyncio.get_running_loop())
        await http.static_login("not-a-real-token")
        try:
            assert isinstance(getattr(http, "_global_over", None), asyncio.Event), (
                "discord.py renamed HTTPClient._global_over: fix the wrapper for #290"
            )
            assert "self._global_over.clear()" in inspect.getsource(HTTPClient.request), (
                "discord.py no longer shuts HTTPClient._global_over in request: recheck #290"
            )
        finally:
            await http.close()

    async def test_an_ordinary_error_leaves_the_gate_to_whoever_shut_it(
        self, fake_discord: FakeDiscord
    ) -> None:
        """Only a cancel can come out of the sleep. Another request's 404, ending while a real
        global limit is being slept out, opening the gate would send everything early."""
        http = ShannonBot(explain_error=lambda error: refused("no")).http
        await http.static_login("not-a-real-token")
        try:
            read = asyncio.ensure_future(_a_read(http, 404))
            await asyncio.wait_for(fake_discord.asked_404.wait(), timeout=5)
            _gate(http).clear()
            fake_discord.answer_404.set()

            with pytest.raises(discord.NotFound):
                await read
            assert not _gate(http).is_set(), "a 404 opened a gate another request had shut"
            _gate(http).set()
        finally:
            await http.close()

    async def test_a_request_that_finishes_is_passed_through(
        self, fake_discord: FakeDiscord
    ) -> None:
        http = ShannonBot(explain_error=lambda error: refused("no")).http
        await http.static_login("not-a-real-token")
        try:
            assert await _a_read(http, 7) == {"id": "7"}
            assert _gate(http).is_set()
        finally:
            await http.close()

    async def test_a_cancel_with_the_gate_open_is_still_a_cancel(
        self, fake_discord: FakeDiscord
    ) -> None:
        http = ShannonBot(explain_error=lambda error: refused("no")).http
        await http.static_login("not-a-real-token")
        try:
            read = asyncio.ensure_future(_a_read(http, 404))
            await asyncio.wait_for(fake_discord.asked_404.wait(), timeout=5)
            read.cancel()

            with pytest.raises(asyncio.CancelledError):
                await read
            assert _gate(http).is_set()
        finally:
            await http.close()


class TestBeingToldItHasConnected:
    """Issue #306. A new session replays nothing, so a thread or channel deleted while the bot was
    away is announced by nothing, and the conversation log asks Discord itself on each connect."""

    async def test_a_new_session_calls_it(self) -> None:
        calls: list[None] = []

        async def connected() -> None:
            calls.append(None)

        bot = ShannonBot(explain_error=lambda error: refused("no"))
        bot.tell_when_connected(connected)

        await bot.on_ready()

        assert calls == [None]

    async def test_a_resumed_session_does_not(self) -> None:
        """Discord replays what a resumed session missed, so there is nothing to catch up on."""
        calls: list[None] = []

        async def connected() -> None:
            calls.append(None)

        bot = ShannonBot(explain_error=lambda error: refused("no"))
        bot.tell_when_connected(connected)

        await bot.on_resumed()

        assert calls == []

    async def test_nothing_wired_in_is_not_an_error(self) -> None:
        await ShannonBot(explain_error=lambda error: refused("no")).on_ready()

    async def test_a_failure_does_not_reach_discord_and_the_gateway_still_reads_as_up(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        async def refuses() -> None:
            raise RuntimeError("the database went away")

        bot = ShannonBot(explain_error=lambda error: refused("no"))
        _pretend_the_cache_is_filled(bot)
        bot.tell_when_connected(refuses)

        with caplog.at_level("WARNING", logger="shannon.discord_bot.client"):
            await bot.on_ready()

        [record] = [r for r in caplog.records if r.levelname == "WARNING"]
        assert "the database went away" in record.getMessage()
        assert record.exc_info is None
        assert bot.gateway_is_up() is True


class TestBeingToldAChannelHasGone:
    """The deletions Discord does not report one by one.

    Deleting a channel deletes every thread in it, and the per-thread events alongside cover only
    the threads discord.py still had cached. It drops one the moment the thread archives, so the
    quiet threads are announced by nothing, and a quiet thread is exactly what the per-thread
    listener exists for.
    """

    async def test_the_channel_is_passed_on(self) -> None:
        gone: list[int] = []
        bot = ShannonBot(explain_error=lambda error: refused("no"))
        bot.tell_when_a_channel_goes(lambda channel_id: _record(gone, channel_id))

        await bot.on_guild_channel_delete(_channel(4242))

        assert gone == [4242]

    async def test_nothing_wired_in_is_not_an_error(self) -> None:
        await ShannonBot(explain_error=lambda error: refused("no")).on_guild_channel_delete(
            _channel(1)
        )

    async def test_a_failure_letting_go_does_not_reach_discord(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Logged in one line and never raised. Issue #269: it used to vanish without a word, and
        a draft card whose thread went with the channel is then mirrored nowhere for good."""

        async def refuses(channel_id: int) -> None:
            raise RuntimeError("the database went away")

        bot = ShannonBot(explain_error=lambda error: refused("no"))
        bot.tell_when_a_channel_goes(refuses)

        with caplog.at_level("WARNING", logger="shannon.discord_bot.client"):
            await bot.on_guild_channel_delete(_channel(4242))

        [record] = caplog.records
        assert record.levelname == "WARNING"
        assert "channel 4242" in record.getMessage()
        assert "the database went away" in record.getMessage()
        assert record.exc_info is None, "a traceback per channel is noise nobody can act on"

    async def test_it_is_held_to_the_same_limit_as_a_thread_going(self) -> None:
        """Housekeeping, and never the reason a delivery is late. A server tidying up several
        channels at once would otherwise be several of these beside the per-thread ones."""
        now = 0
        most = 0
        released = asyncio.Event()

        async def slowly(channel_id: int) -> None:
            nonlocal now, most
            now += 1
            most = max(most, now)
            await released.wait()
            now -= 1

        bot = ShannonBot(explain_error=lambda error: refused("no"))
        bot.tell_when_a_channel_goes(slowly)

        letting_go = [
            asyncio.create_task(bot.on_guild_channel_delete(_channel(n))) for n in range(20)
        ]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        running = most
        released.set()
        await asyncio.gather(*letting_go)

        assert running <= 2, f"a tidy-up ran {running} of these at once"


class TestTheBackstopItself:
    async def test_discord_going_away_mid_reply_is_one_line_not_a_raise(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue #269. discord.py re-raises a dropped connection raw rather than as one of its
        own errors. Raised from here it was a stray-task traceback; swallowed, nothing would say
        the person never got an answer. So one warning, and no traceback."""
        bot = ShannonBot(explain_error=lambda error: refused("no"))
        interaction = FakeInteraction()

        async def disconnected(*_args: object, **_kwargs: object) -> None:
            raise aiohttp.ServerDisconnectedError()

        monkeypatch.setattr(interaction.response, "send_message", disconnected)

        with caplog.at_level("WARNING", logger="shannon.discord_bot.client"):
            await backstop(bot, interaction, app_commands.AppCommandError("boom"))

        [warning] = [r for r in caplog.records if r.levelname == "WARNING"]
        # The kind of failure alone: its text can hold the address of the answer, and the token
        # that lets anybody give it is part of that address (#216).
        assert warning.getMessage() == (
            "could not reach Discord to answer the failed slash command: ServerDisconnectedError"
        )
        assert warning.exc_info is None


class _GoneChannel(discord.abc.GuildChannel):
    """Enough of a Discord channel for the listener, which reads one attribute."""

    def __init__(self, channel_id: int) -> None:
        self.id = channel_id


def _channel(channel_id: int) -> discord.abc.GuildChannel:
    return _GoneChannel(channel_id)


def _pretend_the_cache_is_filled(bot: ShannonBot) -> None:
    """discord.py leaves `_ready` as a sentinel until the client is actually started."""
    bot._ready = asyncio.Event()
    bot._ready.set()


class TestBeingToldAThreadHasGone:
    """The only gateway event this listens to besides READY, and it earns its place.

    A pull request or an issue is told again by its next webhook, and the write path turns the
    refusal into a replacement thread. A draft card on a project board has no webhook: its only
    visitor is the poller, which decides from timestamps and a stored pointer without asking
    Discord, so it passes over a card whose thread has gone without a single call and without a
    line in the log. A card parked in Done that nobody edits again is then mirrored nowhere.
    """

    async def test_the_id_is_passed_on(self) -> None:
        gone: list[int] = []
        bot = ShannonBot(explain_error=lambda error: refused("no"))
        bot.tell_when_a_thread_goes(lambda thread_id: _record(gone, thread_id))

        await bot.on_raw_thread_delete(_deleted(4242))

        assert gone == [4242]

    async def test_nothing_wired_in_is_not_an_error(self) -> None:
        """The client is built before the thing that owns the rows exists."""
        await ShannonBot(explain_error=lambda error: refused("no")).on_raw_thread_delete(
            _deleted(4242)
        )

    async def test_a_failure_letting_go_does_not_reach_discord(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """discord.py logs an event handler that raises and carries on, which is a traceback per
        deleted thread in a busy server. So one line and no traceback, but not silence: a draft
        card's pointer that is not let go of is never repaired, and issue #269 found nothing
        recorded that it had happened."""

        async def refuses(thread_id: int) -> None:
            raise TimeoutError

        bot = ShannonBot(explain_error=lambda error: refused("no"))
        bot.tell_when_a_thread_goes(refuses)

        with caplog.at_level("WARNING", logger="shannon.discord_bot.client"):
            await bot.on_raw_thread_delete(_deleted(4242))

        [record] = caplog.records
        assert record.levelname == "WARNING"
        assert "thread 4242" in record.getMessage()
        # A bare TimeoutError reads as nothing at all through str(), so its type is named.
        assert "TimeoutError" in record.getMessage()
        assert record.exc_info is None

    async def test_a_whole_channel_going_does_not_run_all_at_once(self) -> None:
        """Deleting a channel deletes every thread in it, and discord.py dispatches one of these
        for each of them at once, each running a transaction of its own against a pool the
        delivery worker, the poller and every slash command are drawing on.

        Measured against a live database before this was bounded: a channel holding nine hundred
        threads made an ordinary query wait sixteen seconds for a connection, and the wait grows
        with the channel until it reaches the pool's own timeout and deliveries fail outright.
        Letting go of a thread is housekeeping and must never be why a delivery is late.
        """
        now = 0
        most = 0
        released = asyncio.Event()

        async def slowly(thread_id: int) -> None:
            nonlocal now, most
            now += 1
            most = max(most, now)
            await released.wait()
            now -= 1

        bot = ShannonBot(explain_error=lambda error: refused("no"))
        bot.tell_when_a_thread_goes(slowly)

        letting_go = [asyncio.create_task(bot.on_raw_thread_delete(_deleted(n))) for n in range(50)]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        running = most
        released.set()
        await asyncio.gather(*letting_go)

        assert running <= 2, f"a channel going ran {running} of these at once"

    def test_the_cached_event_is_deliberately_not_handled(self) -> None:
        """`on_thread_delete` is the same event with the thread already resolved, and discord.py
        dispatches it only while that thread is in its cache. It drops one the moment the thread
        archives, and Discord archives a thread by itself after a few days of quiet, so the
        cached form covers busy threads and misses every quiet one. Quiet is the whole case this
        exists for: a card parked in Done, archived by age, then deleted.

        Pinned by absence because the two are one character apart and the wrong one looks
        correct in every test that dispatches by hand.
        """
        assert not hasattr(ShannonBot, "on_thread_delete")


async def _record(seen: list[int], thread_id: int) -> None:
    seen.append(thread_id)


def _deleted(thread_id: int) -> discord.RawThreadDeleteEvent:
    """The real payload rather than a stand-in, built from the shape Discord sends. Type 11 is
    a public thread, and the parent and guild are along for the ride."""
    return discord.RawThreadDeleteEvent(
        {"id": thread_id, "type": 11, "guild_id": 1, "parent_id": 2}
    )


async def test_a_per_message_allow_list_still_cannot_reach_everyone(bot: ShannonBot) -> None:
    """The client's own rule is the only thing stopping it.

    Every message carrying a `/mentions` allow-list sends an `AllowedMentions` built for that one
    message, and discord.py merges it over this. Built alone, such an object leaves `everyone` at
    a sentinel that is truthy, so its payload permits @everyone; the merge is what strips it. So
    deleting the keyword from `ShannonBot.__init__` does not fail anything obvious. It opens
    every mirrored GitHub comment to @everyone, which is what this asserts instead.
    """
    one_message = discord.AllowedMentions(users=[discord.Object(id=555)])

    assert bot.allowed_mentions is not None
    merged = bot.allowed_mentions.merge(one_message).to_dict()

    assert "everyone" not in merged["parse"]
    assert "roles" in merged["parse"], "a review asked of a team stopped reaching its role"
    assert merged["users"] == [555]


class RecordingCapture:
    """The transcript side of the client, with every call written down.

    `awaited` is the one that matters. `on_message` fires for every message in every channel of
    every server, so whether the async path is even entered is the whole performance argument.
    """

    def __init__(self, *, armed: set[int] | None = None, error: Exception | None = None) -> None:
        self.armed = armed if armed is not None else {THREAD}
        self.error = error
        self.asked: list[int] = []
        self.awaited: list[CapturedMessage] = []
        self.said_nothing: list[int] = []
        self.forgotten: list[list[int]] = []

    def is_logging(self, thread_id: int) -> bool:
        self.asked.append(thread_id)
        return thread_id in self.armed

    def nothing_to_capture(self, thread_id: int) -> None:
        self.said_nothing.append(thread_id)

    async def capture(self, message: CapturedMessage) -> None:
        self.awaited.append(message)
        if self.error is not None:
            raise self.error

    async def forget(self, message_ids: Sequence[int]) -> None:
        self.forgotten.append(list(message_ids))
        if self.error is not None:
            raise self.error


class TestReadingAThread:
    """Issue #103, and the hottest handler in the process. The order of the checks is the design."""

    async def test_a_message_in_an_armed_thread_is_kept(self, bot: ShannonBot) -> None:
        capture = RecordingCapture()
        bot.tell_when_a_message_arrives(capture)

        await bot.on_message(a_message())

        assert len(capture.awaited) == 1
        assert capture.awaited[0].content == "hello"

    async def test_a_message_anywhere_else_reaches_no_coroutine(self, bot: ShannonBot) -> None:
        """One set lookup and nothing else. An async answer would allocate a coroutine and a task
        step for every message in the server, and a database answer would scan a column that
        carries no index on purpose."""
        capture = RecordingCapture(armed=set())
        bot.tell_when_a_message_arrives(capture)

        await bot.on_message(a_message(channel=FakeChannel(id=4242)))

        assert capture.asked == [4242]
        assert capture.awaited == []

    async def test_nothing_is_wired_up_at_all(self, bot: ShannonBot) -> None:
        """Which is every deployment that has not turned capture on."""
        await bot.on_message(a_message())

    async def test_this_bots_own_mirrored_comment_is_not_sent_back(self, bot: ShannonBot) -> None:
        """The loop this closes: a GitHub comment mirrored into a logged thread would otherwise be
        transcribed straight back to GitHub, carrying the round before it each time."""
        capture = RecordingCapture()
        bot.tell_when_a_message_arrives(capture)

        await bot.on_message(a_message(author=FakeAuthor(bot=True)))

        assert capture.awaited == []

    async def test_a_message_with_no_text_says_so_rather_than_passing_over_quietly(
        self, bot: ShannonBot
    ) -> None:
        """A message content intent granted in name only looks exactly like a thread where people
        post nothing but pictures, and without this it takes an hour to work out which."""
        capture = RecordingCapture()
        bot.tell_when_a_message_arrives(capture)

        await bot.on_message(a_message(content="  "))

        assert capture.said_nothing == [THREAD]
        assert capture.awaited == []

    async def test_a_capture_that_fails_is_logged_rather_than_swallowed(
        self, bot: ShannonBot, caplog: pytest.LogCaptureFixture
    ) -> None:
        """At ERROR with its traceback, where the two deletion handlers log one WARNING line: they
        can fire once per thread in a deleted channel, and a traceback each would bury the log. A
        transcript line dropped here is gone and nothing rebuilds it."""
        capture = RecordingCapture(error=RuntimeError("the database went away"))
        bot.tell_when_a_message_arrives(capture)

        with caplog.at_level("ERROR", logger="shannon.discord_bot.client"):
            await bot.on_message(a_message())

        assert "will not be published" in caplog.text


class TestAMessageTakenBack:
    async def test_a_deletion_in_an_armed_thread_is_honoured(self, bot: ShannonBot) -> None:
        capture = RecordingCapture()
        bot.tell_when_a_message_arrives(capture)

        await bot.on_raw_message_delete(_a_deletion(THREAD, 501))

        assert capture.forgotten == [[501]]

    async def test_a_deletion_anywhere_else_costs_one_lookup(self, bot: ShannonBot) -> None:
        capture = RecordingCapture(armed=set())
        bot.tell_when_a_message_arrives(capture)

        await bot.on_raw_message_delete(_a_deletion(4242, 501))

        assert capture.forgotten == []

    async def test_nothing_wired_up(self, bot: ShannonBot) -> None:
        await bot.on_raw_message_delete(_a_deletion(THREAD, 501))

    async def test_a_purge_is_its_own_event(self, bot: ShannonBot) -> None:
        """Discord sends a bulk delete and no per-message deletion, so without this a moderator
        clearing a stretch of a thread leaves every message in it still queued to publish."""
        capture = RecordingCapture()
        bot.tell_when_a_message_arrives(capture)

        await bot.on_raw_bulk_message_delete(_a_purge(THREAD, [503, 501, 502]))

        assert capture.forgotten == [[501, 502, 503]]

    async def test_a_failure_to_forget_is_logged(
        self, bot: ShannonBot, caplog: pytest.LogCaptureFixture
    ) -> None:
        capture = RecordingCapture(error=RuntimeError("no"))
        bot.tell_when_a_message_arrives(capture)

        with caplog.at_level("ERROR", logger="shannon.discord_bot.client"):
            await bot.on_raw_message_delete(_a_deletion(THREAD, 501))

        assert "may still publish" in caplog.text


def _a_deletion(channel_id: int, message_id: int) -> discord.RawMessageDeleteEvent:
    """The real payload rather than a stand-in, built from the shape Discord sends."""
    return discord.RawMessageDeleteEvent(
        {"id": message_id, "channel_id": channel_id, "guild_id": 1}
    )


def _a_purge(channel_id: int, message_ids: list[int]) -> discord.RawBulkMessageDeleteEvent:
    return discord.RawBulkMessageDeleteEvent(
        {"ids": [str(one) for one in message_ids], "channel_id": channel_id, "guild_id": 1}
    )
