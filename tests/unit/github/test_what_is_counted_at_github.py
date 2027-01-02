"""What the metrics say about requests to GitHub, read off the page after real ones. Issue #218.

Everything here sends through the real transport, or the real token supplier, over a stand-in for
the network alone.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from email.utils import formatdate
from types import SimpleNamespace

import httpx
import prometheus_client
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from shannon.domain.enums import Status
from shannon.domain.models import RepositorySnapshot
from shannon.github.client import HttpGitHubClient
from shannon.github.errors import (
    GitHubAuthError,
    GitHubError,
    GitHubRateLimitError,
    GitHubUnavailableError,
)
from shannon.github.installations import InstallationTokens
from shannon.github.observing import observed
from shannon.github.projects import CardMove, HttpProjectBoards
from shannon.github.transport import GitHubTransport, SuppliesTokens, reads_cut_off_after
from shannon.metrics import Credential, Operation, Outcome
from tests.support import github_payloads as payloads
from tests.support.numbers import Numbers
from tests.unit.github.test_client import FakeTokens, transport_with
from tests.unit.github.test_installation_tokens import FakeDirectory, installed
from tests.unit.github.test_project_boards import a_board

REQUESTS = "shannon_github_requests_total"
SECONDS = "shannon_github_request_duration_seconds_count"
LIMITS = "shannon_github_rate_limits_total"
BLOCKED = "shannon_github_blocked_until_timestamp_seconds"
LEFT = "shannon_github_rate_limit_remaining"
OF = "shannon_github_rate_limit_limit"

Answer = httpx.Response | Exception
Handler = Callable[[httpx.Request], httpx.Response]


def giving(*answers: Answer) -> Handler:
    """Each request gets the next answer, and the last one stands."""
    left = list(answers)

    def handler(request: httpx.Request) -> httpx.Response:
        answer = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    return handler


def budget(left: int, *, of: int = 5_000, resets_in: int = 1_800) -> dict[str, str]:
    now = int(time.time())
    return {
        "x-ratelimit-remaining": str(left),
        "x-ratelimit-limit": str(of),
        "x-ratelimit-reset": str(now + resets_in),
        "date": formatdate(now, usegmt=True),
    }


async def read(
    *answers: Answer, tokens: SuppliesTokens | None = None, owner: str = "", token: str = ""
) -> None:
    async with transport_with(giving(*answers), tokens=tokens) as transport:
        with contextlib.suppress(GitHubError):
            await transport.get_json(
                "/anything", operation=Operation.ITEM_READ, owner=owner, token=token
            )


class TestHowARequestEnded:
    @pytest.mark.parametrize(
        ("answer", "outcome"),
        [
            (httpx.Response(200, json={}), "ok"),
            (httpx.Response(204), "ok"),
            (httpx.Response(400), "other"),
            (httpx.Response(401), "unauthorized"),
            (httpx.Response(403, json={"message": "Forbidden"}), "forbidden"),
            (httpx.Response(403, headers={"x-ratelimit-remaining": "0"}), "rate_limited"),
            (httpx.Response(403, headers={"retry-after": "60"}), "rate_limited"),
            (
                httpx.Response(403, json={"message": "You hit a secondary rate limit"}),
                "rate_limited",
            ),
            (httpx.Response(404), "not_found"),
            (httpx.Response(410), "other"),
            (httpx.Response(422), "refused"),
            (httpx.Response(429), "rate_limited"),
            (httpx.Response(500), "server_error"),
            (httpx.Response(503), "server_error"),
            (httpx.ReadTimeout("slow"), "timeout"),
            (httpx.ConnectTimeout("slow"), "timeout"),
            (httpx.ConnectError("refused"), "unreachable"),
        ],
    )
    async def test_each_answer_is_counted_once(
        self, answer: Answer, outcome: str, numbers: Numbers
    ) -> None:
        await read(answer)

        assert numbers.counted(REQUESTS) == {("anonymous", "item_read", outcome): 1}
        assert numbers.counted(SECONDS) == {("item_read",): 1}

    async def test_an_unchanged_board_is_neither_a_read_nor_a_failure(
        self, numbers: Numbers
    ) -> None:
        async with transport_with(giving(httpx.Response(304))) as transport:
            await transport.get_pages_since("/items", operation=Operation.BOARD_READ, etag="x")

        assert numbers.counted(REQUESTS) == {("anonymous", "board_read", "not_modified"): 1}

    async def test_a_write_sent_on_by_a_rename_is_two_requests(self, numbers: Numbers) -> None:
        moved = httpx.Response(307, headers={"location": "/repositories/1/labels"})
        async with transport_with(giving(moved, httpx.Response(201))) as transport:
            await transport.send("POST", "/repos/a/b/labels", operation=Operation.LABELS)

        assert numbers.counted(REQUESTS) == {
            ("anonymous", "labels", "redirected"): 1,
            ("anonymous", "labels", "ok"): 1,
        }

    async def test_a_read_cut_off_by_its_own_deadline_is_a_timeout(self, numbers: Numbers) -> None:
        async with never_answering() as transport:
            with reads_cut_off_after(0.01), pytest.raises(GitHubUnavailableError):
                await transport.get_json("/anything", operation=Operation.ITEM_READ)

        assert numbers.counted(REQUESTS) == {("anonymous", "item_read", "timeout"): 1}

    async def test_a_delivery_out_of_time_still_counts_the_request_it_waited_for(
        self, numbers: Numbers
    ) -> None:
        """The slowest requests are the ones that end this way, so they are the ones to see."""
        async with never_answering() as transport:
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.05):
                    await transport.get_json("/anything", operation=Operation.ITEM_READ)

        assert numbers.counted(REQUESTS) == {("anonymous", "item_read", "cancelled"): 1}
        waited = numbers.of("shannon_github_request_duration_seconds_sum", operation="item_read")
        assert waited is not None
        assert 0.03 < waited < 5

    async def test_an_error_nobody_expected_is_counted_and_passed_on(
        self, numbers: Numbers
    ) -> None:
        with pytest.raises(ZeroDivisionError):
            await read(ZeroDivisionError())

        assert numbers.counted(REQUESTS) == {("anonymous", "item_read", "other"): 1}


def never_answering() -> GitHubTransport:
    async def waits(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(30)
        raise AssertionError("it was waited for to the end")

    return GitHubTransport(
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(waits), base_url="https://api.github.com"
        )
    )


class TestWhoARequestIsMadeAs:
    @pytest.mark.parametrize(
        ("owner", "token", "credential"),
        [
            ("acme", "", "installation"),
            ("acme", "gho_a_person", "user"),
            ("stranger", "", "anonymous"),
            ("", "", "anonymous"),
        ],
    )
    async def test_it_is_the_credential_it_carried(
        self, owner: str, token: str, credential: str, numbers: Numbers
    ) -> None:
        tokens = FakeTokens(acme="ghs_installation")

        await read(httpx.Response(200, json={}), tokens=tokens, owner=owner, token=token)

        assert numbers.counted(REQUESTS) == {(credential, "item_read", "ok"): 1}


class TestTheApp:
    """Its own requests, which go out over another client than everything else."""

    KEY = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode("ascii")
    )

    def tokens(self, handler: Handler, **owners: int) -> InstallationTokens:
        return InstallationTokens(
            client_id="Iv23liAbCdEfGhIjKlMn",
            private_key_pem=self.KEY,
            directory=FakeDirectory(**owners),
            http=httpx.AsyncClient(
                transport=httpx.MockTransport(handler), base_url="https://api.github.com"
            ),
        )

    async def test_a_token_is_a_request_of_its_own_beside_the_read_it_is_for(
        self, numbers: Numbers
    ) -> None:
        """Counted once, and how long it took is not added to the read's."""
        minted = {"token": "ghs_minted", "expires_at": "2099-01-01T00:00:00Z"}

        def slow(request: httpx.Request) -> httpx.Response:
            time.sleep(0.3)
            return httpx.Response(201, json=minted)

        await read(httpx.Response(200, json={}), tokens=self.tokens(slow, acme=7), owner="acme")

        assert numbers.counted(REQUESTS) == {
            ("app", "token", "ok"): 1,
            ("installation", "item_read", "ok"): 1,
        }
        total = "shannon_github_request_duration_seconds_sum"
        token, read_took = (numbers.of(total, operation=of) for of in ("token", "item_read"))
        # Below the 0.3: the clock of Windows moves in steps, and can lose one.
        assert token is not None and token >= 0.25
        assert read_took is not None and read_took < 0.25

    async def test_a_refusal_nobody_hears_of_is_counted(self, numbers: Numbers) -> None:
        """Finding an installation is tried on the way past. When GitHub limits that, the read
        goes out anonymous and no error is raised, so this is the only place it shows."""
        limited = httpx.Response(429, headers={"retry-after": "60"})

        await read(httpx.Response(200, json={}), tokens=self.tokens(giving(limited)), owner="acme")

        assert numbers.counted(REQUESTS) == {
            ("app", "app", "rate_limited"): 1,
            ("anonymous", "item_read", "ok"): 1,
        }
        assert numbers.counted(LIMITS) == {("app", "secondary"): 1}

    async def test_looking_for_a_repository_that_moved_is_two_requests(
        self, numbers: Numbers
    ) -> None:
        moved = httpx.Response(301, headers={"location": "/repositories/1/installation"})
        found = httpx.Response(200, json=installed("acme"))

        await self.tokens(giving(moved, found)).installed_on("acme", "old")

        assert numbers.counted(REQUESTS) == {
            ("app", "app", "redirected"): 1,
            ("app", "app", "ok"): 1,
        }

    async def test_a_token_refused_is_an_auth_failure(self, numbers: Numbers) -> None:
        with pytest.raises(GitHubAuthError):
            await self.tokens(giving(httpx.Response(401)), acme=7).token_for("acme")

        assert numbers.counted(REQUESTS) == {("app", "token", "unauthorized"): 1}


