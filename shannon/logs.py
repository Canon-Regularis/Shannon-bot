"""How a log line looks, what it says on its own, and what it never says. Issue #216.

Every line carries the delivery it is about without the caller naming it. The webhook route and the
delivery worker say once what they are working on, and each line written until they are done has
it. So one search for a delivery's id finds all of them, in whichever process they were written.

Nothing here may fail: an error inside a formatter has Python print the raw line to stderr, past
both the format and the hiding.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Literal, TextIO, TypedDict, Unpack

HIDDEN = "[hidden]"

# A secret shorter than this is not looked for. The development database's password is `shannon`,
# and taking that out of every line would take out this project's name.
SHORTEST_SECRET = 16


class Fields(TypedDict, total=False):
    """What a line can say about the work it was written during. None leaves a field out."""

    delivery_id: str | None
    repository: str | None
    github_object: str | None
    event: str | None
    action: str | None
    attempt: int | None
    worker: str | None


# Given a default because a task can be started in an empty context, and uvicorn starts every
# request in one.
_current: ContextVar[Mapping[str, object]] = ContextVar(
    "shannon_log_fields", default=MappingProxyType({})
)


def _with(fields: Fields) -> Mapping[str, object]:
    merged = {**_current.get(), **fields}
    return {name: value for name, value in merged.items() if value is not None}


def bind(**fields: Unpack[Fields]) -> None:
    """Put these on every line from here to the end of this task.

    For a request, which is a task of its own. Never taken off, because the lines that need them
    most come last: uvicorn writes the access line and the traceback of a crash after the route
    has returned.
    """
    _current.set(_with(fields))


@contextmanager
def bound(**fields: Unpack[Fields]) -> Generator[None]:
    """Put these on every line written inside the block, and on those of a task started in it."""
    token = _current.set(_with(fields))
    try:
        yield
    finally:
        _current.reset(token)


# What gives away a credential whoever it belongs to. Tokens minted or exchanged while running are
# in no setting, so they can only be known by their shape.
#
# Anybody can have a line written by asking for an address, and it is written on the event loop. So
# none of these may take longer than the text is long: no start inside a run that has been looked at
# already, and no going back over one.
_SHAPES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S
        ),
        HIDDEN,
    ),
    # Any scheme, in a header written as `name: value`, as a dict or as a pair of bytes.
    (
        re.compile(
            r"""(authorization["']?\s*[:=,]\s*b?["']?)(?:[a-z]+\s+)?[\w.~+/=:-]{16,}""", re.I
        ),
        rf"\1{HIDDEN}",
    ),
    (re.compile(r"\b((?i:bearer)|Basic|Bot) +[\w.~+/=-]{16,}"), rf"\1 {HIDDEN}"),
    (re.compile(r"(?:gh[opusr]_|github_pat_)[\w.-]{16,}"), HIDDEN),
    # A JSON Web Token, then a Discord bot token.
    (re.compile(r"(?<![\w-])eyJ[\w-]{8,}+\.[\w-]{8,}(?:\.[\w-]*)?"), HIDDEN),
    (re.compile(r"\b[\w-]{23,30}\.[\w-]{6,7}\.[\w-]{27,}"), HIDDEN),
    # The token that lets anybody answer a slash command is part of the address it is answered at.
    (re.compile(r"(/(?:interactions|webhooks)/\d+/)[^/\s?'\"]+"), rf"\1{HIDDEN}"),
    (
        re.compile(
            r"""([?&](?:code|state|token|access_token|refresh_token|client_secret)=)[^&\s"']+"""
        ),
        rf"\1{HIDDEN}",
    ),
)

# Postgres and asyncpg quote the value they would not take, which for a captured message is what
# somebody said. `hide_parameters` on the engine covers SQLAlchemy's half of the same error and
# neither of these.
#
# A detail can run over several lines and hold anything, so it goes up to the next thing SQLAlchemy
# or a traceback writes, and takes Postgres' hint with it. Its line can also stand behind the bars
# of an exception group, or be spelled with its line breaks escaped, as `repr` does.
_QUOTED_VALUES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"((?:^[ \t|]*|\\n)DETAIL: +).*?"
            r"(?=(?:\n[ \t|]*|\\n)\[SQL: "
            r"|\n[ \t|]*\n[ \t|]*(?:"
            r"The above exception was the direct cause of the following exception:"
            r"|During handling of the above exception, another exception occurred:)"
            r"|\Z)",
            re.S | re.M,
        ),
        rf"\1{HIDDEN}",
    ),
    (re.compile(r"(invalid input for query argument [^:\n]{0,80}: ).*"), rf"\1{HIDDEN}"),
    (re.compile(r"(invalid input (?:syntax|value) for [^:\n]{0,80}: ).*"), rf"\1{HIDDEN}"),
)


