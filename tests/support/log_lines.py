"""Reading the log as it is written out, which is the only place anything is hidden from it.

`caplog` keeps the record as it was handed over, before the formatter has seen it, so a test about
what the log may hold has to read the lines themselves.
"""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any, Literal

from shannon.logs import handler


class Written:
    """Everything that went through the real handler, as text and as the objects it spells."""

    def __init__(self, stream: io.StringIO) -> None:
        self._stream = stream

    @property
    def text(self) -> str:
        return self._stream.getvalue()

    @property
    def lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.text.splitlines()]

    def saying(self, words: str) -> list[dict[str, Any]]:
        return [line for line in self.lines if words in line["message"]]


@contextmanager
def written(
    form: Literal["json", "text"] = "json",
    *,
    secrets: Iterable[str] = (),
    level: int = logging.INFO,
) -> Iterator[Written]:
    """The root logger writing through the handler the processes use, for the length of a block."""
    root = logging.getLogger()
    before = root.level
    stream = io.StringIO()
    made = handler(form, secrets=secrets)
    made.setStream(stream)
    root.addHandler(made)
    root.setLevel(level)
    try:
        yield Written(stream)
    finally:
        root.removeHandler(made)
        root.setLevel(before)
