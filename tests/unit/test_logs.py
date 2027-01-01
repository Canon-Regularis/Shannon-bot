"""The two shapes a log line comes in, and the fields it has without being given them. #216."""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import re
import sys
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest

from shannon.logs import (
    Fields,
    JsonFormatter,
    TextFormatter,
    bind,
    bound,
    handler,
    quieten_the_libraries,
)
from tests.support.log_lines import written

pytestmark = pytest.mark.unit

logger = logging.getLogger("shannon.test")

EVERYTHING: Fields = {
    "delivery_id": "7c1e",
    "repository": "octo/app",
    "github_object": "#12",
    "event": "issues",
    "action": "opened",
    "attempt": 2,
    "worker": "main/1",
}


def a_record(
    message: object = "said", *args: object, name: str = "shannon.test"
) -> logging.LogRecord:
    return logging.LogRecord(name, logging.INFO, __file__, 1, message, args or None, None)


class TestJson:
    def test_a_line_has_every_field_the_issue_asks_for(self) -> None:
        with written() as log, bound(**EVERYTHING):
            logger.info("handled %s", "it")

        (line,) = log.lines
        stamp = datetime.fromisoformat(line.pop("timestamp"))
        assert stamp.utcoffset() == UTC.utcoffset(None)
        assert abs((datetime.now(UTC) - stamp).total_seconds()) < 60
        assert line == {
            "level": "INFO",
            "component": "shannon.test",
            "message": "handled it",
            **EVERYTHING,
        }

    def test_a_field_nobody_knows_is_left_out(self) -> None:
        with written() as log, bound(delivery_id="7c1e", action=None):
            logger.info("said")

        assert set(log.lines[0]) == {"timestamp", "level", "component", "message", "delivery_id"}

    def test_a_traceback_is_in_the_line_and_not_under_it(self) -> None:
        with written() as log:
            try:
                raise LookupError("nothing there")
            except LookupError:
                logger.exception("it broke")

        (line,) = log.lines
        assert line["message"] == "it broke"
        assert line["exception"].startswith("Traceback")
        assert line["exception"].endswith("LookupError: nothing there")

    def test_a_stack_somebody_asked_for_is_there_too(self) -> None:
        with written() as log:
            logger.info("how did it get here", stack_info=True)

        assert "test_a_stack_somebody_asked_for" in log.lines[0]["exception"]

    @pytest.mark.parametrize("breaks", ["\n", "\r", "\u2028", "\u0085", "\x1b[2J", "\ud800"])
    def test_whatever_is_in_a_title_it_stays_one_line(self, breaks: str) -> None:
        """A title is anybody's text, and one that ends a line could write the next one itself."""
        written_out = JsonFormatter().format(a_record("a card called %s", f"one{breaks}two"))

        assert written_out.isascii()
        assert written_out.isprintable()
        assert json.loads(written_out)["message"] == f"a card called one{breaks}two"


class TestText:
    def test_it_reads_as_it_always_did_with_what_it_is_about_behind_it(self) -> None:
        with written("text") as log, bound(**EVERYTHING):
            logger.info("handled it")

        assert re.fullmatch(
            r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} INFO     shannon\.test handled it "
            r"\[delivery=7c1e octo/app#12 issues\.opened attempt=2 worker=main/1\]\n",
            log.text,
        )

    def test_a_line_about_nothing_in_particular_has_no_brackets(self) -> None:
        with written("text") as log:
            logger.info("starting")

        assert log.text.endswith("shannon.test starting\n")

    def test_only_what_is_known_is_in_them(self) -> None:
        with bound(event="installation", worker="main/1"):
            line = TextFormatter().format(a_record())

        assert line.endswith("said [installation worker=main/1]")

    def test_a_traceback_goes_under_the_line(self) -> None:
        with written("text") as log, bound(delivery_id="7c1e"):
            try:
                raise LookupError("nothing there")
            except LookupError:
                logger.exception("it broke")

        first, second, *_, last = log.text.splitlines()
        assert first.endswith("it broke [delivery=7c1e]")
        assert second.startswith("Traceback")
        assert last == "LookupError: nothing there"