class TestARateLimit:
    """The first half of what #218 is for: sustained pressure has to be there to see."""

    async def test_a_spent_hour_shows_in_all_three(self, numbers: Numbers) -> None:
        tokens = FakeTokens(acme="ghs_installation")
        before = time.time()

        await read(httpx.Response(403, headers=budget(0)), tokens=tokens, owner="acme")

        assert numbers.counted(LIMITS) == {("installation", "primary"): 1}
        assert numbers.of(LEFT, credential="installation") == 0
        assert numbers.of(OF, credential="installation") == 5_000
        until = numbers.of(BLOCKED, credential="installation")
        assert until is not None
        assert before + 1_790 < until < time.time() + 1_810

    async def test_asking_too_fast_shows_without_a_spent_budget(self, numbers: Numbers) -> None:
        answer = httpx.Response(403, headers={**budget(4_000), "retry-after": "120"})

        await read(answer)

        assert numbers.counted(LIMITS) == {("anonymous", "secondary"): 1}
        assert numbers.of(LEFT, credential="anonymous") == 4_000
        assert (numbers.of(BLOCKED, credential="anonymous") or 0) > time.time() + 100

    async def test_a_wait_past_reason_is_cut_as_it_is_for_the_work(self, numbers: Numbers) -> None:
        await read(httpx.Response(429, headers={"retry-after": "999999"}))

        assert (numbers.of(BLOCKED, credential="anonymous") or 0) < time.time() + 3_610

    async def test_it_is_said_once_without_naming_anybody(
        self, numbers: Numbers, caplog: pytest.LogCaptureFixture
    ) -> None:
        """This line is how an alert leads to a delivery: its id is put on by the log itself."""
        tokens = FakeTokens(acme="ghs_installation")

        with caplog.at_level(logging.WARNING, logger="shannon.github.observing"):
            await read(
                httpx.Response(429, headers={"retry-after": "60"}), tokens=tokens, owner="acme"
            )

        assert [record.getMessage() for record in caplog.records] == [
            "GitHub's secondary rate limit was reached (item_read, as installation): "
            "it asks for 60s"
        ]


