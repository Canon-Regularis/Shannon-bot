"""The cipher over a board authorisation, and what an unusable key means.

Issue #170. The round trip that stores one is tested against a real database in
`tests/integration/test_linking_through_github.py`; what is here is the half that needs no
database at all - whether a deployment can keep a credential, and what it says when it cannot.

The rule these pin is that a key problem must never be a startup problem. A lock added over a
working system must not become the reason the system stops: taking webhooks, deliveries and every
other server down over a board setting would be a far worse failure than the one it guards against.
So an unusable key answers "boards are off", loudly, and the process carries on.
"""

from __future__ import annotations

import base64
from collections.abc import Callable

import pytest
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy.ext.asyncio import async_sessionmaker

from shannon.db.stores.board_authorizations import HeldAuthorization
from shannon.services.board_credentials import (
    BoardCredentials,
    Granted,
    _cipher,
    _is_a_fernet_token,
)
from tests.support.credentials import BOARD_KEY, OTHER_BOARD_KEY


class TestWhetherADeploymentCanKeepOne:
    """`usable` is asked before a command offers the round trip, so that somebody is told what is
    missing rather than sent to GitHub to grant something that cannot then be stored."""

    def test_a_real_key_can(self) -> None:
        assert BoardCredentials(None, keys=BOARD_KEY).usable is True  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "keys",
        ["", "   ", ",", ",,", "not-a-fernet-key", "'quoted'"],
        ids=["unset", "whitespace", "comma", "commas", "prose", "quoted"],
    )
    def test_nothing_usable_cannot(self, keys: str) -> None:
        """Every shape of nothing, and text that is not a key at all, quoted or not. A real key
        with quotes around it is not in this list: Fernet's base64 decoding drops the quotes, so
        that one works."""
        assert BoardCredentials(None, keys=keys).usable is False  # type: ignore[arg-type]

    def test_a_usable_key_beside_a_broken_one_still_works(self) -> None:
        """A list is edited by hand during a rotation, so one bad entry must not take the good one
        with it. The broken entry is dropped and said; the deployment keeps working."""
        assert (
            BoardCredentials(None, keys=f"{BOARD_KEY},oops").usable is True  # type: ignore[arg-type]
        )


