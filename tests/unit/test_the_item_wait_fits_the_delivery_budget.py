"""The wait for a busy item ends before the deadline that would cancel it.

`LOCK_WAIT_SECONDS` and `worker_delivery_timeout_seconds` are in different files and neither
mentions the other, but the whole reason the first exists is to come in under the second.

A handler cancelled at its deadline while parked in `pg_advisory_xact_lock` is the bad case:
cancelling a task blocked in asyncpg opens a second socket for the cancel and waits on that with
nothing bounding it, which is how one health check stalled eleven minutes. Postgres ending the
wait itself is an ordinary error with a sentence in it, and the caller is retried. Raise the
first past the second and every contended delivery goes back to taking the bad path.

There also has to be time left for the sync the caller came to do, which is what the margin is
about; how much is a judgement, that the wait comes first is not.
"""

from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from typing import Never
from unittest.mock import Mock

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.sql import ClauseElement

from shannon import container
from shannon.config import Settings
from shannon.domain.enums import ObjectType
from shannon.github.errors import GitHubUnavailableError
from shannon.github.transport import GitHubTransport, cut_off, reads_cut_off_after
from shannon.metrics import Operation
from shannon.services.sync import stacks
from shannon.services.sync.one_at_a_time import (
    LOCK_WAIT_SECONDS,
    ItemBusyError,
    ItemLock,
    item_waits_end_by,
)
from shannon.services.sync.stacks import (
    CHAIN_READ_SECONDS,
    DEADLINE_MARGIN_SECONDS,
    REDRAW_FETCH_SECONDS,
    REDRAW_ITEM_WAIT_SECONDS,
    REDRAW_ROOM_SECONDS,
    REDRAW_SHARE,
    STACK_WAIT_SECONDS,
)


def budget() -> float:
    return Settings(github_webhook_secret=SecretStr("x")).worker_delivery_timeout_seconds


def test_postgres_ends_the_wait_before_the_worker_cancels_it() -> None:
    assert budget() > LOCK_WAIT_SECONDS, (
        f"a writer waits {LOCK_WAIT_SECONDS}s for an item and is cancelled after {budget()}s, "
        "so the wait ends by cancelling asyncpg mid-query"
    )


def test_a_writer_that_wins_the_wait_still_has_time_to_work() -> None:
    """Most of the budget, not a sliver of it: what follows the wait is the whole sync."""
    assert budget() / 2 >= LOCK_WAIT_SECONDS


def test_a_stacked_delivery_waits_for_its_item_and_its_stacks_and_still_redraws_in_time() -> None:
    """Issue #289. One delivery of a stacked pull request can wait three times: for its item in
    the sync, for its stacks in the reconcile (one bound however many stacks and rounds), and
    for each item it redraws. The redraws get `REDRAW_SHARE` of the budget, which container.py
    wires, and each starts only with room for its read from GitHub and its item wait. All of it
    comes in under the deadline, with the sync's own work still to fit. The stack wait and the
    redraws also stop short of the deadline itself, whatever went before them. So does asking
    GitHub about layers of a chain (issue #347), which comes between the two."""
    redraws = budget() * REDRAW_SHARE
    assert LOCK_WAIT_SECONDS + STACK_WAIT_SECONDS + CHAIN_READ_SECONDS + redraws < budget()
    assert redraws > REDRAW_ROOM_SECONDS
    assert budget() > DEADLINE_MARGIN_SECONDS + REDRAW_ROOM_SECONDS


async def test_a_redraw_s_read_from_github_is_cut_off_whole() -> None:
    """httpx's timeouts are per phase, and a token may be minted first; the redraw's room counts
    the read at `REDRAW_FETCH_SECONDS` because its HTTP calls are cut off there together."""

    async def hangs(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(60)
        raise AssertionError("not cut off")

    transport = GitHubTransport(
        http_client=httpx.AsyncClient(
            base_url="https://api.github.com", transport=httpx.MockTransport(hangs)
        )
    )
    loop = asyncio.get_running_loop()
    began = loop.time()

    with pytest.raises(GitHubUnavailableError), reads_cut_off_after(0.05):
        await transport.read_json("/repos/acme/widget/pulls/1", operation=Operation.ITEM_READ)

    assert loop.time() - began < 5
    await transport.aclose()


async def test_a_read_with_no_cut_off_is_left_to_the_client() -> None:
    async def answers(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"number": 1})

    transport = GitHubTransport(
        http_client=httpx.AsyncClient(
            base_url="https://api.github.com", transport=httpx.MockTransport(answers)
        )
    )

    assert await transport.read_json(
        "/repos/acme/widget/pulls/1", operation=Operation.ITEM_READ
    ) == {"number": 1}
    await transport.aclose()


