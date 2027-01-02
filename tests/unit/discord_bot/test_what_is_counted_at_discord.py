"""What the metrics say about the work with Discord, read off the page after it. Issue #218.

discord.py's real client against its REST API on loopback. Whether aiohttp's trace is told of a
request, and what of it, is exactly what a stand-in for the client could not show.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from unittest.mock import MagicMock

import aiohttp
import discord
import prometheus_client
import pytest
from discord.http import Route
from discord.webhook.async_ import AsyncWebhookAdapter, interaction_response_params

from shannon.discord_bot import observing
from shannon.discord_bot.client import ShannonBot
from shannon.discord_bot.errors import (
    ChannelNotFoundError,
    DiscordGatewayError,
    DiscordPermissionError,
    SignedOutError,
    ThreadNotFoundError,
    ThreadStartedEmptyError,
    ThreadStartedSignedOutError,
    ThreadStartedWithoutPermissionError,
)
from shannon.discord_bot.observing import operation_of, outcome_of, result_of, without_an_answer
from shannon.discord_bot.panels import Panel
from shannon.discord_bot.responses import refused
from shannon.discord_bot.rest_client import RestThreadGateway, SignedInClient
from shannon.metrics import DiscordOperation, Outcome, Result
from tests.support.discord_api import (
    FORUM,
    GUILD,
    TOKEN,
    DiscordApi,
    answering,
    discord_api,
    limited,
)
from tests.support.numbers import Numbers

REQUESTS = "shannon_discord_requests_total"
TIMED = "shannon_discord_request_duration_seconds_count"
WAITS = "shannon_discord_rate_limit_wait_seconds_count"
WAITED = "shannon_discord_rate_limit_wait_seconds_sum"
OPERATIONS = "shannon_discord_thread_operations_total"

CHANNEL = 99
THREAD = 500
PANEL = Panel.of_text("**octocat** closed this")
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
def gateway(client: SignedInClient) -> RestThreadGateway:
    return RestThreadGateway(client)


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


class TestTheSecretInAnAddress:
    SECRET = "aW50ZXJhY3Rpb246MTIzNDU2Nzg5"

    async def test_an_answer_to_a_command_is_counted_without_it(
        self,
        api: DiscordApi,
        client: SignedInClient,
        numbers: Numbers,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """discord.py sends these past its own `request`, over the same connection. The token in
        the address lets anybody answer as the bot for fifteen minutes."""
        caplog.set_level(logging.INFO)
        session: aiohttp.ClientSession = vars(client.http)["_HTTPClient__session"]
        path = f"interactions/424242/{self.SECRET}/callback"
        # Limited in both ways as well, since those are the ones that write a line.
        api.first[path] = [limited(0), answering(429)]

        with pytest.raises(discord.HTTPException):
            await AsyncWebhookAdapter().create_interaction_response(
                424242,
                self.SECRET,
                session=session,
                params=interaction_response_params(type=5),
            )

        assert numbers.counted(REQUESTS) == {("reply", "rate_limited"): 2}
        ours = [one.getMessage() for one in caplog.records if one.name.startswith("shannon")]
        assert ours, "nothing was said, so nothing was checked"
        for secret in (self.SECRET, "424242"):
            assert secret not in numbers.text
            assert all(secret not in line for line in ours)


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


class TestALimit:
    @pytest.mark.parametrize("scope", ["global", "shared", "user"])
    async def test_a_429_says_whose_limit_it_was_and_how_long(
        self,
        api: DiscordApi,
        client: SignedInClient,
        numbers: Numbers,
        no_sleep: list[float],
        scope: str,
    ) -> None:
        api.first[f"channels/{CHANNEL}"] = [limited(7.5, scope=scope)]

        await read(client)

        kind = "route" if scope == "user" else scope
        assert numbers.counted(WAITS) == {(kind,): 1}
        assert numbers.of(WAITED, kind=kind) == 7.5
        assert numbers.counted(REQUESTS) == {("channel", "rate_limited"): 1, ("channel", "ok"): 1}

    async def test_being_turned_away_in_front_of_discord_is_said(
        self,
        api: DiscordApi,
        client: SignedInClient,
        numbers: Numbers,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """discord.py raises and writes nothing, and it is the one that does not pass by itself."""
        api.first[f"channels/{CHANNEL}"] = [answering(429, retry_after="600")]

        with caplog.at_level(logging.WARNING), pytest.raises(discord.HTTPException):
            await read(client)

        assert numbers.counted(WAITS) == {("cloudflare",): 1}
        assert numbers.of(WAITED, kind="cloudflare") == 600
        assert caplog.messages == [
            "a request was turned away in front of Discord (channel), which is what too many "
            "refused requests lead to"
        ]

    @pytest.mark.parametrize("said", ["", "soon", "nan", "inf", "-5"])
    async def test_a_wait_that_is_not_a_number_of_seconds_is_none(
        self, api: DiscordApi, client: SignedInClient, numbers: Numbers, said: str
    ) -> None:
        """One `nan` would make the sum one for as long as the process runs."""
        api.first[f"channels/{CHANNEL}"] = [answering(429, retry_after=said)]

        with pytest.raises(discord.HTTPException):
            await read(client)

        assert numbers.of(WAITED, kind="cloudflare") == 0


class TestARequestThatIsHeldBack:
    """discord.py knows a limit is reached, and sleeps. No 429 and no line in its log says so."""

    @pytest.fixture(autouse=True)
    def worth_it_sooner(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(observing, "WORTH_COUNTING_SECONDS", 0.2)
        monkeypatch.setattr(observing, "WORTH_A_LINE_SECONDS", 0.6)

    def lines(self, caplog: pytest.LogCaptureFixture) -> list[str]:
        """What was said, without the seconds: a slow machine makes them more."""
        return sorted(re.sub(r"\b\d+s\b", "Ns", line) for line in caplog.messages)

    def spent(self, api: DiscordApi, seconds: float) -> None:
        """The next answer says that it was the last one for a while."""
        api.first[f"channels/{CHANNEL}"] = [
            answering(
                200,
                x_ratelimit_bucket="abc",
                x_ratelimit_limit="1",
                x_ratelimit_remaining="0",
                x_ratelimit_reset_after=f"{seconds}",
            )
        ]

    async def answered(self, client: SignedInClient) -> asyncio.Future[object]:
        """One that has its answer, and is still kept because it used up the limit."""
        reading = asyncio.ensure_future(read(client))
        async with asyncio.timeout(PROMPTLY):
            while not any(bucket.expires for bucket in client.http._buckets.values()):
                await asyncio.sleep(0.01)
        return reading

    async def test_the_one_that_used_up_the_limit_is_kept_after_its_answer(
        self,
        api: DiscordApi,
        client: SignedInClient,
        numbers: Numbers,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(observing, "WORTH_A_LINE_SECONDS", 30)
        self.spent(api, 0.4)

        await read(client)

        assert numbers.counted(WAITS) == {("held_back",): 1}
        # The clock of Windows moves in steps, so a little less than the 0.4 is possible.
        assert 0.3 < (numbers.of(WAITED, kind="held_back") or 0) < 20
        assert numbers.counted(REQUESTS) == {("channel", "ok"): 1}, "the wait is no request"
        assert caplog.messages == [], "a short one is not worth a line"

    async def test_it_is_noticed_in_the_main_process_too(
        self, api: DiscordApi, numbers: Numbers
    ) -> None:
        bot = ShannonBot(explain_error=lambda error: refused("no"))
        await bot.login(TOKEN)
        self.spent(api, 0.4)

        await read(bot)
        await bot.close()

        assert numbers.counted(WAITS) == {("held_back",): 1}

    async def test_one_behind_it_is_kept_before_it_is_sent(
        self,
        api: DiscordApi,
        client: SignedInClient,
        numbers: Numbers,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        self.spent(api, 1.2)
        first = await self.answered(client)

        await asyncio.gather(first, read(client))

        assert numbers.counted(WAITS) == {("held_back",): 1, ("queued",): 1}
        assert self.lines(caplog) == [
            "Discord's rate limit held a request back for Ns after its answer (channel)",
            "a request to Discord waited Ns for its turn (channel), behind a rate limit or a "
            "slower request",
        ]

    async def test_one_behind_a_slow_one_is_not_put_down_to_a_limit(
        self, api: DiscordApi, client: SignedInClient, numbers: Numbers
    ) -> None:
        """discord.py sends one at a time until it knows the limit, and an outage gives it none."""
        api.holds[f"channels/{CHANNEL}"] = asyncio.Event()
        asyncio.get_running_loop().call_later(0.5, api.holds[f"channels/{CHANNEL}"].set)

        await asyncio.gather(read(client), read(client))

        assert numbers.counted(WAITS) == {("queued",): 1}

    async def test_an_answer_that_is_slow_to_arrive_is_no_limit(
        self, api: DiscordApi, client: SignedInClient, numbers: Numbers
    ) -> None:
        """aiohttp says it is answered when the start is there. This one never gets further."""
        api.stalls[f"channels/{CHANNEL}"] = asyncio.Event()

        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.8):
                await read(client)
        api.stalls[f"channels/{CHANNEL}"].set()

        assert numbers.counted(REQUESTS) == {("channel", "ok"): 1}
        assert numbers.counted(WAITS) == {}

    async def test_one_given_up_while_it_was_held_counts_too(
        self,
        api: DiscordApi,
        client: SignedInClient,
        numbers: Numbers,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The delivery worker stops a delivery after sixty seconds, and a limit can be longer."""
        self.spent(api, 60)
        first = await self.answered(client)

        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.8):
                await read(client)

        assert numbers.counted(WAITS) == {("queued",): 1}
        assert numbers.counted(REQUESTS) == {("channel", "ok"): 1}, "it was never sent"
        assert self.lines(caplog) == [
            "a request to Discord was given up after it waited Ns for its turn (channel), behind a "
            "rate limit or a slower request"
        ]
        first.cancel()
        await asyncio.wait({first})
        assert numbers.counted(WAITS) == {("queued",): 1, ("held_back",): 1}

    async def test_the_sleep_before_trying_again_is_no_limit(
        self,
        api: DiscordApi,
        client: SignedInClient,
        numbers: Numbers,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """discord.py sleeps after the last of five failures too, and then gives up."""
        sleep = asyncio.sleep
        monkeypatch.setattr(asyncio, "sleep", lambda seconds: sleep(0.3))
        api.first[f"channels/{CHANNEL}"] = [answering(502) for _ in range(5)]

        with pytest.raises(discord.DiscordServerError):
            await read(client)

        assert numbers.counted(REQUESTS) == {("channel", "server_error"): 5}
        assert numbers.counted(WAITS) == {}

    async def test_waiting_for_another_requests_global_limit_is_queueing(
        self, client: SignedInClient, numbers: Numbers
    ) -> None:
        gate = client.http._global_over
        gate.clear()
        asyncio.get_running_loop().call_later(0.4, gate.set)

        await read(client)

        assert numbers.counted(WAITS) == {("queued",): 1}

    async def test_the_sleep_after_a_429_is_not_counted_twice(
        self, api: DiscordApi, client: SignedInClient, numbers: Numbers
    ) -> None:
        """Stopped in the middle of it, so that no later answer covers up what was noted."""
        api.first[f"channels/{CHANNEL}"] = [limited(60)]

        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.8):
                await read(client)

        assert numbers.counted(WAITS) == {("route",): 1}