class TestWhatIsLeft:
    async def test_a_good_answer_says_it_too(self, numbers: Numbers) -> None:
        """Before anything has gone wrong, which is when there is something to do about it."""
        await read(httpx.Response(200, json={}, headers=budget(412)))

        assert numbers.of(LEFT, credential="anonymous") == 412

    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"x-ratelimit-remaining": "5"},
            {**budget(5), "x-ratelimit-limit": "lots"},
            {**budget(5), "x-ratelimit-reset": ""},
            {**budget(5), "x-ratelimit-remaining": "-1"},
        ],
    )
    async def test_an_answer_that_does_not_say_is_left_out(
        self, headers: dict[str, str], numbers: Numbers
    ) -> None:
        await read(httpx.Response(200, json={}, headers=headers))

        assert numbers.of(LEFT, credential="anonymous") is None

    async def test_this_servers_clock_being_wrong_does_not_matter(self, numbers: Numbers) -> None:
        """An hour slow or fast, GitHub's own two times still say how long is left."""
        said = {
            "x-ratelimit-remaining": "3",
            "x-ratelimit-limit": "60",
            "x-ratelimit-reset": "1000000600",
            "date": formatdate(1_000_000_000, usegmt=True),
        }

        await read(httpx.Response(200, json={}, headers=said))

        assert numbers.of(LEFT, credential="anonymous") == 3


REPOSITORY = RepositorySnapshot(github_repo_id=1, owner="acme", name="repo", html_url="https://x")

