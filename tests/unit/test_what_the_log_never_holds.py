"""Secrets, tokens, auth headers and what people said, through the handler both processes write
with. Issue #216.

Every credential-shaped string here is put together from parts. Whole, it would trip the secret
scanner this repository is pushed through.
"""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import time
from collections.abc import Callable
from typing import Literal

import pytest
from pydantic import SecretStr

from shannon.config import Settings
from shannon.logs import JsonFormatter, bound
from tests.support.log_lines import Written, written
from tests.unit.test_config_secrecy import LEAKS, with_every_secret

pytestmark = pytest.mark.unit

logger = logging.getLogger("shannon.test")

Form = Literal["json", "text"]
FORMS: tuple[Form, ...] = ("json", "text")

PAYLOAD = "abcDEF0123456789" * 2
JWT = ".".join(("ey" + "J" + PAYLOAD, PAYLOAD, "sig" + PAYLOAD))
DISCORD = ".".join(("M" + PAYLOAD[:25], "Gabc12", PAYLOAD))
PEM = "\n".join(
    ("-----BEGIN RSA " + "PRIVATE KEY-----", PAYLOAD, PAYLOAD, "-----END RSA " + "PRIVATE KEY-----")
)

# What goes in, and the part of it that must not come out.
SHAPES = [
    pytest.param("gh" + "p_" + PAYLOAD, PAYLOAD, id="personal token"),
    pytest.param("gh" + "s_" + PAYLOAD, PAYLOAD, id="installation token"),
    pytest.param("github" + "_pat_" + PAYLOAD, PAYLOAD, id="fine-grained token"),
    pytest.param(JWT, PAYLOAD, id="the App's own token"),
    pytest.param(DISCORD, PAYLOAD, id="bot token"),
    pytest.param(f"Bearer {PAYLOAD}", PAYLOAD, id="bearer"),
    pytest.param(f"Illegal header value b'Bearer {PAYLOAD}\\n'", PAYLOAD, id="illegal header"),
    pytest.param(f"{{'Authorization': 'Bot {PAYLOAD}'}}", PAYLOAD, id="header in a dict"),
    pytest.param(f"(b'authorization', b'token {PAYLOAD}')", PAYLOAD, id="header as bytes"),
    pytest.param(f"Authorization: {PAYLOAD}", PAYLOAD, id="header with no scheme"),
    pytest.param(PEM, PAYLOAD, id="private key"),
    pytest.param(PEM[:60], PAYLOAD[:20], id="private key cut short"),
    pytest.param(
        f"https://discord.com/api/v10/interactions/123/{PAYLOAD}/callback",
        PAYLOAD,
        id="answering a command",
    ),
    pytest.param(
        f"https://discord.com/api/v10/webhooks/123/{PAYLOAD}?wait=1", PAYLOAD, id="a follow-up"
    ),
    pytest.param(
        f"https://raw.githubusercontent.com/o/r/f?token={PAYLOAD}", PAYLOAD, id="link with a token"
    ),
    pytest.param(f"/oauth/github/callback?code=c0de&state={PAYLOAD}", "c0de", id="sign-in code"),
    pytest.param(
        f"null value in column\nDETAIL:  Failing row contains (1, {PAYLOAD}\nand more, 2).\n"
        "HINT:  try again",
        "and more",
        id="a row Postgres refused",
    ),
    pytest.param(
        f"no row\nDETAIL:  Key (body)=(The above {PAYLOAD}\n\nThe above {PAYLOAD}) is not present.",
        PAYLOAD,
        id="a row that talks like a traceback",
    ),
    pytest.param(f"state%3Dgh{'p_'}{PAYLOAD}", PAYLOAD, id="token behind an escape"),
    pytest.param(f"token_gh{'p_'}{PAYLOAD}", PAYLOAD, id="token behind a name"),
    pytest.param(repr(f"\ngh{'p_'}{PAYLOAD}"), PAYLOAD, id="token behind a line break"),
    pytest.param(f"sent Bot {PAYLOAD} along", PAYLOAD, id="bot outside a header"),
    pytest.param(f"sent Basic {PAYLOAD} along", PAYLOAD, id="basic outside a header"),
    pytest.param(f"https://h/cb?access_token={PAYLOAD}", PAYLOAD, id="access token in a link"),
    pytest.param(f"https://h/cb?a=1&refresh_token={PAYLOAD}", PAYLOAD, id="refresh token in one"),
    pytest.param(f"https://h/cb?client_secret={PAYLOAD}", PAYLOAD, id="client secret in one"),
    pytest.param(
        f'invalid input value for enum item_state: "{PAYLOAD}"', PAYLOAD, id="a value no enum has"
    ),
    pytest.param(
        f"invalid input for query argument $2: '{PAYLOAD}'... ('utf-8' codec)",
        PAYLOAD,
        id="a value asyncpg refused",
    ),
    pytest.param(
        f"invalid input for query argument $2 in element #3 of executemany() sequence: '{PAYLOAD}'",
        PAYLOAD,
        id="one of many asyncpg refused",
    ),
    pytest.param(
        f'invalid input syntax for type integer: "{PAYLOAD}"', PAYLOAD, id="a value of another type"
    ),
]


