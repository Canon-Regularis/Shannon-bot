from __future__ import annotations

import pytest

from tests.fakes.handlers import RecordingHandler


@pytest.fixture
def handler() -> RecordingHandler:
    return RecordingHandler()
