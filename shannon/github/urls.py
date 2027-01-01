from __future__ import annotations

import re
from urllib.parse import urlparse

from shannon.domain.errors import UnparseableLinkError
from shannon.domain.models import RepositoryRef
from shannon.domain.text import code_span

GITHUB_HOST = "github.com"

# GitHub's own limits: owners are alphanumeric with single hyphens, repositories also allow
# dots and underscores. Patterns as well as checks since issue #186, so the commit finder reads
# the same shapes out of prose that these parsers accept out of a link.
OWNER = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})"
REPOSITORY = r"[A-Za-z0-9._-]{1,100}"

# A commit the way GitHub links one: the whole forty characters, or a prefix of seven or more, in
# the lowercase `git` prints.
SHA = r"[0-9a-f]{7,40}"

_OWNER = re.compile(rf"^{OWNER}$")
_REPO = re.compile(rf"^{REPOSITORY}$")
_SHA = re.compile(SHA)

# Both pass _REPO and neither is a name GitHub will issue. The name goes straight into an API
# path signed with the bot's token, and the HTTP client collapses `/repos/{owner}/../pulls/{n}`
# before sending it.
_NOT_REPOSITORIES = frozenset({".", ".."})

_PULL_SEGMENT = "pull"
_ISSUE_SEGMENT = "issues"

# The article is carried along with the noun so the error messages read like English.
_KINDS = {_PULL_SEGMENT: "a pull request", _ISSUE_SEGMENT: "an issue"}


def commit_url(owner: str, name: str, sha: str) -> str | None:
    """Where GitHub shows a commit, or None for parts GitHub could not have issued. Issue #186.

    Built from the parts rather than from a repository's `html_url`, so the host is this module's
    and never something a payload said. Each part is checked whole - `fullmatch`, because `$` also
    matches before a trailing newline - since a hash naming another repository brings its owner
    and name from text anybody typed, and this is all that stands between that text and an address.
    None rather than an error: the caller leaves the hash as it was written.
    """
    if not (
        _OWNER.fullmatch(owner)
        and _REPO.fullmatch(name)
        and name not in _NOT_REPOSITORIES
        and _SHA.fullmatch(sha)
    ):
        return None
    return f"https://{GITHUB_HOST}/{owner}/{name}/commit/{sha}"


def parse_repository_url(link: str) -> RepositoryRef:
    """Pull owner and repository out of a GitHub link, trimming any deeper path away."""
    owner, repo, _ = _split_repository_path(link)
    return RepositoryRef(owner=owner, name=repo)


def parse_pull_request_url(link: str) -> RepositoryRef:
    """Pull owner, repository and PR number out of a GitHub pull request link.

    Deep links such as `/pull/7/files` and `/pull/7#discussion_r1` are accepted.
    """
    return _parse_object_url(link, _PULL_SEGMENT)


def parse_issue_url(link: str) -> RepositoryRef:
    """Pull owner, repository and issue number out of a GitHub issue link."""
    return _parse_object_url(link, _ISSUE_SEGMENT)


def _parse_object_url(link: str, wanted: str) -> RepositoryRef:
    owner, repo, segments = _split_repository_path(link)

    if len(segments) < 4:
        raise _refused(link, f"does not point at {_KINDS[wanted]}")

    kind = segments[2]
    if kind == wanted:
        return RepositoryRef(owner=owner, name=repo, number=_parse_number(segments[3], link))

    if kind in _KINDS:
        raise _refused(link, f"is {_KINDS[kind]} link, not {_KINDS[wanted]} link")
    raise _refused(link, f"does not point at {_KINDS[wanted]}")


def _refused(typed: str, why: str, *, what: str = "the link") -> UnparseableLinkError:
    """Quotes the link to whoever pasted it, and not to the log."""
    return UnparseableLinkError(f"{code_span(typed)} {why}", logged=f"{what} {why}")


def _split_repository_path(link: str) -> tuple[str, str, list[str]]:
    raw = (link or "").strip()
    # Discord wraps links in angle brackets to suppress the embed.
    raw = raw.strip("<>").strip()
    if not raw:
        raise UnparseableLinkError("No link was given")

    if "://" not in raw:
        raw = f"https://{raw}"

    try:
        parsed = urlparse(raw)
        host = parsed.hostname or ""
    except ValueError:
        # An unbalanced square bracket looks like a malformed IPv6 host, and urlparse raises
        # rather than returning anything. Not chained, because its text quotes the host.
        raise _refused(link, "is not a usable link") from None

    if parsed.scheme not in {"http", "https"}:
        raise _refused(link, "is not an http or https link")

    if host.lower().removeprefix("www.") != GITHUB_HOST:
        raise _refused(link, f"is not a {GITHUB_HOST} link")

    segments = [segment for segment in parsed.path.split("/") if segment]
    if len(segments) < 2:
        raise _refused(link, "does not contain an owner and repository")

    owner, repo = segments[0], segments[1].removesuffix(".git")
    # `fullmatch` for the reason `commit_url` gives. urlsplit drops newlines today, but these
    # names go into API paths signed with the bot's token, so the check stands on its own. #271.
    if not _OWNER.fullmatch(owner):
        raise _refused(owner, "is not a valid GitHub owner", what="the owner in the link")
    if not _REPO.fullmatch(repo) or repo in _NOT_REPOSITORIES:
        raise _refused(
            repo, "is not a valid GitHub repository name", what="the repository in the link"
        )

    return owner, repo, segments


def _parse_number(segment: str, link: str) -> int:
    """The item number out of a link, or a refusal.

    ASCII digits only. `str.isdigit` is also true of Arabic-Indic digits, which convert silently
    into a number nobody typed, and of superscripts and circled digits, which raise on conversion.
    """
    if not (segment.isascii() and segment.isdigit()):
        raise _refused(link, "has no valid number")
    number = int(segment)
    if number < 1:
        raise _refused(link, "has no valid number")
    return number
