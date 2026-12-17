"""Whether the person running a command may make this change on GitHub.

Issue #158. Every gate in this bot until now has been a Discord role: somebody holding Project
Manager could move any item in any repository the server is bound to, whatever GitHub thought of
them. That is the right answer for a server that has not connected anybody's account and the
wrong one for a server that has, where GitHub already knows who may write here and was never
asked.

This asks it, and only where the question can be answered. By default a caller who has never
proved an account is let through on the Discord role alone, which is what happened before this
existed; `SHANNON_REQUIRE_PROVED_LINKS` refuses them instead, once the App's half of `/link` is
configured. The fallback is the whole posture rather than a corner of it: a second lock added on
top of a working system must not become the reason the system stops.

What that costs is written down rather than glossed. Never running `/link` is a way to keep the
old behaviour, so this raises the floor for everybody who has connected an account and does not
close the door on anybody who has not. Closing it is `SHANNON_REQUIRE_PROVED_LINKS`, which
refuses an unproved caller outright; it is off by default because that is a decision about a
deployment rather than a default.
"""

from __future__ import annotations

import logging
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.stores.identities import ProvedAccount
from shannon.db.stores.repositories import RepositoryStore
from shannon.github import people
from shannon.github.errors import GitHubError
from shannon.github.people import Standing

logger = logging.getLogger(__name__)


class ReadsPermissions(Protocol):
    """What one GitHub account may do to one repository, and which account GitHub answered about.

    The only question asked of GitHub here, so the service that can refuse a command holds no
    handle that can also write a label. Declared again rather than imported from the grant
    service, which asks the identical question: a consumer's Protocol says what THIS caller
    needs, and sharing one would tie two services together through a third.

    The account is needed although this only refuses. A login GitHub freed after a rename can be
    taken by somebody with more access than the caller, and their answer would let the caller in.
    """

    async def collaborator_standing(self, owner: str, name: str, login: str) -> Standing: ...


class ProvesAccounts(Protocol):
    """The GitHub account somebody has proved they hold, if they have proved one.

    Two members, and the second one used not to be needed. While an unproved caller was let
    through, a deployment that cannot run the round trip had no proofs, so every caller answered
    None and the gate was inert by construction. Once `require_proved` can turn that same None
    into a refusal, inert by construction becomes refusing everything by construction - so it is
    asked rather than inferred.

    `configured` answers whether the App's half is set up - its client id and secret and a public
    URL - and not whether a link can be followed today. A deployment missing only Discord cannot
    run the round trip either, and still enforces, on purpose: `/link` names the settings it
    lacks, and leaving Discord unset must not switch enforcement off. See `refusal_for`.
    """

    @property
    def configured(self) -> bool: ...

    async def ever_proved(self, *, guild_id: int, discord_user_id: int) -> ProvedAccount | None: ...


class GitHubAccess:
    """Answers whether a caller's GitHub account may make the change they asked for."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        github: ReadsPermissions,
        proof: ProvesAccounts,
        require_proved: bool = False,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._github = github
        self._proof = proof
        self._require_proved = require_proved

    async def refusal_for(
        self, *, guild_id: int, discord_user_id: int, at_least: str
    ) -> str | None:
        """The sentence to say instead of running the command, or None to let it run.

        The sentence is built here rather than in the guard, so that nothing under
        `shannon/commands/` has to know what GitHub's permission words are, and so the wording
        sits where the style tests can read it.

        Four ways to answer None, and only one of them is the caller having enough access.
        Under `require_proved`, a proof from before links went through Discord is refused too.
        """
        proved = await self._proof.ever_proved(guild_id=guild_id, discord_user_id=discord_user_id)
        if proved is None:
            # The fallback, and the whole security posture in one branch. Nobody proved who this
            # is, so there is no GitHub account to ask about and the Discord role stands alone -
            # which is what decided every command in this bot before this existed.
            #
            # `require_proved` closes it, and the second half of that condition is not optional:
            # a deployment with no public URL cannot run the round trip, so without it this would
            # refuse every one of these commands for everybody, for ever, with the only remedy
            # being a setting nobody would connect to the symptom. The same pairing guards
            # `/assign`, for the same reason.
            #
            # The App's half alone, and deliberately not Discord's. Since #201's review a link
            # needs both, but a deployment still missing Discord keeps enforcing this: `/link`
            # refuses there by naming the two settings it lacks, which ties the remedy to the
            # symptom - and leaving Discord unset must not be a way to switch enforcement off.
            if self._require_proved and self._proof.configured:
                return (
                    "Nobody has proved which GitHub account is yours in this server, and this "
                    "server asks for that before a change is made on GitHub. Run /link, then "
                    "try again."
                )
            return None

        if self._require_proved and self._proof.configured and not proved.through_discord:
            # Before 0033 a forwarded link signed in whoever clicked it, so this proof may name
            # somebody else's account. Here the proof is what lets the caller through, so it is
            # held to the rule a grant is held to. Same pairing as above, for the same reason.
            return (
                f"Your proof of {proved.login} was made before links went through Discord, and "
                "this server asks for a current one before a change is made on GitHub. Run /link "
                "once more, then try again."
            )

        async with self._sessionmaker() as session:
            stored = await RepositoryStore(session).get_by_guild(guild_id)
        if stored is None:
            # Nothing registered, so there is no repository to ask GitHub about. The command is
            # about to fail on its own lookup with a sentence that says so; a second one here
            # would only get there first and say it worse.
            return None

        owner, _, name = stored.repo_name.partition("/")
        try:
            standing = await self._github.collaborator_standing(owner, name, proved.login)
        except GitHubError as unreachable:
            # Fail open. An outage at GitHub must not turn every gated command in every server
            # into a refusal - the same reasoning `ItemPeople` already applies to the proof
            # check beside it. It is a real hole and it is the honest trade: anybody who can
            # wait for an outage gets the Discord-role-only behaviour back for its duration.
            logger.warning(
                "could not ask GitHub what %s may do to %s, so the Discord role decides: %s",
                proved.login,
                stored.repo_name,
                unreachable.message,
            )
            return None

        if standing.account_id is not None and standing.account_id != proved.github_user_id:
            # Somebody else holds the proved login now, so their standing says nothing about the
            # caller. No account at all is left to the permission: a 404 names nobody and is no
            # access, and a 200 that leaves it out is judged as before, since this gate fails open.
            return (
                f"The name {proved.login} now belongs to a different account from the one you "
                f"proved, so this bot will not change anything on {stored.repo_name} for you. "
                "Run /link again."
            )
        if people.at_least(standing.permission, at_least):
            return None
        return _refusal(proved, stored.repo_name, standing.permission)


def _refusal(proved: ProvedAccount, full_name: str, permission: str) -> str:
    """Why GitHub would not have let this person make this change.

    Both sentences name the account. Somebody may be signed in as one they forgot they proved,
    or one they have since renamed on GitHub - which reads to this bot as an account that is not
    a collaborator while nobody holds the old login, because a login is asked about by name.
    Once somebody does, `refusal_for` says so before this is reached. Naming the account is what
    makes the answer something they can act on rather than something they have to guess at.
    """
    if permission == people.NO_ACCESS:
        return (
            f"GitHub does not have {proved.login} as a collaborator on {full_name}, so this bot "
            "will not change anything there for you. Ask for access on GitHub, or run /link "
            "again if you have changed account since you last did."
        )
    return (
        f"You are signed in as {proved.login}, who can read {full_name} but cannot write to it, "
        "so this bot will not make that change for you. Triage counts as read here, which is "
        "GitHub's own folding rather than a rule of this bot's."
    )
