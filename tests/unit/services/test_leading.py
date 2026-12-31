"""What the log says about which copy reads the project boards. Issue #214.

Once per change of hands: the poller asks every couple of seconds, so a line per answer would be
the whole log.
"""

from __future__ import annotations

import logging

import pytest

from shannon.services.leading import BoardLead, LeadLostError
from tests.fakes.lead import FakeLead

READS = "this copy reads the project boards now"
STANDS_BY = "another database session leads the project boards, so this copy stands by"


@pytest.fixture
def said(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    # The poller's own name, so its log reads as one stream.
    caplog.set_level(logging.INFO, logger="shannon.services.projects")
    return caplog


async def test_each_change_of_hands_is_said_once(said: pytest.LogCaptureFixture) -> None:
    holder = FakeLead(leads=False)
    lead = BoardLead(holder)

    answers = [await lead.take(), await lead.take()]
    holder.leads = True
    answers += [await lead.take(), await lead.take()]
    holder.leads = False
    answers += [await lead.take(), await lead.take()]

    assert answers == [False, False, True, True, False, False]
    assert said.messages == [STANDS_BY, READS, STANDS_BY]


async def test_the_lead_taken_again_after_it_was_lost_is_news(
    said: pytest.LogCaptureFixture,
) -> None:
    holder = FakeLead()
    lead = BoardLead(holder)
    await lead.take()
    await lead.must_hold()

    holder.leads = False
    with pytest.raises(LeadLostError):
        await lead.must_hold()
    holder.leads = True
    await lead.take()

    assert said.messages == [READS, READS]


async def test_who_leads_after_the_database_could_not_be_asked_is_news(
    said: pytest.LogCaptureFixture,
) -> None:
    holder = FakeLead()
    lead = BoardLead(holder)
    await lead.take()

    holder.error = OSError("connection refused")
    with pytest.raises(OSError, match="refused"):
        await lead.take()
    holder.error = None
    await lead.take()

    assert said.messages == [READS, READS]