Act = Callable[[RestThreadGateway], Awaitable[object]]

ACTS: dict[str, Act] = {
    "open": lambda g: g.create(channel_id=CHANNEL, name="new", panel=PANEL),
    "update": lambda g: g.update(thread_id=THREAD, message_id=None, name="n", panel=PANEL),
    "post": lambda g: g.post(thread_id=THREAD, panel=PANEL),
    "post_in_channel": lambda g: g.post_in_channel(channel_id=THREAD, panel=PANEL),
    "revise": lambda g: g.revise(thread_id=THREAD, message_id=1, panel=PANEL),
    "shut": lambda g: g.set_shut(thread_id=THREAD, shut=True),
    "archive": lambda g: g.archive(thread_id=THREAD),
    "delete": lambda g: g.delete(thread_id=THREAD),
    "look_up": lambda g: g.is_archived(thread_id=THREAD),
}


class TestWhatIsDoneToAThread:
    @pytest.mark.parametrize("operation", ACTS)
    async def test_each_that_works(
        self, gateway: RestThreadGateway, numbers: Numbers, operation: str
    ) -> None:
        await ACTS[operation](gateway)

        assert numbers.counted(OPERATIONS) == {(operation, "ok"): 1}

    @pytest.mark.parametrize("operation", ACTS)
    async def test_each_that_a_missing_permission_stops(
        self,
        api: DiscordApi,
        gateway: RestThreadGateway,
        numbers: Numbers,
        caplog: pytest.LogCaptureFixture,
        operation: str,
    ) -> None:
        """And each leaves the line the alert sends somebody to, with the place in it. Not every
        caller says so: `delete` says something else, and a bot that was removed something else
        again."""
        where = CHANNEL if operation == "open" else THREAD
        api.refuses[f"channels/{where}"] = 403

        with suppress(DiscordPermissionError):
            await ACTS[operation](gateway)

        assert numbers.counted(OPERATIONS) == {(operation, "missing_permission"): 1}
        (line,) = [one for one in caplog.messages if one.startswith("missing a permission")]
        assert line.startswith(
            "missing a permission in Discord, or not in that server any more "
            f"({operation}, in channel or thread {where}): Discord will not let the bot"
        )

    async def test_asking_where_a_thread_is_counts_as_looking_it_up(
        self, gateway: RestThreadGateway, numbers: Numbers
    ) -> None:
        assert await gateway.channel_of(thread_id=THREAD) == CHANNEL

        assert numbers.counted(OPERATIONS) == {("look_up", "ok"): 1}

    async def test_a_thread_opened_in_a_forum_is_one_as_well(
        self, api: DiscordApi, gateway: RestThreadGateway, numbers: Numbers
    ) -> None:
        api.channel(98, kind=FORUM)

        await gateway.create(channel_id=98, name="new", panel=PANEL)

        assert numbers.counted(OPERATIONS) == {("open", "ok"): 1}

    async def test_looking_for_a_member_is_counted(
        self, gateway: RestThreadGateway, numbers: Numbers
    ) -> None:
        """A client with no connection knows no servers, so this is the answer here every time."""
        with pytest.raises(DiscordGatewayError):
            await gateway.member(guild_id=GUILD, user_id=7)

        assert numbers.counted(OPERATIONS) == {("find_member", "unreachable"): 1}

    async def test_a_thread_that_is_gone(
        self, gateway: RestThreadGateway, numbers: Numbers
    ) -> None:
        with pytest.raises(ThreadNotFoundError):
            await gateway.post(thread_id=404, panel=PANEL)

        assert numbers.counted(OPERATIONS) == {("post", "gone"): 1}

    async def test_a_discord_that_cannot_be_reached(
        self, api: DiscordApi, gateway: RestThreadGateway, numbers: Numbers
    ) -> None:
        await api.server.close()

        with pytest.raises(DiscordGatewayError):
            await gateway.post(thread_id=THREAD, panel=PANEL)

        assert numbers.counted(OPERATIONS) == {("post", "unreachable"): 1}