def test_the_stack_redraws_are_fitted_to_their_room(monkeypatch: pytest.MonkeyPatch) -> None:
    """What `REDRAW_ROOM_SECONDS` counts on is what the stack line's redraws are built with."""
    built: dict[str, object] = {}

    def capture(*args: object, **kwargs: object) -> object:
        built.update(kwargs)
        return object()

    monkeypatch.setattr(container, "_regenerate", capture)

    container._stack_redraws(Mock(), Mock(), Mock())

    assert built == {
        "lock_wait": REDRAW_ITEM_WAIT_SECONDS,
        "rearchives": True,
        "fetch_within": REDRAW_FETCH_SECONDS,
    }
    assert REDRAW_ROOM_SECONDS == REDRAW_FETCH_SECONDS + REDRAW_ITEM_WAIT_SECONDS


async def _hangs(owner: str, name: str, number: int) -> Never:
    async with cut_off():
        await asyncio.sleep(60)
    raise AssertionError("not cut off")


@pytest.mark.parametrize("kind", [ObjectType.PR, ObjectType.ISSUE])
async def test_each_redraw_read_is_cut_off_at_its_room(kind: ObjectType) -> None:
    github = Mock(get_pull_request=_hangs, get_issue=_hangs)
    redraws = container._regenerate(Mock(), github, Mock(), fetch_within=0.05)

    with pytest.raises(GitHubUnavailableError):
        await redraws._kinds[kind].fetch("acme", "widget", 1)


def test_a_redraw_with_no_room_set_reads_as_any_other() -> None:
    github = Mock(get_pull_request=_hangs, get_issue=_hangs)
    redraws = container._regenerate(Mock(), github, Mock())

    assert redraws._kinds[ObjectType.PR].fetch is _hangs
    assert redraws._kinds[ObjectType.ISSUE].fetch is _hangs


def test_the_stack_line_is_given_its_share_and_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: dict[str, object] = {}

    def capture(*args: object, **kwargs: object) -> object:
        built.update(kwargs)
        return object()

    monkeypatch.setattr(container, "StackLine", capture)
    delivery = timedelta(seconds=budget())

    container._stack_line(Mock(), Mock(), Mock(), Mock(), delivery_within=delivery)

    assert built["redraw_within"] == delivery * REDRAW_SHARE
    assert built["delivery_within"] == delivery


class _SlowCheckout:
    """A session whose connection takes a while to come out of the pool."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    async def __aenter__(self) -> _SlowCheckout:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def connection(self) -> None:
        await asyncio.sleep(0.3)

    async def execute(self, statement: ClauseElement) -> None:
        self.statements.append(str(statement.compile(compile_kwargs={"literal_binds": True})))


async def test_the_stack_wait_is_worked_out_after_the_connection_is_taken(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A checkout can take the pool's whole timeout. A lock wait worked out before it would run
    that much past the deadline it was fitted to, into the worker's cancel."""
    waits: list[float] = []

    async def hold(session: object, *, repository_id: int, key: str, wait_seconds: float) -> None:
        waits.append(wait_seconds)

    monkeypatch.setattr(stacks, "hold_stack", hold)
    lock = stacks.StackLock(Mock(return_value=_SlowCheckout()))
    until = asyncio.get_running_loop().time() + 1.0

    async with lock.held(repository_id=1, keys=["n1"], wait=lock.wait(until=until)):
        pass

    assert waits and waits[0] < 0.8


async def test_a_redraw_item_wait_is_worked_out_after_the_connection_is_taken() -> None:
    """The same for the item's own lock, which a redraw takes with little time left."""
    session = _SlowCheckout()
    lock = ItemLock(Mock(return_value=session))

    with item_waits_end_by(asyncio.get_running_loop().time() + 1.0):
        async with lock.held(1):
            pass

    timeout = re.search(r"'lock_timeout', '(\d+)ms'", session.statements[0])
    assert timeout is not None
    assert int(timeout[1]) <= 800


async def test_an_item_wait_with_no_time_left_asks_nothing_of_postgres() -> None:
    session = _SlowCheckout()
    lock = ItemLock(Mock(return_value=session))

    with (
        item_waits_end_by(asyncio.get_running_loop().time() + 0.1),
        pytest.raises(ItemBusyError),
    ):
        async with lock.held(1):
            pass

    assert session.statements == []


async def test_an_item_wait_with_no_end_set_waits_as_long_as_its_lock_allows() -> None:
    session = _SlowCheckout()

    async with ItemLock(Mock(return_value=session), wait_for=15.0).held(1):
        pass

    assert "'lock_timeout', '15000ms'" in session.statements[0]