@pytest.fixture
def settings() -> Settings:
    return with_every_secret()


def as_a_message(said: str) -> None:
    logger.error(said)


def as_an_argument(said: str) -> None:
    logger.error("it failed: %s", said)


def as_an_error(said: str) -> None:
    try:
        raise RuntimeError(said)
    except RuntimeError:
        logger.exception("it failed")


def as_what_an_error_came_from(said: str) -> None:
    try:
        try:
            raise ValueError(said)
        except ValueError as cause:
            raise RuntimeError("something else") from cause
    except RuntimeError:
        logger.exception("it failed")


WAYS = (as_a_message, as_an_argument, as_an_error, as_what_an_error_came_from)


def assert_written_without(log: Written, secret: str) -> None:
    assert "[hidden]" in log.text, "nothing was hidden, so nothing was tested"
    assert secret not in log.text
    assert json.dumps(secret)[1:-1] not in log.text, "it is there with its line breaks escaped"


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("says", WAYS)
class TestHoweverItGetsThere:
    @pytest.mark.parametrize(("said", "secret"), SHAPES)
    def test_what_looks_like_a_credential_is_hidden(
        self, said: str, secret: str, says: Callable[[str], None], form: Form
    ) -> None:
        with written(form) as log:
            says(said)

        assert_written_without(log, secret)

    @pytest.mark.parametrize("secret", LEAKS)
    def test_every_secret_in_the_settings_is_hidden(
        self, secret: str, says: Callable[[str], None], form: Form, settings: Settings
    ) -> None:
        """These look like nothing in particular, so only knowing them can find them."""
        with written(form, secrets=settings.secrets()) as log:
            says(f"before {secret} after")

        assert_written_without(log, secret)
        assert "before" in log.text
        assert "after" in log.text


ROW = f"null value in column\nDETAIL:  Failing row contains (1, {PAYLOAD}).\nHINT:  {PAYLOAD}"


@pytest.mark.parametrize("form", FORMS)
class TestARowPostgresRefused:
    """Its own words, in each of the other ways Python spells an error."""

    def test_with_its_line_breaks_escaped(self, form: Form) -> None:
        with written(form) as log:
            logger.error("it failed: %r", RuntimeError(ROW))

        assert_written_without(log, PAYLOAD)

    def test_in_a_group(self, form: Form) -> None:
        with written(form) as log:
            try:
                raise ExceptionGroup("two of them", [RuntimeError(ROW), LookupError("the other")])
            except ExceptionGroup:
                logger.exception("it failed")

        assert_written_without(log, PAYLOAD)

    async def test_in_a_task_nobody_collected(self, form: Form) -> None:
        async def fails() -> None:
            raise RuntimeError(ROW)

        with written(form) as log:
            task = asyncio.create_task(fails())
            await asyncio.wait({task})
            del task
            gc.collect()

        assert "never retrieved" in log.text
        assert_written_without(log, PAYLOAD)

    def test_and_what_came_of_it_is_still_there(self, form: Form) -> None:
        with written(form) as log:
            as_what_an_error_came_from(ROW)

        assert_written_without(log, PAYLOAD)
        assert "RuntimeError: something else" in log.text


@pytest.mark.parametrize("form", FORMS)
def test_what_a_line_is_about_is_looked_through_too(form: Form) -> None:
    """Most of it is what somebody sent, and nobody has to have signed it yet."""
    with written(form) as log, bound(delivery_id="gh" + "p_" + PAYLOAD, attempt=2):
        logger.info("said")

    assert_written_without(log, PAYLOAD)
    assert "2" in log.text