# Every method that sends one. What it is for is written at each call, and is what an alert's log
# line names, so a wrong one sends somebody to look in the wrong place.
CALLS: list[tuple[str, Callable[[HttpGitHubClient], Awaitable[object]]]] = [
    ("repository", lambda c: c.get_repository("acme", "repo")),
    ("people", lambda c: c.user_id("monalisa")),
    ("people", lambda c: c.user_login(7)),
    ("people", lambda c: c.permission_for("acme", "repo", "monalisa")),
    ("people", lambda c: c.is_organisation("acme")),
    ("people", lambda c: c.can_be_assigned("acme", "repo", "monalisa")),
    ("commits", lambda c: c.compare_commits("acme", "repo", "a", "b")),
    ("commits", lambda c: c.commit_stats("acme", "repo", "a")),
    ("commits", lambda c: c.list_check_runs("acme", "repo", "a")),
    ("commits", lambda c: c.list_pull_request_commits("acme", "repo", 7)),
    ("commits", lambda c: c.list_commits_on_path("acme", "repo", sha="a", file_path="b")),
    ("item_read", lambda c: c.get_stack("acme", "repo", 7)),
    ("item_read", lambda c: c.get_pull_request("acme", "repo", 7)),
    ("item_read", lambda c: c.get_issue("acme", "repo", 7)),
    ("item_read", lambda c: c.list_open_pull_requests(REPOSITORY)),
    ("item_read", lambda c: c.list_open_issues(REPOSITORY)),
    ("item_read", lambda c: c.list_reviews(REPOSITORY, 7)),
    ("item_read", lambda c: c.list_dismissals(REPOSITORY, 7)),
    ("item_read", lambda c: c.list_review_comments(REPOSITORY, 7)),
    ("item_write", lambda c: c.add_comment("acme", "repo", 7, "words")),
    ("item_write", lambda c: c.add_label("acme", "repo", 7, "bug")),
    ("item_write", lambda c: c.remove_label("acme", "repo", 7, "bug")),
    ("item_write", lambda c: c.request_reviewers("acme", "repo", 7, ["monalisa"])),
    ("item_write", lambda c: c.remove_reviewers("acme", "repo", 7, ["monalisa"])),
    ("item_write", lambda c: c.add_assignees("acme", "repo", 7, ["monalisa"])),
    ("item_write", lambda c: c.remove_assignees("acme", "repo", 7, ["monalisa"])),
    ("labels", lambda c: c.list_labels("acme", "repo")),
    ("labels", lambda c: c.label_colours("acme", "repo")),
    ("labels", lambda c: c.create_label("acme", "repo", "bug", "ffffff")),
    ("labels", lambda c: c.update_label("acme", "repo", "bug", new_name="b", colour="ffffff")),
]


