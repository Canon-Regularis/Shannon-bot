"""`/metrics`: who answers it, and what reading it leaves behind. Issue #218."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import AbstractAsyncContextManager, nullcontext

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response

from shannon.api.access_log import (
    ACCESS_LOGGER,
    keep_oauth_queries_out_of_the_access_log,
    keep_reads_of_the_numbers_out_of_the_access_log,
)
from shannon.api.app import create_app, create_worker_app
from shannon.config import Settings
from shannon.metrics import Cause, Work
from tests.support.numbers import Numbers


def main_app() -> FastAPI:
    return create_app(settings=Settings())


def worker_app() -> FastAPI:
    def lifespan(app: FastAPI) -> AbstractAsyncContextManager[None]:
        return nullcontext()

    return create_worker_app(settings=Settings(), lifespan=lifespan)


async def asked(app: FastAPI, path: str = "/metrics") -> Response:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(path)


@pytest.mark.parametrize("build", [main_app, worker_app])
class TestEveryKindOfProcess:
    async def test_it_gives_its_own_numbers(self, build, numbers: Numbers) -> None:
        numbers.recorder.retry(Work.DELIVERY, Cause.DISCORD)

        answer = await asked(build())

        assert answer.status_code == 200
        assert 'shannon_retries_total{cause="discord",work="delivery"} 1.0' in answer.text

    async def test_it_says_which_format_it_is_in(self, build) -> None:
        """Prometheus 3 refuses a page that does not."""
        kind = (await asked(build())).headers["content-type"]

        assert kind.startswith("text/plain; version=")


def test_it_is_not_in_the_description_for_the_outside() -> None:
    assert "/metrics" not in create_app().openapi()["paths"]


class TestTheAccessLog:
    @pytest.fixture(autouse=True)
    def access_logger(self) -> Iterator[logging.Logger]:
        access = logging.getLogger(ACCESS_LOGGER)
        before = list(access.filters)
        access.filters = []
        keep_reads_of_the_numbers_out_of_the_access_log()
        yield access
        access.filters = before

    @pytest.fixture
    def kept(
        self, access_logger: logging.Logger, caplog: pytest.LogCaptureFixture
    ) -> pytest.LogCaptureFixture:
        caplog.set_level(logging.INFO, logger=ACCESS_LOGGER)
        return caplog

    def written(self, path: str, status: int) -> None:
        logging.getLogger(ACCESS_LOGGER).info(
            '%s - "%s %s HTTP/%s" %d', "127.0.0.1:5000", "GET", path, "1.1", status
        )

    @pytest.mark.parametrize("path", ["/metrics", "/metrics?name=x"])
    def test_a_read_leaves_no_line(self, path: str, kept: pytest.LogCaptureFixture) -> None:
        self.written(path, 200)

        assert kept.records == []

    @pytest.mark.parametrize(
        ("path", "status"),
        [("/metrics", 500), ("/health", 200), ("/metricsx", 200), ("/x/metrics", 200)],
    )
    def test_every_other_line_is_kept(
        self, path: str, status: int, kept: pytest.LogCaptureFixture
    ) -> None:
        self.written(path, status)

        assert len(kept.records) == 1

    def test_a_sign_ins_secrets_are_still_taken_out_beside_it(
        self, kept: pytest.LogCaptureFixture
    ) -> None:
        """Both are installed in the main process, this one first, and neither may stand in for
        the other."""
        keep_oauth_queries_out_of_the_access_log()

        self.written("/oauth/github/callback?code=c0dec0de", 200)

        assert "/oauth/github/callback" in kept.text
        assert "c0dec0de" not in kept.text

    def test_so_is_a_line_it_does_not_recognise(self, kept: pytest.LogCaptureFixture) -> None:
        logging.getLogger(ACCESS_LOGGER).info("started on %s", "/metrics")

        assert len(kept.records) == 1
