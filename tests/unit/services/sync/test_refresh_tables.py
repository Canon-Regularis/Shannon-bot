from __future__ import annotations

from shannon.domain.enums import ObjectType
from shannon.services.sync.refresh import _REFUSALS, _SCOPE_KINDS, MissedTickets, RefreshScope


def test_every_scope_covers_its_kinds_in_listing_order() -> None:
    """`_SCOPE_KINDS[scope]` has no default, so a scope with no row is a KeyError mid-command.
    The whole table, not just its keys: a row that drifts is a run that covers the wrong kinds,
    or lists tickets before the reviews a capped run should spend itself on."""
    assert _SCOPE_KINDS == {
        RefreshScope.EVERYTHING: (ObjectType.PR, ObjectType.ISSUE, ObjectType.TICKET),
        RefreshScope.PULL_REQUESTS: (ObjectType.PR,),
        RefreshScope.ISSUES: (ObjectType.ISSUE,),
        RefreshScope.TICKETS: (ObjectType.TICKET,),
    }
    assert set(_SCOPE_KINDS) == set(RefreshScope)


def test_every_reason_tickets_were_missed_has_a_refusal() -> None:
    """`_REFUSALS[missed]` has no default either, and `/refresh tickets` reaches it."""
    assert set(_REFUSALS) == set(MissedTickets)