class TestWhatEachCallIsFor:
    @pytest.mark.parametrize(("operation", "asking"), CALLS)
    async def test_the_client_says_it(
        self,
        numbers: Numbers,
        operation: str,
        asking: Callable[[HttpGitHubClient], Awaitable[object]],
    ) -> None:
        async with transport_with(giving(httpx.Response(404))) as transport:
            with contextlib.suppress(GitHubError):
                await asking(HttpGitHubClient(transport=transport))

        assert numbers.counted(REQUESTS) == {("anonymous", operation, "not_found"): 1}

    async def test_so_do_the_boards(self, numbers: Numbers) -> None:
        def board(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            return httpx.Response(200, json=[a_board()] if path.endswith("/fields") else {})

        async with transport_with(board) as transport:
            boards = HttpProjectBoards(transport, ReadAsSomebody(), writer=transport)
            moved = await boards.move_card(
                owner="acme", project_number=3, card_id=99, state=Status.DONE, as_="gho_mover"
            )

        assert moved.outcome is CardMove.MOVED
        assert numbers.counted(REQUESTS) == {
            ("user", "people", "ok"): 1,
            ("user", "board_read", "ok"): 1,
            ("user", "board_write", "ok"): 1,
        }

    @pytest.mark.parametrize(
        "asking",
        [
            lambda boards: boards.list_boards("acme", token="gho_x"),
            lambda boards: boards.get_board("acme", 3, token="gho_x"),
            lambda boards: boards.list_board_items("acme", 3),
            lambda boards: boards.read_card("acme", 3, 99),
            lambda boards: boards.status_columns("acme", 3),
        ],
    )
    async def test_every_read_of_a_board_is_one(
        self, numbers: Numbers, asking: Callable[[HttpProjectBoards], Awaitable[object]]
    ) -> None:
        def only_the_account(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200 if request.url.path == "/users/acme" else 404, json={})

        async with transport_with(only_the_account) as transport:
            with contextlib.suppress(GitHubError):
                await asking(HttpProjectBoards(transport, ReadAsSomebody()))

        # A board's address depends on what kind of account owns it, so that is asked first.
        asked = {operation for _, operation, _ in numbers.counted(REQUESTS)}
        assert asked - {"people"} == {"board_read"}


class ReadAsSomebody:
    async def reading(self, owner: str, project_number: int) -> str:
        return "gho_marked"


class TestNothingPrivate:
    """Names, ids and tokens are all over the addresses these numbers are counted for."""

    PRIVATE = re.compile(r"marked|9081726354", re.IGNORECASE)

    async def test_none_of_it_is_on_the_page(self, numbers: Numbers) -> None:
        owner, name, login, number = "Marked-Owner", "marked-repo", "marked-login", 9_081_726_354
        nowhere = httpx.Response(
            404,
            json={"message": "marked words"},
            headers={**budget(9), "x-ratelimit-resource": "marked-resource"},
        )
        tokens = FakeTokens(**{owner: "ghs_marked"})
        async with transport_with(giving(nowhere), tokens=tokens) as transport:
            client = HttpGitHubClient(transport=transport)
            boards = HttpProjectBoards(transport, ReadAsSomebody(), writer=transport)
            for asking in (
                client.get_repository(owner, name),
                client.get_issue(owner, name, number),
                client.user_id(login),
                client.user_login(number),
                client.permission_for(owner, name, login),
                client.commit_stats(owner, name, "marked"),
                client.add_comment(owner, name, number, "marked words"),
                client.request_reviewers(owner, name, number, [login]),
                client.create_label(owner, name, "marked", "ffffff"),
                client.list_labels(owner, name),
                boards.list_boards(owner, token="gho_marked"),
                boards.list_board_items(owner, number),
            ):
                with contextlib.suppress(GitHubError):
                    await asking

        asked_as = {who for who, _, _ in numbers.counted(REQUESTS)}
        assert asked_as == {"installation", "anonymous", "user"}
        assert not self.PRIVATE.search(numbers.text)


class TestANumberThatCannotBeKept:
    """The request has happened, and its answer is somebody's. Nothing about counting it may cost
    them that."""

    @pytest.fixture(autouse=True)
    def broken(self, numbers: Numbers, monkeypatch: pytest.MonkeyPatch) -> None:
        def fails(*_: object, **__: object) -> None:
            raise RuntimeError("the library is broken")

        for kind in (prometheus_client.Counter, prometheus_client.Gauge):
            monkeypatch.setattr(kind, "labels", fails)
        monkeypatch.setattr("shannon.metrics.time", SimpleNamespace(time=fails))

    async def test_the_answer_still_arrives(self) -> None:
        async with transport_with(
            giving(httpx.Response(200, json=payloads.repository(), headers=budget(9)))
        ) as transport:
            found = await HttpGitHubClient(transport=transport).get_repository("a", "b")

        assert found.github_repo_id

    async def test_and_so_does_the_error(self) -> None:
        async with transport_with(
            giving(httpx.Response(429, headers={"retry-after": "60"}))
        ) as transport:
            with pytest.raises(GitHubRateLimitError) as caught:
                await transport.get_json("/anything", operation=Operation.ITEM_READ)

        assert caught.value.wait == 60

    async def test_and_so_does_a_stop(self) -> None:
        async def waits() -> httpx.Response:
            await asyncio.sleep(30)
            raise AssertionError("it was waited for to the end")

        task = asyncio.create_task(observed(Operation.ITEM_READ, Credential.APP, waits()))
        await asyncio.sleep(0)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task


async def test_a_rule_of_the_callers_own_says_how_it_ended(numbers: Numbers) -> None:
    async def answers() -> httpx.Response:
        return httpx.Response(200)

    await observed(
        Operation.SIGN_IN,
        Credential.OAUTH_CLIENT,
        answers(),
        outcome=lambda response: Outcome.REFUSED,
    )

    assert numbers.counted(REQUESTS) == {("oauth_client", "sign_in", "refused"): 1}


def test_the_transport_is_measured_however_it_is_built() -> None:
    """A board is written to through a second transport over the same connection, `without_tokens`.
    It sends through the same two methods, so nothing it does goes uncounted."""
    writer = GitHubTransport().without_tokens()

    assert type(writer).send is GitHubTransport.send
