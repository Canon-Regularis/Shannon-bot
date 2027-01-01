"""What a delivery is about, for keeping the deliveries about one thing in order and for naming it
in the log. Issues #215 and #216.

Two deliveries that may not overtake each other have to answer the same here. An item is its
repository's id and its number: the id survives a rename, and a comment on a pull request names it
as an issue, so the number is what every event about one item shares. Issues and pull requests are
numbered from one sequence, so the pair is never two things.
"""

from __future__ import annotations

from shannon.domain.json import JsonObject, is_json_object
from shannon.github.webhooks.checks import pull_request_numbers
from shannon.github.webhooks.installations import parse_installation_event


def subject_of(event: str, payload: JsonObject) -> str | None:
    """The thing a delivery is about, or None for one that may be handled in any order.

    Silent about a body it cannot read: the handler's own parser reads it again and says what was
    missing.
    """
    if event in ("installation", "installation_repositories"):
        found = parse_installation_event(payload)
        # The account and not the installation, because a reinstall has a new id and the map is
        # kept per account. Lowercased: GitHub's logins ignore case.
        return f"account:{found.account_login.lower()}" if found is not None else None

    repository = payload.get("repository")
    repository_id = repository.get("id") if is_json_object(repository) else None
    number = number_in(payload)
    if not isinstance(repository_id, int) or number is None:
        return None
    return f"item:{repository_id}#{number}"


def repository_in(payload: JsonObject) -> str | None:
    """`owner/name`, as the delivery spells it."""
    repository = payload.get("repository")
    full_name = repository.get("full_name") if is_json_object(repository) else None
    return full_name if isinstance(full_name, str) else None


def number_in(payload: JsonObject) -> int | None:
    """The number of the pull request or issue, or None for a delivery about neither."""
    for key in ("pull_request", "issue"):
        item = payload.get(key)
        if is_json_object(item) and isinstance(number := item.get("number"), int):
            return number

    # A check suite can head several pull requests and gets one place in line: behind the newest.
    # What it says is read from GitHub when it is handled, so all that matters is that the pull
    # request is there by then, and only one opened a moment ago may not be. Two of them opened at
    # once on one branch is the case this leaves.
    suite = payload.get("check_suite")
    numbers = pull_request_numbers(suite.get("pull_requests")) if is_json_object(suite) else ()
    return max(numbers) if numbers else None