def hide(text: str) -> str:
    """Take out what is private by its shape alone, for a text that is kept beside the log."""
    for shape, instead in (*_SHAPES, *_QUOTED_VALUES):
        text = shape.sub(instead, text)
    return text


class _Hides:
    """Takes out of a text what no log may hold."""

    def __init__(self, secrets: Iterable[str]) -> None:
        # Longest first, so a secret that holds another is taken out whole.
        known = sorted({one for one in secrets if len(one) >= SHORTEST_SECRET}, key=len)
        self._known = re.compile("|".join(re.escape(one) for one in reversed(known)) or r"(?!)")

    def __call__(self, text: str) -> str:
        return hide(self._known.sub(HIDDEN, text))


class _Formatter(logging.Formatter):
    """What the two formats share: what a line holds, with everything private taken out of it.

    Reads the record and never writes to it, so another handler still sees what it was given.
    """

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._hide = _Hides(secrets)

    def message_of(self, record: logging.LogRecord) -> str:
        try:
            return self._hide(record.getMessage())
        except Exception:
            # A wrong `%s`, or an argument that will not print. The arguments are left out rather
            # than printed raw, and the template is enough to find the line.
            template = record.msg if isinstance(record.msg, str) else type(record.msg).__name__
            return f"{self._hide(template)} (its arguments could not be put in)"

    def trace_of(self, record: logging.LogRecord) -> str | None:
        """Formatted each time: `record.exc_text` is another handler's, with nothing hidden."""
        parts: list[str] = []
        if record.exc_info:
            parts.append(self.formatException(record.exc_info))
        if record.stack_info:
            parts.append(record.stack_info)
        return self._hide("\n".join(parts)) if parts else None

    def fields_of(self, record: logging.LogRecord) -> dict[str, object]:
        if record.name == "asyncio" or (record.name == "uvicorn.error" and not record.exc_info):
            # Both can write from outside any task of their own: asyncio about what nobody
            # collected, uvicorn about a request it could not read. An id here would be another
            # delivery's. A route that crashed is uvicorn's too, and comes with its traceback.
            return {}
        return {
            name: self._hide(value) if isinstance(value, str) else value
            for name, value in _current.get().items()
        }


class JsonFormatter(_Formatter):
    """One JSON object to a line, for a server."""

    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "component": record.name,
            "message": self.message_of(record),
            **self.fields_of(record),
        }
        if (trace := self.trace_of(record)) is not None:
            line["exception"] = trace
        # ASCII only, so a line separator or an escape code in somebody's title stays one line.
        return json.dumps(line)


class TextFormatter(_Formatter):
    """A line to read, for a laptop. What it was about goes in brackets at the end."""

    def format(self, record: logging.LogRecord) -> str:
        line = (
            f"{self.formatTime(record)} {record.levelname:<8} {record.name} "
            f"{self.message_of(record)}"
        )
        if about := _in_brackets(self.fields_of(record)):
            line = f"{line} [{about}]"
        trace = self.trace_of(record)
        return line if trace is None else f"{line}\n{trace}"


def _in_brackets(fields: Mapping[str, object]) -> str:
    """`delivery=7c1e octo/app#12 issues.opened attempt=2 worker=main/1`, less what is not known."""
    said = {name: str(value) for name, value in fields.items()}
    parts = (
        f"delivery={said['delivery_id']}" if "delivery_id" in said else "",
        said.get("repository", "") + said.get("github_object", ""),
        ".".join(said[name] for name in ("event", "action") if name in said),
        f"attempt={said['attempt']}" if "attempt" in said else "",
        f"worker={said['worker']}" if "worker" in said else "",
    )
    return " ".join(part for part in parts if part)


def handler(
    form: Literal["json", "text"], *, secrets: Iterable[str]
) -> logging.StreamHandler[TextIO]:
    """The one handler everything is written through, the libraries' lines included."""
    made = logging.StreamHandler()
    made.setFormatter(JsonFormatter(secrets) if form == "json" else TextFormatter(secrets))
    return made


# The least a library has to be saying for it to be written, whatever the level is set to. Below
# these, discord.py prints every message it is sent and the tokens beside them, httpcore prints
# headers and httpx prints an address per request.
#
# `sqlalchemy` is left out on purpose. It keeps itself at WARNING for as long as nobody gives it a
# level, and INFO is where it starts printing every statement with what is in it.
_LEAST: Mapping[str, int] = MappingProxyType(
    {
        "discord": logging.INFO,
        "httpcore": logging.INFO,
        "httpx": logging.WARNING,
        "pydantic_settings": logging.INFO,
    }
)


def quieten_the_libraries() -> None:
    """Hold libraries that say too much to a level of their own. The root has its level first."""
    chosen = logging.getLogger().level
    for name, least in _LEAST.items():
        logging.getLogger(name).setLevel(max(least, chosen))
    # What uvicorn's own set-up gave it, which this project no longer uses: its access lines are
    # there at any level.
    logging.getLogger("uvicorn").setLevel(logging.INFO)
