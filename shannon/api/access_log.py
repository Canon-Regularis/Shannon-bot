"""What the access log leaves out: a sign-in's secrets (#266), and reads of the numbers (#218).

`oauth.py` promises that neither is ever logged, because its logs are the one place a credential
could come to rest. uvicorn broke that promise for it: its access logger writes every request's
path with the query string, at INFO, so each sign-in put a live `code` and a sealed `state` in the
production log. The `/oauth/` routes carry nothing in the query that is worth reading in a log, so
their access lines keep the path and lose the rest. Every other access line is left as it was.

This is the app's half. Caddy, in front of it on a server, keeps an access log of its own, and the
Caddyfile's log block drops the same two values, and the redirect's Location, from that one.

A read of `/metrics` is the other thing left out, and the whole line goes. It comes twice a minute
from a program, and says nothing unless it failed.
"""

from __future__ import annotations

import logging

from shannon.api.routes.metrics import PATH as METRICS

ACCESS_LOGGER = "uvicorn.access"

# Where uvicorn's access line keeps the path: `'%s - "%s %s HTTP/%s" %d'` with client, method,
# path-with-query, HTTP version and status, in that order.
_PATH = 2
_STATUS = 4
_ROUTES = "/oauth/"


class StripOAuthQuery(logging.Filter):
    """Drops the query string from an access line for an `/oauth/` route. Never drops a line."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        # Anything not shaped like uvicorn's access line is let through untouched: a filter that
        # guessed at a record it does not recognise could hide the line somebody needed.
        if isinstance(args, tuple) and len(args) > _PATH:
            path = args[_PATH]
            if isinstance(path, str) and path.startswith(_ROUTES):
                record.args = (*args[:_PATH], path.partition("?")[0], *args[_PATH + 1 :])
        return True


class DropReadsOfTheNumbers(logging.Filter):
    """Drops an access line for `/metrics` that was answered. One that failed is kept."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple) or len(args) <= _STATUS:
            return True
        path = args[_PATH]
        read = isinstance(path, str) and path.partition("?")[0] == METRICS
        return not (read and args[_STATUS] == 200)


def keep_reads_of_the_numbers_out_of_the_access_log() -> None:
    """Install that filter, as below and for the same reasons. Every kind of process is read."""
    _install(DropReadsOfTheNumbers())


def keep_oauth_queries_out_of_the_access_log() -> None:
    """Install the filter on uvicorn's access logger, once however often this is called.

    On the logger rather than a handler, so it holds whichever handlers uvicorn's logging
    configuration attaches: that configuration replaces handlers and leaves filters alone.
    """
    _install(StripOAuthQuery())


def _install(wanted: logging.Filter) -> None:
    access = logging.getLogger(ACCESS_LOGGER)
    if not any(type(installed) is type(wanted) for installed in access.filters):
        access.addFilter(wanted)
