"""The authorisations people grant so a server can reach their project board.

Issue #170. This is the only place in the project that keeps a credential belonging to a person,
and the only column in the schema that is encrypted. Both of those are deliberate and neither is
something to extend casually, so the reasoning is written down here.

**Why a board keeps a token when `/link` does not.** The identity round trip is finished by the
answer: GitHub says who somebody is, the row is written, and the token is dropped on the way out.
A board is read every couple of seconds for as long as it is linked, with nobody at a keyboard, so
the authorisation has to outlive the browser visit that granted it. There is no version of polling
that does not keep something.

**Why it is encrypted.** The rest of what this project stores about a person is a fact ABOUT them -
a login, an account id, a preference not to be pinged. Losing those is bad. This is a thing that
ACTS as them: with it, GitHub will move cards and read boards as that account. So it is encrypted
with a key held in the environment, which is what makes a stolen copy of the table worth nothing by
itself.

**Why it fails open on the board and closed on the credential.** A missing or unusable key means
this answers "no authorisation", which reads downstream as a board that cannot be read - loudly,
once per board, through the same sentence an unopenable board has always used. It does NOT stop the
process starting. A second lock added over a working system must not become the reason the system
stops: webhooks, deliveries and every other server would go down over a board setting, which is a
far worse failure than the one it was guarding against.

**Why a row that will not decrypt reads as absent.** A key rotated away, a row written by another
deployment, a corrupted column - none of them is a credential, and treating them as anything other
than "there isn't one" would mean sending a bearer token GitHub never issued, or worse, guessing.
The person re-authorises and the row is replaced. The warning says which it was, because the two
are fixed differently: a key that is gone is put back in `SHANNON_BOARD_CREDENTIAL_KEY`, while a
damaged row is not the key's fault, and changing the key over it would lose every other row.
"""

from __future__ import annotations

import binascii
import logging
from base64 import b64decode
from dataclasses import dataclass, field

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shannon.db.stores.board_authorizations import (
    BoardAuthorizationStore,
    HeldAuthorization,
)
from shannon.db.stores.repositories import RepositoryStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Granted:
    """An authorisation, as the thing that can act with it plus who it belongs to."""

    # It acts as the person, so a stray %r or a traceback must not print it.
    token: str = field(repr=False)
    github_login: str
    github_user_id: int