class TestALineThatCannotBePutTogether:
    """Python's own answer is to print the arguments raw to stderr, past everything hidden here."""

    def test_arguments_that_do_not_fit_are_left_out(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Given to the handler itself: pytest's own handlers fail a test for a line like this.
        handler("json", secrets=()).handle(a_record("one %s and two %s", "what somebody said"))

        written_out = capsys.readouterr().err
        assert json.loads(written_out)["message"] == (
            "one %s and two %s (its arguments could not be put in)"
        )
        assert "what somebody said" not in written_out

    def test_and_so_is_something_that_will_not_print(self) -> None:
        class Broken:
            def __str__(self) -> str:
                raise RuntimeError("no")

        line = json.loads(JsonFormatter().format(a_record(Broken())))

        assert line["message"] == "Broken (its arguments could not be put in)"


class TestWhatALineIsAbout:
    def test_a_block_gives_back_what_was_there_before(self) -> None:
        with written() as log:
            with bound(worker="main/1"):
                with bound(delivery_id="7c1e"):
                    logger.info("inside")
                logger.info("after")
            logger.info("outside")

        assert [(line.get("worker"), line.get("delivery_id")) for line in log.lines] == [
            ("main/1", "7c1e"),
            ("main/1", None),
            (None, None),
        ]

    def test_it_is_given_back_when_the_block_fails(self) -> None:
        with pytest.raises(LookupError), bound(delivery_id="7c1e"):
            raise LookupError

        assert "delivery_id" not in json.loads(JsonFormatter().format(a_record()))

    def test_none_takes_a_field_off(self) -> None:
        """Or a delivery with no number would be given the number of the one around it."""
        with bound(github_object="#12"), bound(github_object=None):
            assert "github_object" not in json.loads(JsonFormatter().format(a_record()))

    async def test_binding_lasts_for_the_task_and_no_longer(self) -> None:
        async def a_request() -> str:
            bind(delivery_id="7c1e")
            bind(repository="octo/app")
            await asyncio.sleep(0)
            return JsonFormatter().format(a_record())

        line = json.loads(await asyncio.create_task(a_request()))

        assert (line["delivery_id"], line["repository"]) == ("7c1e", "octo/app")
        assert "delivery_id" not in json.loads(JsonFormatter().format(a_record()))

    def test_an_empty_context_is_about_nothing(self) -> None:
        """Which is what uvicorn starts every request in."""
        line = contextvars.Context().run(lambda: JsonFormatter().format(a_record()))

        assert json.loads(line)["message"] == "said"

    def test_asyncios_own_lines_name_no_delivery(self) -> None:
        """It reports a task nobody collected from inside whatever runs when that is noticed."""
        with bound(delivery_id="7c1e"):
            line = json.loads(JsonFormatter().format(a_record(name="asyncio")))

        assert "delivery_id" not in line

    def test_uvicorn_names_one_only_for_a_route_that_crashed(self) -> None:
        """The rest it writes outside any request, where the last one's id can still be about."""
        crashed = a_record(name="uvicorn.error")
        error = LookupError("no")
        crashed.exc_info = (LookupError, error, None)
        with bound(delivery_id="7c1e"):
            refused = json.loads(JsonFormatter().format(a_record(name="uvicorn.error")))
            broke = json.loads(JsonFormatter().format(crashed))
            asked = json.loads(JsonFormatter().format(a_record(name="uvicorn.access")))

        assert "delivery_id" not in refused
        assert broke["delivery_id"] == asked["delivery_id"] == "7c1e"


class TestHowMuchTheLibrariesSay:
    NAMES = ("discord", "httpcore", "httpx", "pydantic_settings", "sqlalchemy", "uvicorn")

    @pytest.fixture(autouse=True)
    def put_back(self) -> Iterator[None]:
        root = logging.getLogger()
        before = {name: logging.getLogger(name).level for name in self.NAMES}
        at = root.level
        yield
        root.setLevel(at)
        for name, level in before.items():
            logging.getLogger(name).setLevel(level)

    @staticmethod
    def says(name: str) -> int:
        return logging.getLogger(name).getEffectiveLevel()

    def test_debug_does_not_reach_the_ones_that_print_everything(self) -> None:
        logging.getLogger().setLevel(logging.DEBUG)

        quieten_the_libraries()

        assert self.says("discord.gateway") == logging.INFO
        assert self.says("discord.http") == logging.INFO
        assert self.says("discord.webhook.async_") == logging.INFO
        assert self.says("httpcore.http11") == logging.INFO
        assert self.says("httpx") == logging.WARNING
        assert self.says("shannon.services") == logging.DEBUG

    def test_a_quieter_log_is_quieter_for_them_too(self) -> None:
        logging.getLogger().setLevel(logging.ERROR)

        quieten_the_libraries()

        assert self.says("discord.gateway") == logging.ERROR
        assert self.says("httpx") == logging.ERROR

    def test_the_access_log_is_there_at_any_level(self) -> None:
        """As it was while uvicorn set up its own."""
        logging.getLogger().setLevel(logging.WARNING)

        quieten_the_libraries()

        assert self.says("uvicorn.access") == logging.INFO

    def test_sqlalchemy_is_not_given_a_level(self) -> None:
        """INFO is where it starts to print every statement with what is in it."""
        before = logging.getLogger("sqlalchemy").level
        logging.getLogger().setLevel(logging.DEBUG)

        quieten_the_libraries()

        assert logging.getLogger("sqlalchemy").level == before


def test_the_handler_writes_to_stderr_in_the_format_asked_for() -> None:
    made = handler("json", secrets=())
    plain = handler("text", secrets=())

    assert made.stream is sys.stderr
    assert isinstance(made.formatter, JsonFormatter)
    assert isinstance(plain.formatter, TextFormatter)