class TestWhatAnUnusableKeyIsReportedAs:
    def test_a_broken_key_is_said_once_and_names_the_setting(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Naming the setting rather than the key, because the key is the secret and the setting
        is the thing somebody can go and look at. The line carries the command that generates a
        good one, since that is the next thing they need."""
        with caplog.at_level("ERROR"):
            _cipher("not-a-fernet-key")

        assert caplog.text.count("SHANNON_BOARD_CREDENTIAL_KEY") == 1
        assert "Fernet.generate_key()" in caplog.text

    def test_a_broken_key_is_never_itself_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        """A malformed key is still somebody's attempt at a secret. The quoted key here is in fact
        accepted, so nothing is logged at all."""
        with caplog.at_level("DEBUG"):
            _cipher(f"'{BOARD_KEY}'")

        assert BOARD_KEY not in caplog.text

    def test_nothing_at_all_is_not_an_error(self, caplog: pytest.LogCaptureFixture) -> None:
        """A deployment that uses no board has no key, and that is not a misconfiguration. Only a
        key that was meant to work and does not is worth a line."""
        with caplog.at_level("ERROR"):
            _cipher("")

        assert caplog.text == ""


class TestTheCipherItself:
    def test_a_token_round_trips(self) -> None:
        cipher = _cipher(BOARD_KEY)
        assert cipher is not None
        assert cipher.decrypt(cipher.encrypt(b"gho_abc")) == b"gho_abc"

    def test_the_ciphertext_is_not_the_token(self) -> None:
        cipher = _cipher(BOARD_KEY)
        assert cipher is not None
        assert b"gho_abc" not in cipher.encrypt(b"gho_abc")

    def test_the_same_token_encrypts_differently_each_time(self) -> None:
        """Fernet carries a random IV, so two rows holding the same token do not look alike. Worth
        asserting rather than assuming: equal ciphertexts would tell anybody reading the table
        which people had authorised the same account."""
        cipher = _cipher(BOARD_KEY)
        assert cipher is not None
        assert cipher.encrypt(b"gho_abc") != cipher.encrypt(b"gho_abc")

    def test_the_first_key_is_the_one_that_writes(self) -> None:
        """Newest first, which is what lets a new key go in front without anybody authorising
        again. Taking the old key out is another matter: nothing re-encrypts stored rows."""
        rotated = _cipher(f"{OTHER_BOARD_KEY},{BOARD_KEY}")
        newest = _cipher(OTHER_BOARD_KEY)
        assert rotated is not None
        assert newest is not None
        assert newest.decrypt(rotated.encrypt(b"gho_abc")) == b"gho_abc"


def _token(body: bytes) -> str:
    """Bytes laid out as a token, in the alphabet a stored secret uses."""
    return base64.urlsafe_b64encode(body).decode("ascii")


_A_REAL_TOKEN = base64.urlsafe_b64decode(Fernet(BOARD_KEY).encrypt(b"gho_token"))
# 57 bytes around the ciphertext, which is one 16-byte block here and two in the longer one.
assert len(_A_REAL_TOKEN) == 57 + 16
_A_LONGER_TOKEN = base64.urlsafe_b64decode(Fernet(BOARD_KEY).encrypt(b"gho_a_longer_token_"))
assert len(_A_LONGER_TOKEN) == 57 + 32

# Rows no key is to blame for. Each reads as absent, as a row under a key that is gone does, but
# says it is damaged rather than sending the operator after `SHANNON_BOARD_CREDENTIAL_KEY` (#310).
DAMAGED = pytest.mark.parametrize(
    "secret",
    [
        "gAAAAébc",
        "not a token",
        _token(b"\x81" + _A_REAL_TOKEN[1:]),
        # No ciphertext at all: whole blocks, as zero is, and fewer than one.
        _token(_A_REAL_TOKEN[:57]),
        # More than one block, and not whole ones.
        _token(_A_LONGER_TOKEN[:-1]),
        # A real token whose plaintext is not UTF-8, which only a foreign writer can make. A
        # current key opened it, so the key is provably right.
        Fernet(BOARD_KEY).encrypt(b"\xff\xfe").decode("ascii"),
    ],
    ids=["not-ascii", "not-a-token", "wrong-version", "too-short", "not-whole-blocks", "not-utf-8"],
)


def _opened(secret: str) -> Granted | None:
    # Never opened: deciding what a row means needs no database.
    credentials = BoardCredentials(async_sessionmaker(), keys=BOARD_KEY)
    held = HeldAuthorization(secret=secret, github_login="octocat", github_user_id=1)
    return credentials._opened(held, guild_id=1, discord_user_id=555)


class TestADamagedRow:
    """A row this deployment did not write can hold anything. It reads as absent, like a row under
    a key that is gone. Raising instead stops the poller for every board after this one."""

    @DAMAGED
    def test_it_reads_as_absent_and_is_said_once(
        self, secret: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level("WARNING"):
            assert _opened(secret) is None

        assert caplog.text.count("counts as absent") == 1

    @DAMAGED
    def test_it_is_not_blamed_on_the_key(
        self, secret: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Blamed on the key, it sends an operator to replace one that works, and every other row
        in the table goes with it while this one stays damaged."""
        with caplog.at_level("WARNING"):
            _opened(secret)

        assert "SHANNON_BOARD_CREDENTIAL_KEY" not in caplog.text
        assert "is damaged in the database" in caplog.text
        assert "authorise again" in caplog.text
        assert secret not in caplog.text

    def test_a_token_no_current_key_signed_is_blamed_on_the_key(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A key rotated away, or another deployment's: putting the key back is the fix."""
        secret = Fernet(OTHER_BOARD_KEY).encrypt(b"gho_token").decode("ascii")

        with caplog.at_level("WARNING"):
            assert _opened(secret) is None

        assert (
            caplog.text.count("cannot be read with the current SHANNON_BOARD_CREDENTIAL_KEY") == 1
        )
        assert "damaged" not in caplog.text
        assert secret not in caplog.text


class TestWhatCountsAsATokenShape:
    """Which warning a row that will not open gets. Whether it opens is never decided here."""

    def test_a_real_token_does(self) -> None:
        assert _is_a_fernet_token(Fernet(OTHER_BOARD_KEY).encrypt(b"gho_token"))

    def test_one_without_its_padding_does(self) -> None:
        """`decrypt` takes it, so it is a token whoever signed it."""
        padded = Fernet(OTHER_BOARD_KEY).encrypt(b"gho_token")
        token = padded.rstrip(b"=")

        assert token != padded, "this token had no padding to take off"
        assert _is_a_fernet_token(token)

    @pytest.mark.parametrize(
        "damaged",
        [
            # In place of one character, so the length still decodes and only the character is
            # wrong. `+` and `/` are the standard alphabet's, which the plain decoder would read.
            lambda token: token[:20] + b"+" + token[21:],
            lambda token: token[:20] + b"/" + token[21:],
            lambda token: token[:20] + b"*" + token[21:],
            lambda token: token[:20] + b"\x0b" + token[21:],
            lambda token: token + b"=",
        ],
        ids=["plus", "slash", "star", "vertical-tab", "extra-padding"],
    )
    def test_a_character_decrypt_refuses_makes_it_not_one(
        self, damaged: Callable[[bytes], bytes]
    ) -> None:
        signer = Fernet(OTHER_BOARD_KEY)
        secret = damaged(signer.encrypt(b"gho_token"))

        with pytest.raises(InvalidToken):
            MultiFernet([signer]).decrypt(secret)
        assert not _is_a_fernet_token(secret)

    @pytest.mark.parametrize("stray", [b" ", b"\t", b"\n", b"\r\n", b"\x0c"])
    def test_whitespace_decrypt_skips_still_leaves_one(self, stray: bytes) -> None:
        """A row restored with a newline on the end still opens under the key that wrote it, so a
        key that is gone is still the thing to blame."""
        token = Fernet(OTHER_BOARD_KEY).encrypt(b"gho_token")

        assert MultiFernet([Fernet(OTHER_BOARD_KEY)]).decrypt(
            stray + token[:20] + stray + token[20:] + stray
        )
        assert _is_a_fernet_token(stray + token[:20] + stray + token[20:] + stray)

    def test_whatever_the_key_that_wrote_it_would_open_is_one(self) -> None:
        """Every byte put in, or in place of, a character at either end and in the middle. Called
        damaged, a row its own key still opens would tell the operator the key is not the cause
        when putting that key back is the fix."""
        signer = Fernet(OTHER_BOARD_KEY)
        token = signer.encrypt(b"gho_token")
        opener = MultiFernet([signer])
        opened = 0
        for where in (0, 20, len(token) - 1):
            for byte in range(256):
                stray = bytes([byte])
                for secret in (
                    token[:where] + stray + token[where:],
                    token[:where] + stray + token[where + 1 :],
                ):
                    try:
                        opener.decrypt(secret)
                    except InvalidToken:
                        continue
                    opened += 1
                    assert _is_a_fernet_token(secret), secret

        assert opened > 3, "nothing opened, so this proves nothing"


class TestAGrantedToken:
    """The plaintext acts as the person. A careless `%r`, an assertion diff or a traceback that
    shows locals must not print it."""

    def test_it_stays_out_of_repr_and_str(self) -> None:
        granted = Granted(token="gho_x", github_login="a", github_user_id=1)

        assert "gho_x" not in repr(granted)
        assert "gho_x" not in str(granted)

    def test_it_still_counts_for_equality(self) -> None:
        assert Granted(token="gho_x", github_login="a", github_user_id=1) != Granted(
            token="gho_y", github_login="a", github_user_id=1
        )
