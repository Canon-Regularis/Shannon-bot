"""The real assembly, run once.

Everything else stands something in: the container tests fake Discord and GitHub, the lifespan
tests fake the bot and the worker. Nothing exercised `build_app` itself, which is the only place
the real ShannonBot, the real thread gateway and the real container are put together. Each of
those steps can break without another test noticing, and running it once is what catches that.

No database or network is touched. Building an engine connects to nothing, and a Discord client
does not reach the gateway until it is started.
"""

from __future__ import annotations

import logging
import runpy
from collections.abc import Iterator
from typing import Any

import discord
import pytest
import uvicorn
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

import shannon.main
from shannon.api.access_log import ACCESS_LOGGER, DropReadsOfTheNumbers, StripOAuthQuery
from shannon.config import Settings
from shannon.container import Container
from shannon.db.session import POOL_TIMEOUT_SECONDS
from shannon.discord_bot.client import ExplainError, ShannonBot
from shannon.logs import JsonFormatter, TextFormatter
from shannon.main import HTTP_GRACE_SECONDS, build_app, configure_logging, run
from shannon.services.transcripts.log import ConversationLog

SETTINGS = Settings(github_webhook_secret=SecretStr("x"))


@pytest.fixture
def app() -> FastAPI:
    return build_app(SETTINGS)


def test_the_whole_thing_assembles(app: FastAPI) -> None:
    """The bot, the gateway that needs it, the container that needs the gateway, and the
    lifespan that needs all three. Anything raising in that chain fails here."""
    assert isinstance(app, FastAPI)


async def test_it_serves_the_two_routes(app: FastAPI) -> None:
    """Asked rather than introspected: FastAPI wraps an included router in something whose
    `path` is not the route's, so reading the table tells you less than a request does."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        health = await client.get("/health")
        webhook = await client.post("/webhooks/github")

    assert health.status_code == 200
    # No headers, so the route rejects it. What matters is that something answered.
    assert webhook.status_code == 400


def test_the_endpoint_is_given_a_queue_to_write_to(app: FastAPI) -> None:
    """Without one the route handles deliveries inline, which is what the queue exists to stop.
    That fallback is for route-level tests and must never be what production gets."""
    assert app.state.delivery_queue is not None


def test_the_router_is_wired_to_a_handler_for_every_event(app: FastAPI) -> None:
    for event in (
        "pull_request",
        "issues",
        "issue_comment",
        "pull_request_review",
        "pull_request_review_comment",
    ):
        assert app.state.event_router.handles(event), f"{event} would be dropped on arrival"


def test_the_settings_it_was_given_are_the_ones_it_uses(app: FastAPI) -> None:
    assert app.state.settings is SETTINGS


class _GoneChannel(discord.abc.GuildChannel):
    """Enough of a Discord channel for the listener, which reads one attribute."""

    def __init__(self, channel_id: int) -> None:
        self.id = channel_id


class TestTheThreadDeleteListener:
    """The one piece of assembly that has no other way of showing itself.

    Every other step in `build_app` is load-bearing on the first request: a container that does
    not build raises here, a route that is not included answers 404, a queue that is not passed
    shows up as inline delivery. A listener that is never wired changes nothing until somebody
    deletes a thread in a running server, and then it changes nothing visibly either, because
    the whole point of it is to notice something silent. Both halves were covered, the bot's in
    `tests/unit/discord_bot/test_client.py` and the container's in `test_thread_recovery.py`,
    and the line joining them was missing.
    """

    async def test_a_deleted_thread_reaches_the_thing_that_owns_the_row(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Through the real assembly and the real event handler, with only the last step stood
        in for: what `forget_thread` does with the id has its own tests and needs a database.

        The bot is caught on its way out of the constructor because `build_app` keeps it inside
        the lifespan and hands back an app. Anything short of this passes with the wire cut.
        """
        built: list[ShannonBot] = []
        letting_go: list[int] = []
        real = ShannonBot

        def remember(*, explain_error: ExplainError, capture_messages: bool = False) -> ShannonBot:
            bot = real(explain_error=explain_error, capture_messages=capture_messages)
            built.append(bot)
            return bot

        async def record(self: Container, thread_id: int) -> None:
            letting_go.append(thread_id)

        monkeypatch.setattr(shannon.main, "ShannonBot", remember)
        monkeypatch.setattr(Container, "forget_thread", record)

        build_app(SETTINGS)

        assert len(built) == 1, "build_app made no bot"
        await built[0].on_raw_thread_delete(
            discord.RawThreadDeleteEvent({"id": 4242, "type": 11, "guild_id": 1, "parent_id": 2})
        )

        assert letting_go == [4242], "a deleted thread never reached the container"

    async def test_a_deleted_channel_reaches_it_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The second half of the same wiring, and the half nothing else can do: Discord reports
        a thread deleted with its channel only while discord.py still has it cached."""
        built: list[ShannonBot] = []
        letting_go: list[int] = []
        real = ShannonBot

        def remember(*, explain_error: ExplainError, capture_messages: bool = False) -> ShannonBot:
            bot = real(explain_error=explain_error, capture_messages=capture_messages)
            built.append(bot)
            return bot

        async def record(self: Container, channel_id: int) -> None:
            letting_go.append(channel_id)

        monkeypatch.setattr(shannon.main, "ShannonBot", remember)
        monkeypatch.setattr(Container, "forget_channel", record)

        build_app(SETTINGS)

        assert len(built) == 1, "build_app made no bot"
        await built[0].on_guild_channel_delete(_GoneChannel(99))

        assert letting_go == [99], "a deleted channel never reached the container"

    async def test_a_new_session_reaches_the_conversation_log(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue #306. A thread or channel deleted while the bot was away is announced by nothing
        else."""
        built: list[ShannonBot] = []
        asked: list[None] = []
        real = ShannonBot

        def remember(*, explain_error: ExplainError, capture_messages: bool = False) -> ShannonBot:
            bot = real(explain_error=explain_error, capture_messages=capture_messages)
            built.append(bot)
            return bot

        async def record(self: ConversationLog) -> None:
            asked.append(None)

        monkeypatch.setattr(shannon.main, "ShannonBot", remember)
        monkeypatch.setattr(ConversationLog, "check_the_logged_threads", record)

        build_app(SETTINGS)

        assert len(built) == 1, "build_app made no bot"
        await built[0].on_ready()

        assert asked == [None], "a new session never reached the conversation log"