# What each shape starts with or is made of, and what could keep one of them looking for its end.
PIECES = [
    "eyJ",
    "eyJ-",
    "eyJaaaaaaaaaa.",
    "a",
    "a-",
    "a.",
    "a ",
    " ",
    "\n",
    "\n ",
    "\n|",
    "\\n",
    "-----BEGIN ",
    "-----BEGIN RSA PRIVATE " + "KEY-----",
    "-----END ",
    "authorization",
    "authorization: ",
    "authorization: a ",
    "Bearer ",
    "Bot",
    "gh" + "p_",
    "/webhooks/1",
    "/webhooks/1/",
    "?code=",
    "DETAIL: ",
    "\nDETAIL:  x",
    "\nDETAIL:  x\n\n",
    "\\nDETAIL:  x\\n",
    "\n[SQL: ",
    "invalid input for query argument ",
    "invalid input syntax for ",
]


@pytest.mark.parametrize("piece", PIECES)
@pytest.mark.parametrize("after", ["", "!", "\n"], ids=["bare", "marked", "broken"])
def test_no_address_can_hold_the_process_up(piece: str, after: str) -> None:
    """Anybody can ask for one this long, and it is written on the event loop.

    One pattern that goes back over what it has read takes minutes over these. The limit is far
    above what a slow machine needs, and far below that.
    """
    record = logging.makeLogRecord({"msg": (piece * (64 * 1024 // len(piece))) + after})
    formatter = JsonFormatter()

    started = time.process_time()
    formatter.format(record)

    assert time.process_time() - started < 2


class TestWhatIsLeftAlone:
    """A log with its own words taken out is no use to whoever has to read it."""

    @pytest.mark.parametrize(
        "said",
        [
            "delivery 7c1e0a52-58b5-11ef-9d3c-0242ac120002 (issues.opened octo/app#12) failed",
            "could not open a thread in channel 123456789012345678",
            "the bot misunderstands nothing",
            "GitHub refused the request for /repos/octo/app/issues/12/comments (403)",
            "the commit is 0123456789abcdef0123456789abcdef01234567",
            "set SHANNON_GITHUB_APP_WEBHOOK_SECRET and restart",
        ],
    )
    def test_an_ordinary_line_is_written_whole(self, said: str) -> None:
        with written() as log:
            logger.info(said)

        assert log.lines[0]["message"] == said

    def test_what_comes_after_a_refused_row_is_still_there(self) -> None:
        with written() as log:
            logger.error(
                "null value\nDETAIL:  Failing row contains (1, hello).\n[SQL: INSERT INTO t]\nmore"
            )

        assert log.lines[0]["message"] == (
            "null value\nDETAIL:  [hidden]\n[SQL: INSERT INTO t]\nmore"
        )

    def test_a_password_as_short_as_the_development_one_is_not_looked_for(self) -> None:
        """It is this project's name, and would be taken out of every line."""
        with written(secrets=Settings().secrets()) as log:
            logger.info("shannon is starting")

        assert log.lines[0]["message"] == "shannon is starting"
        assert log.lines[0]["component"] == "shannon.test"


def test_a_secret_that_holds_another_is_hidden_whole() -> None:
    """Two can start alike, and the rest of the longer one is private too."""
    short = "the-long-password"
    with written(secrets=(short, f"{short}-and-more")) as log:
        logger.info(f"at {short}-and-more")

    assert log.lines[0]["message"] == "at [hidden]"


class TestWhatTheSettingsCallSecret:
    def test_every_credential_is_one(self, settings: Settings) -> None:
        """Read off the types, so a new one is covered by being declared as one."""
        declared = {
            value.get_secret_value() for _, value in settings if isinstance(value, SecretStr)
        }

        assert declared <= set(settings.secrets())

    def test_the_password_is_known_apart_from_the_address_around_it(self) -> None:
        settings = Settings(
            database_url=SecretStr("postgresql+asyncpg://me:long%2Fpass%40word:x@h:5432/d")
        )

        assert {"long%2Fpass%40word:x", "long/pass@word:x"} <= set(settings.secrets())

    @pytest.mark.parametrize(
        "address",
        [
            "postgresql+asyncpg://me@tenant:the-long-password@h:5432/d",
            "postgresql+asyncpg://me:the-long-password@h:5432/d?application_name=a@b",
            "postgresql+asyncpg://h:5432/d?user=me&password=the-long-password&ssl=require",
        ],
    )
    def test_wherever_in_the_address_it_stands(self, address: str) -> None:
        assert "the-long-password" in Settings(database_url=SecretStr(address)).secrets()

    def test_and_so_is_each_board_key(self) -> None:
        settings = Settings(board_credential_key=SecretStr("the-new-key, the-old-key"))

        assert {"the-new-key", "the-old-key"} <= set(settings.secrets())

    def test_one_that_is_not_set_is_not_one(self) -> None:
        """An empty text is in every line there is, between each two letters of it."""
        assert "" not in Settings(database_url=SecretStr("nonsense")).secrets()