def _from(error: BaseException, reason: BaseException) -> BaseException:
    error.__cause__ = reason
    return error


_REFUSED = discord.HTTPException(MagicMock(status=400), "no")


@pytest.mark.parametrize(
    ("error", "result"),
    [
        (ChannelNotFoundError("gone"), Result.GONE),
        (SignedOutError("reset"), Result.SIGNED_OUT),
        (_from(DiscordGatewayError("no"), _REFUSED), Result.REFUSED),
        (_from(DiscordGatewayError("no answer"), TimeoutError()), Result.UNREACHABLE),
        (DiscordGatewayError("the gateway is not connected"), Result.UNREACHABLE),
        # A thread that was opened and left empty: what stopped the message in it.
        (
            _from(
                ThreadStartedEmptyError("no", thread_id=1),
                _from(DiscordGatewayError("no"), _REFUSED),
            ),
            Result.REFUSED,
        ),
        (ThreadStartedWithoutPermissionError("no", thread_id=1), Result.MISSING_PERMISSION),
        (ThreadStartedSignedOutError("reset", thread_id=1), Result.SIGNED_OUT),
        (asyncio.CancelledError(), Result.CANCELLED),
        (AttributeError("a bug"), Result.OTHER),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, BaseException) else value,
)
def test_an_error_says_what_became_of_it(error: BaseException, result: Result) -> None:
    assert result_of(error) is result


class TestNumbersThatCannotBeKept:
    @pytest.fixture(autouse=True)
    def broken(self, numbers: Numbers, monkeypatch: pytest.MonkeyPatch) -> None:
        def fails(*args: object, **kwargs: object) -> None:
            raise RuntimeError("no room")

        for kind in (prometheus_client.Counter, prometheus_client.Histogram):
            monkeypatch.setattr(kind, "labels", fails)

    async def test_the_work_is_done_all_the_same(
        self, api: DiscordApi, gateway: RestThreadGateway, no_sleep: list[float]
    ) -> None:
        api.first[f"channels/{THREAD}"] = [limited(1)]

        assert await gateway.post(thread_id=THREAD, panel=PANEL)

    async def test_an_error_in_it_is_still_the_error(
        self, api: DiscordApi, gateway: RestThreadGateway
    ) -> None:
        api.refuses[f"channels/{THREAD}"] = 403

        with pytest.raises(DiscordPermissionError):
            await gateway.post(thread_id=THREAD, panel=PANEL)