class TestStartingTheProcess:
    """`run` is the entry point the console script calls, and nothing had ever called it."""

    def test_the_port_it_serves_on_is_the_configured_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SHANNON_API_HOST and SHANNON_API_PORT are documented settings that nothing read.

        Bound to the wrong port the process comes up, answers its own health check, and takes
        no delivery, because GitHub is posting somewhere nothing is listening.
        """
        served: dict[str, object] = {}

        def fake_run(app: object, **kwargs: object) -> None:
            served.update(kwargs)
            served["app"] = app

        monkeypatch.setattr("shannon.main.uvicorn.run", fake_run)
        monkeypatch.setattr("shannon.main.get_settings", lambda: SETTINGS)
        monkeypatch.setattr("shannon.main.configure_logging", lambda settings: None)

        run()

        assert served["host"] == SETTINGS.api_host
        assert served["port"] == SETTINGS.api_port
        assert isinstance(served["app"], FastAPI)

    def test_stopping_waits_only_so_long_for_an_open_request(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Uvicorn's own default is to wait for ever, and only then to start the shutdown (#272).

        What that does on a real socket is in
        `test_a_stalled_request_does_not_hold_the_stop.py`.
        """
        served: dict[str, object] = {}
        monkeypatch.setattr("shannon.main.uvicorn.run", lambda app, **kwargs: served.update(kwargs))
        monkeypatch.setattr("shannon.main.get_settings", lambda: SETTINGS)
        monkeypatch.setattr("shannon.main.configure_logging", lambda settings: None)
        monkeypatch.setattr("shannon.main.build_app", lambda settings: None)

        run()

        assert served["timeout_graceful_shutdown"] == HTTP_GRACE_SECONDS

    def test_uvicorn_writes_through_the_same_handler(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Issue #216. Its own would print a traceback with nothing hidden in it. And each request
        starts with nothing in its context, or it could carry the delivery of the one before."""
        served: dict[str, object] = {}
        monkeypatch.setattr("shannon.main.uvicorn.run", lambda app, **kwargs: served.update(kwargs))
        monkeypatch.setattr("shannon.main.get_settings", lambda: SETTINGS)
        monkeypatch.setattr("shannon.main.configure_logging", lambda settings: None)
        monkeypatch.setattr("shannon.main.build_app", lambda settings: None)

        run()

        assert served["log_config"] is None
        assert served["reset_contextvars"] is True

    def test_a_delivery_waiting_for_a_connection_is_answered_before_it_is_cut(self) -> None:
        """A saturated pool is answered 503 once its wait is over. A grace that ended first would
        cut a delivery GitHub is still waiting on, and GitHub does not send it again (#272)."""
        assert HTTP_GRACE_SECONDS > POOL_TIMEOUT_SECONDS

    def test_the_access_log_is_kept_free_of_oauth_secrets_before_serving(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Installed before uvicorn starts, so the first sign-in is covered as well (#266)."""
        access = logging.getLogger(ACCESS_LOGGER)
        monkeypatch.setattr(access, "filters", [])
        installed_when_served: list[bool] = []

        def fake_run(app: object, **kwargs: object) -> None:
            installed_when_served.append(
                any(isinstance(found, StripOAuthQuery) for found in access.filters)
            )

        monkeypatch.setattr("shannon.main.uvicorn.run", fake_run)
        monkeypatch.setattr("shannon.main.get_settings", lambda: SETTINGS)
        monkeypatch.setattr("shannon.main.configure_logging", lambda settings: None)

        run()

        assert installed_when_served == [True]

    def test_running_the_module_as_a_script_starts_the_same_thing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """There are two ways in and only one of them is documented.

        `uv run shannon` goes through the console script in pyproject, which is `run` and is
        covered above. `python -m shannon.main` goes through the guard at the bottom of the
        file, which nothing else executes.

        Run by path rather than by module name: the module is already imported here, and
        `run_module` warns that re-executing one in that state behaves unpredictably. Patched at
        uvicorn and at logging rather than in `shannon.main`, because this gives the file a
        fresh namespace and a patch of the imported module would not be in it.
        """
        started: list[object] = []
        monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: started.append(app))
        monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: None)

        runpy.run_path(shannon.main.__file__, run_name="__main__")

        assert len(started) == 1, "python -m shannon.main did not start the app"
        assert isinstance(started[0], FastAPI)

    @pytest.fixture
    def levels_put_back(self) -> Iterator[None]:
        """`configure_logging` sets the libraries' own, which every other test here shares."""
        names = (None, "discord", "httpcore", "httpx", "pydantic_settings", "uvicorn")
        before = {name: logging.getLogger(name).level for name in names}
        access = logging.getLogger(ACCESS_LOGGER)
        filters = list(access.filters)
        yield
        access.filters = filters
        for name, level in before.items():
            logging.getLogger(name).setLevel(level)

    @pytest.mark.usefixtures("levels_put_back")
    def test_logging_is_set_up_from_the_configured_level(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Checked through basicConfig rather than by reading the root logger back, which other
        tests in this process share and would be left holding whatever this set."""
        configured: dict[str, object] = {}
        monkeypatch.setattr("shannon.main.logging.basicConfig", lambda **kw: configured.update(kw))

        configure_logging(Settings(log_level="warning"))

        assert configured["level"] == "WARNING"

    @pytest.mark.usefixtures("levels_put_back")
    def test_reads_of_the_numbers_are_left_out_of_the_access_log(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Here rather than in `run`, because both kinds of process come through here (#218)."""
        monkeypatch.setattr("shannon.main.logging.basicConfig", lambda **_: None)
        access = logging.getLogger(ACCESS_LOGGER)
        access.filters = []

        configure_logging(Settings())

        assert [type(installed) for installed in access.filters] == [DropReadsOfTheNumbers]

    @pytest.mark.usefixtures("levels_put_back")
    @pytest.mark.parametrize(("asked", "made"), [("json", JsonFormatter), ("text", TextFormatter)])
    def test_and_from_the_configured_format(
        self, asked: str, made: type[logging.Formatter], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """One handler, and it knows this deployment's own secrets (#216)."""
        configured: dict[str, Any] = {}
        monkeypatch.setattr("shannon.main.logging.basicConfig", lambda **kw: configured.update(kw))

        configure_logging(
            Settings.model_validate({"log_format": asked, "discord_token": "a-token-of-ours-1234"})
        )

        (handler,) = configured["handlers"]
        assert isinstance(handler.formatter, made)
        record = logging.makeLogRecord({"msg": "it is a-token-of-ours-1234"})
        assert "a-token-of-ours-1234" not in handler.format(record)

    @pytest.mark.usefixtures("levels_put_back")
    def test_debug_is_not_for_the_libraries_that_print_messages(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue #216. discord.py prints every message it is sent there, and its tokens."""
        monkeypatch.setattr(
            "shannon.main.logging.basicConfig",
            lambda *, level, handlers: logging.getLogger().setLevel(level),
        )

        configure_logging(Settings(log_level="debug"))

        assert logging.getLogger("discord.gateway").getEffectiveLevel() == logging.INFO
        assert logging.getLogger("shannon").getEffectiveLevel() == logging.DEBUG