class BoardCredentials:
    """Keeping and handing back the authorisations a board is read and written under.

    One object for both halves on purpose. The encryption and the lookup are the same concern -
    a credential nobody can decrypt is a credential nobody has - and splitting them would let a
    caller fetch a row and forget to ask whether it could be read.
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        keys: str = "",
    ) -> None:
        self._sessionmaker = sessionmaker
        self._cipher = _cipher(keys)

    @property
    def usable(self) -> bool:
        """Whether this deployment can keep an authorisation at all.

        Asked before a command offers the round trip, so that somebody is told what is missing
        rather than sent to GitHub to grant something that cannot then be stored.
        """
        return self._cipher is not None

    async def remember(
        self,
        *,
        guild_id: int,
        discord_user_id: int,
        github_login: str,
        github_user_id: int,
        token: str,
    ) -> bool:
        """Keep one person's authorisation for one server, answering whether it was kept.

        False where there is no key. The caller is the OAuth callback, which has just sent
        somebody through a browser, so it has to be able to say that the trip was wasted rather
        than report a success that stored nothing.
        """
        if self._cipher is None:
            logger.error(
                "discord:%s authorised a board in guild %s and it could not be kept, because "
                "SHANNON_BOARD_CREDENTIAL_KEY is not set or could not be read",
                discord_user_id,
                guild_id,
            )
            return False

        async with self._sessionmaker() as session, session.begin():
            await BoardAuthorizationStore(session).remember(
                guild_id=guild_id,
                discord_user_id=discord_user_id,
                github_login=github_login,
                github_user_id=github_user_id,
                secret=self._cipher.encrypt(token.encode("utf-8")).decode("ascii"),
            )
        return True

    async def granted_to(self, *, guild_id: int, discord_user_id: int) -> Granted | None:
        """The authorisation this member granted in this server, if it is still readable."""
        async with self._sessionmaker() as session:
            held = await BoardAuthorizationStore(session).held(
                guild_id=guild_id, discord_user_id=discord_user_id
            )
        return self._opened(held, guild_id=guild_id, discord_user_id=discord_user_id)

    async def moving(self, *, guild_id: int, discord_user_id: int) -> str:
        """The credential a card is moved with, which is the mover's own, or an empty string.

        Satisfies `WhoIsMovingTheCard`. Deliberately NOT a fallback to whoever linked the board:
        moving a card as somebody else is the thing issue #170 exists to stop, so an empty answer
        is a refusal and the caller turns it into one before anything is written.

        Separate from `reading` below because they answer different questions. A board's own reads
        belong to the board and happen with nobody present; a write belongs to whoever asked for
        it. One method taking a nullable member would make the difference a runtime detail.
        """
        granted = await self.granted_to(guild_id=guild_id, discord_user_id=discord_user_id)
        return granted.token if granted else ""

    async def reading(self, owner: str, project_number: int) -> str:
        """The credential a linked board's own reads are made under, or an empty string.

        Satisfies `WhoTheBoardIsReadAs`, and the empty string is the contract rather than a
        shrug: no member's credential goes out, and nothing else does either.
        `HttpProjectBoards._read_as` refuses before any request with a GitHubAuthError, which is
        in the `GitHubNotFoundError | GitHubAuthError` pair every unreadable-board site already
        catches - so "nobody authorised this" needs no new branch anywhere: it is a board that
        will not open, which is what it is.

        Keyed on the BOARD and resolved through the member recorded against it, never on the
        owner. Two servers may link two different boards owned by the same account, and an
        owner-keyed lookup would read one server's board under the other's member's grant.

        And the board is resolved by whose it actually is, in one query - see
        `RepositoryStore.mirroring`. This used to look for the owner as stored and then fall back
        to ANY row with the number and a null owner, which is any server's own board of that
        number: a server that named another's board by its owner was found first, and its
        member's credential read the other server's board. Issue #201.
        """
        async with self._sessionmaker() as session:
            mirroring = await RepositoryStore(session).mirroring(
                project_number=project_number, owner=owner
            )
            # Exactly one, or nobody's. Two repositories can still be on one board: a pair linked
            # before the owner was resolved, or at the same moment before #308 made two links of
            # one board go one after the other, or a rename caught mid-way. Choosing between them
            # would be reading one server's board under the other server's member - the thing
            # keying this on the board prevents. So neither is read until one lets go, and the
            # poll says the board will not open.
            linked = mirroring[0] if len(mirroring) == 1 else None
            if linked is None or linked.project_linked_by is None:
                return ""
            held = await BoardAuthorizationStore(session).held(
                guild_id=linked.discord_guild_id, discord_user_id=linked.project_linked_by
            )
        granted = self._opened(
            held,
            guild_id=linked.discord_guild_id,
            discord_user_id=linked.project_linked_by,
        )
        return granted.token if granted else ""

    async def forget(self, *, guild_id: int, discord_user_id: int) -> bool:
        """Drop one authorisation, answering whether there was one to drop.

        Deleting this copy is not a revocation on GitHub's side, and the reply that reports this
        has to say so: the grant stands until the person withdraws it in their own settings.
        """
        async with self._sessionmaker() as session, session.begin():
            return await BoardAuthorizationStore(session).forget(
                guild_id=guild_id, discord_user_id=discord_user_id
            )

    def _opened(
        self, held: HeldAuthorization | None, *, guild_id: int, discord_user_id: int
    ) -> Granted | None:
        """Decrypt a row, or read it as absent and say why once.

        `self._cipher is None` and `held is None` are one condition rather than two arms: both
        mean there is nothing to hand back, and nothing downstream can act differently on which.
        """
        if self._cipher is None or held is None:
            return None

        # Never the ciphertext, the plaintext or a key, in either warning: an operator fixes both by
        # asking the person to authorise again, not by inspecting bytes. Which warning matters,
        # though (#310). A damaged row blamed on the key sends an operator to replace a key that
        # works, and every other row in the table is lost with it.
        try:
            raw = held.secret.encode("ascii")
        except UnicodeError:
            # Not ASCII, so not a token, and no key was ever tried.
            _say_damaged(guild_id=guild_id, discord_user_id=discord_user_id)
            return None

        try:
            token = self._cipher.decrypt(raw).decode("utf-8")
        except InvalidToken:
            if _is_a_fernet_token(raw):
                # Well formed, and no current key signed it: a key rotated away, or another
                # deployment's. A token damaged inside its body lands here too, since a broken
                # signature looks the same either way.
                logger.warning(
                    "the board authorisation discord:%s granted in guild %s cannot be read with "
                    "the current SHANNON_BOARD_CREDENTIAL_KEY, so it counts as absent; that "
                    "person can authorise again to replace it",
                    discord_user_id,
                    guild_id,
                )
            else:
                _say_damaged(guild_id=guild_id, discord_user_id=discord_user_id)
            return None
        except UnicodeError:
            # It opened, so a current key signed it, and what it holds is not text. The key is
            # provably right.
            _say_damaged(guild_id=guild_id, discord_user_id=discord_user_id)
            return None

        return Granted(
            token=token, github_login=held.github_login, github_user_id=held.github_user_id
        )


def _say_damaged(*, guild_id: int, discord_user_id: int) -> None:
    """Say once that a stored row is damaged, without naming the key as the cause (#310)."""
    logger.warning(
        "the board authorisation discord:%s granted in guild %s is damaged in the database, so it "
        "counts as absent; the credential key is not the cause, and that person can authorise "
        "again to replace it",
        discord_user_id,
        guild_id,
    )


# The smallest Fernet token: the version byte, an 8-byte time, a 16-byte IV, one 16-byte block of
# ciphertext and a 32-byte HMAC. https://github.com/fernet/spec/blob/master/Spec.md
_FERNET_VERSION = 0x80
_FERNET_FIXED = 1 + 8 + 16 + 32
_FERNET_BLOCK = 16
# What cryptography's token decoder skips: tab, line feed, form feed, carriage return and space.
_SKIPPED = b"\t\n\x0c\r "


def _is_a_fernet_token(raw: bytes) -> bool:
    """Whether a secret that would not open is shaped like a Fernet token at all.

    Only which warning to give hangs on this; whether the row opens is `decrypt`'s answer alone.
    `InvalidToken` carries no reason, and `MultiFernet` raises it the same way for bytes that are
    no token and for a token no key signed (#310).

    It accepts what `decrypt` would take from a token, and nothing more. The whitespace that
    decoder skips is skipped here too, and the padding it does without is put back: otherwise a
    token under a key that is gone, with a stray newline from a restore, would be called damaged,
    and the operator told the key is not the cause when putting it back is the fix. Anything else
    outside the alphabet makes it not a token, as it does for `decrypt`; the standard library's
    `urlsafe_b64decode` would skip it instead, and the standard alphabet's `+` and `/` are not
    this one's.
    """
    compact = raw.translate(None, _SKIPPED)
    if b"+" in compact or b"/" in compact:
        return False
    try:
        data = b64decode(compact + b"=" * (-len(compact) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        return False
    ciphertext = len(data) - _FERNET_FIXED
    return (
        data[:1] == bytes([_FERNET_VERSION])
        and ciphertext >= _FERNET_BLOCK
        and ciphertext % _FERNET_BLOCK == 0
    )


def _cipher(keys: str) -> MultiFernet | None:
    """The cipher for a comma-separated key list, or None where there is nothing usable.

    `MultiFernet` rather than `Fernet`, for one reason worth four extra lines: it encrypts with the
    first key and decrypts with any of them. So a new key goes in front without anybody
    authorising again. Nothing here re-encrypts a stored row (there is no `rotate`), so taking the
    old key out later makes every row still under it read as absent, and each owner authorises
    again. Keep old keys unless one leaked.

    None rather than a raise. This is built at startup beside everything else, and a malformed key
    must not be the reason a bot stops answering webhooks - see the module docstring.
    """
    usable: list[Fernet] = []
    for key in (one.strip() for one in keys.split(",")):
        if not key:
            continue
        try:
            usable.append(Fernet(key))
        except (ValueError, TypeError):
            # Said once, at startup, naming the setting rather than the key. A Fernet key is
            # thirty-two url-safe base64 bytes. A key pasted with its quotes still works, because
            # the base64 decoding drops them. What lands here is a truncated, mistyped or
            # wrong-length key.
            logger.error(
                "a key in SHANNON_BOARD_CREDENTIAL_KEY is not a Fernet key, so it was ignored; "
                'generate one with: python -c "from cryptography.fernet import Fernet; '
                'print(Fernet.generate_key().decode())"'
            )

    return MultiFernet(usable) if usable else None
