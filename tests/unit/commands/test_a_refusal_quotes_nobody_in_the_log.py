"""What somebody typed goes back to them and not into the log. Issue #216.

A link pasted into `/pr` can carry a token, and a name typed into `/label` can be anything.
"""

from __future__ import annotations

import ast
import logging
import traceback
from collections.abc import Callable
from pathlib import Path

import pytest

import shannon
from shannon.commands.sync_link import build_pr_command
from shannon.commands.workflow import build_workflow_commands
from shannon.domain.errors import ShannonError, UnparseableLinkError
from shannon.github.urls import parse_issue_url, parse_pull_request_url, parse_repository_url
from tests.fakes.discord_objects import FakeInteraction
from tests.support.commands import press
from tests.unit.commands.conftest import FakeAccess, administrator, default_gate
from tests.unit.commands.test_sync_link_command import StubManualSync
from tests.unit.commands.test_what_a_refusal_logs import Moves
from tests.unit.commands.test_workflow_commands import FakeColumns

pytestmark = pytest.mark.unit

SECRET = "not-for-the-log"


@pytest.mark.parametrize(
    ("parse", "link"),
    [
        (parse_pull_request_url, f"https://raw.githubusercontent.com/o/r/a?token={SECRET}"),
        (parse_pull_request_url, f"https://me:{SECRET}@github.com/o/r/issues/1"),
        (parse_pull_request_url, f"https://github.com/o/r?{SECRET}"),
        (parse_pull_request_url, f"https://github.com/o/r/wiki/{SECRET}"),
        (parse_issue_url, f"https://github.com/o/r/issues/{SECRET}"),
        (parse_issue_url, f"https://github.com/o/r/issues/0?{SECRET}"),
        (parse_repository_url, f"ftp://github.com/o/r?{SECRET}"),
        (parse_repository_url, f"https://[{SECRET}"),
        (parse_repository_url, f"https://github.com/{SECRET}"),
        (parse_repository_url, f"https://github.com/-{SECRET}/r"),
        (parse_repository_url, f"https://github.com/o/{SECRET}!"),
    ],
)
def test_a_link_that_will_not_do(parse: Callable[[str], object], link: str) -> None:
    with pytest.raises(UnparseableLinkError) as refused:
        parse(link)

    assert SECRET in refused.value.message, "whoever pasted it is not shown what was wrong"
    assert SECRET not in refused.value.logged
    assert " link" in refused.value.logged


def test_any_other_refusal_is_logged_as_it_is_told() -> None:
    assert ShannonError("it is closed").logged == "it is closed"


async def test_the_line_a_command_writes(caplog: pytest.LogCaptureFixture) -> None:
    error = UnparseableLinkError(f"`{SECRET}` is not a link", logged="the link is not a link")
    command = build_pr_command(StubManualSync(error=error), default_gate())
    interaction = FakeInteraction(user=administrator(), channel_id=9001, guild_id=1)

    with caplog.at_level(logging.INFO):
        await press(command, interaction, SECRET)

    assert "/pr could not finish: the link is not a link" in caplog.text
    assert SECRET not in caplog.text


async def test_a_status_nobody_knows_is_not_repeated(caplog: pytest.LogCaptureFixture) -> None:
    built = build_workflow_commands(Moves(), default_gate(), FakeAccess(), FakeColumns())
    status = next(command for command in built if command.name == "status")
    interaction = FakeInteraction(user=administrator(), channel_id=9001, guild_id=1)

    with caplog.at_level(logging.INFO):
        await press(status, interaction, SECRET)

    assert "/status (another column) could not finish: that is not a status" in caplog.text
    assert SECRET not in caplog.text


async def test_a_reply_that_fails_does_not_print_it_either(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal is what the failure is chained to, so a traceback prints both."""
    command = build_pr_command(
        StubManualSync(error=UnparseableLinkError(f"no `{SECRET}`", logged="no link")),
        default_gate(),
    )
    interaction = FakeInteraction(user=administrator(), channel_id=9001, guild_id=1)

    async def went_away(*_: object, **__: object) -> None:
        raise ConnectionError("Discord went away")

    monkeypatch.setattr(interaction.followup, "send", went_away)

    with pytest.raises(ConnectionError) as failed:
        await press(command, interaction, SECRET)

    shown = "".join(traceback.format_exception(failed.value))
    assert "UnparseableLinkError: no link" in shown
    assert SECRET not in shown


def _quotes(raised: ast.Call) -> bool:
    return any(
        isinstance(inner, ast.Call)
        and isinstance(inner.func, ast.Name)
        and inner.func.id in {"code_span", "_not_a_status"}
        for argument in raised.args
        for inner in ast.walk(argument)
    )


def test_every_refusal_that_quotes_somebody_says_what_to_log_instead() -> None:
    """`code_span` is how this project quotes what was typed, so this finds the next one too."""
    quoting: list[str] = []
    missing: list[str] = []
    for path in Path(shannon.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id.endswith("Error")
                and _quotes(node)
            ):
                quoting.append(f"{path.name}:{node.lineno}")
                if not any(keyword.arg == "logged" for keyword in node.keywords):
                    missing.append(quoting[-1])

    assert len(quoting) >= 7, "it finds none of them any more"
    assert not missing
