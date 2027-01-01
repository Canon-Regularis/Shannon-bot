"""What the webhook route puts on its own lines, and why it turned a delivery away. Issue #216."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from httpx import AsyncClient

from tests.fakes.handlers import RecordingHandler
from tests.support.log_lines import written
from tests.support.webhooks import build_client, post

pytestmark = pytest.mark.unit

ID = "7c1e0a52-58b5-11ef-9d3c-0242ac120002"
ROUTE = "shannon.api.routes.webhooks"


async def the_line(client: AsyncClient, event: str, payload: Any = None, **how: Any) -> Any:
    """The one line the route writes for a request, which is a task of its own as in uvicorn."""
    with written() as log:
        async with client:
            await asyncio.create_task(post(client, event, payload, **how))
    (line,) = [line for line in log.lines if line["component"] == ROUTE]
    return line


async def test_an_accepted_one_says_what_it_is_about(handler: RecordingHandler) -> None:
    line = await the_line(
        build_client(handler),
        "pull_request",
        {
            "action": "opened",
            "repository": {"full_name": "octo/app"},
            "pull_request": {"number": 12},
        },
        delivery=ID,
    )

    fields = ("delivery_id", "event", "action", "repository", "github_object")
    assert [line[name] for name in fields] == [ID, "pull_request", "opened", "octo/app", "#12"]


async def test_one_about_no_item_says_no_number(handler: RecordingHandler) -> None:
    line = await the_line(
        build_client(handler), "ping", {"repository": {"full_name": "octo/app"}}, delivery=ID
    )

    assert line["repository"] == "octo/app"
    assert "github_object" not in line
    assert "action" not in line


async def test_an_event_with_a_number_in_its_name_is_named_too(handler: RecordingHandler) -> None:
    line = await the_line(build_client(handler), "projects_v2_item", {}, delivery=ID)

    assert line["event"] == "projects_v2_item"


@pytest.mark.parametrize(
    ("how", "why"),
    [
        ({"event": ""}, "no X-GitHub-Event header"),
        ({"event": "issues", "delivery": ""}, "no X-GitHub-Delivery header"),
        ({"event": "issues", "signature": "sha256=" + "0" * 64}, "INVALID"),
        ({"event": "issues", "body": b"{not json"}, "not JSON"),
        ({"event": "issues", "body": b"[1]"}, "not a JSON object"),
        ({"event": "issues", "payload": {"action": 7}}, "action is not text"),
    ],
)
async def test_one_turned_away_says_why(
    how: dict[str, Any], why: str, handler: RecordingHandler
) -> None:
    how = {"payload": {"action": "opened"}, "delivery": ID, **how}
    line = await the_line(build_client(handler), **how)

    assert line["level"] == "WARNING"
    assert why in line["message"]
    assert line.get("delivery_id") == (how["delivery"] or None)


@pytest.mark.parametrize("name", ["delivery", "event"])
@pytest.mark.parametrize("sent", ["x" * 65, "two words", 'a"b', "../../etc"])
async def test_a_header_github_would_not_send_is_not_repeated(
    name: str, sent: str, handler: RecordingHandler
) -> None:
    """Nothing has checked who is asking yet. Left out whole, since half an id is another one."""
    how = {"event": "issues", "delivery": ID, name: sent}
    line = await the_line(build_client(handler), payload={}, signature=None, **how)

    assert sent not in str(line)
    assert ("delivery_id" in line, "event" in line) == (name != "delivery", name != "event")
