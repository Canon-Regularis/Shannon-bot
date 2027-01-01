from __future__ import annotations

import json
import logging

import pytest
from pydantic import SecretStr, ValidationError

from shannon.config import Settings, get_settings

# Deliberately not shaped like real credentials. A string carrying GitHub's `ghp_` prefix would
# trip push protection and secret scanners, and the masking under test does not care what the
# value looks like.
BOT_TOKEN = "placeholder-discord-bot-token"
WEBHOOK_SECRET = "placeholder-webhook-secret"
DATABASE_URL = "postgresql+asyncpg://shannon:not-a-real-password@localhost:5433/shannon"
# The App's credentials, which replaced the single API token. The private key is the one that
# matters most: it mints installation tokens for every account this bot is installed on, so a
# leak of it is worse than a leak of the token it replaced.
APP_KEY = "placeholder-github-app-private-key"
APP_SECRET = "placeholder-github-app-client-secret"
APP_WEBHOOK_SECRET = "placeholder-github-app-webhook-secret"
# The board's own application, and the key its authorisations are encrypted with. They replaced
# one shared project token: a credential of a person's rather than of the deployment, so the key
# is the one thing standing between a database copy and acting as them. Issue #170.
BOARD_SECRET = "placeholder-github-board-client-secret"
BOARD_KEY = "placeholder-board-credential-key"
# The bot's own Discord application as an OAuth client, which every one-time link now goes through
# before GitHub. Found reviewing #201. Its secret exchanges a code for who somebody is on Discord.
DISCORD_SECRET = "placeholder-discord-client-secret"

LEAKS = (
    BOT_TOKEN,
    WEBHOOK_SECRET,
    APP_KEY,
    APP_SECRET,
    APP_WEBHOOK_SECRET,
    BOARD_SECRET,
    BOARD_KEY,
    DISCORD_SECRET,
    "not-a-real-password",
)


def with_every_secret() -> Settings:
    return Settings(
        discord_token=SecretStr(BOT_TOKEN),
        github_webhook_secret=SecretStr(WEBHOOK_SECRET),
        github_app_private_key=SecretStr(APP_KEY),
        github_app_client_secret=SecretStr(APP_SECRET),
        github_app_webhook_secret=SecretStr(APP_WEBHOOK_SECRET),
        github_board_client_secret=SecretStr(BOARD_SECRET),
        board_credential_key=SecretStr(BOARD_KEY),
        discord_client_secret=SecretStr(DISCORD_SECRET),
        database_url=SecretStr(DATABASE_URL),
    )


@pytest.fixture
def settings() -> Settings:
    return with_every_secret()


def assert_hides_everything(text: str) -> None:
    for secret in LEAKS:
        assert secret not in text, f"{secret!r} leaked into {text!r}"


def test_repr_hides_credentials(settings: Settings) -> None:
    assert_hides_everything(repr(settings))


def test_str_hides_credentials(settings: Settings) -> None:
    assert_hides_everything(str(settings))


def test_model_dump_hides_credentials(settings: Settings) -> None:
    assert_hides_everything(str(settings.model_dump()))


def test_json_serialisation_hides_credentials(settings: Settings) -> None:
    assert_hides_everything(settings.model_dump_json())


def test_logging_the_settings_object_hides_credentials(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    """The failure mode this guards against is one careless logger call."""
    with caplog.at_level(logging.DEBUG):
        logging.getLogger("shannon.test").debug("configuration: %s", settings)

    assert_hides_everything(caplog.text)


def test_an_unhandled_error_carrying_the_settings_hides_credentials(
    settings: Settings,
) -> None:
    error = RuntimeError(f"startup failed with {settings!r}")

    assert_hides_everything(str(error))


def test_the_values_are_still_readable_when_asked_for(settings: Settings) -> None:
    assert settings.discord_token.get_secret_value() == BOT_TOKEN
    assert settings.github_webhook_secret.get_secret_value() == WEBHOOK_SECRET
    assert settings.github_app_private_key.get_secret_value() == APP_KEY
    assert settings.github_app_client_secret.get_secret_value() == APP_SECRET
    assert settings.github_app_webhook_secret.get_secret_value() == APP_WEBHOOK_SECRET
    assert settings.github_board_client_secret.get_secret_value() == BOARD_SECRET
    assert settings.board_credential_key.get_secret_value() == BOARD_KEY
    assert settings.discord_client_secret.get_secret_value() == DISCORD_SECRET
    assert settings.database_url.get_secret_value() == DATABASE_URL


def test_an_unset_secret_reads_as_empty() -> None:
    """Absence has to stay detectable, since an unset token means "run without the bot"."""
    bare = Settings()

    assert bare.discord_token.get_secret_value() == ""
    assert bare.github_webhook_secret.get_secret_value() == ""
    assert bare.github_app_private_key.get_secret_value() == ""
    assert bare.github_app_client_secret.get_secret_value() == ""
    assert bare.github_app_webhook_secret.get_secret_value() == ""
    assert bare.github_board_client_secret.get_secret_value() == ""
    assert bare.board_credential_key.get_secret_value() == ""
    assert bare.discord_client_secret.get_secret_value() == ""
    # SecretStr defines __len__, so an empty one is falsy. Worth pinning down, because the
    # startup path and the webhook route both branch on a credential being absent.
    assert not bare.discord_token
    assert Settings(discord_token=SecretStr(BOT_TOKEN)).discord_token


def test_credentials_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHANNON_DISCORD_TOKEN", BOT_TOKEN)

    assert Settings().discord_token.get_secret_value() == BOT_TOKEN


def test_role_names_are_not_secret() -> None:
    """Only credentials are masked. Configuration that is safe to print stays printable."""
    text = repr(Settings(role_reviewer="Maintainers"))

    assert "Maintainers" in text


def test_the_example_env_file_holds_no_real_credentials() -> None:
    from pathlib import Path

    example = Path(__file__).parents[2] / ".env.example"
    content = example.read_text(encoding="utf-8")

    for line in content.splitlines():
        if not line.startswith("SHANNON_") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        if not any(word in name for word in ("TOKEN", "SECRET")):
            continue
        assert value == "" or value.startswith("your-"), f"{name} looks like a real value"


# Settings nobody deploying this is meant to set, which is the one reason to leave something out
# of a file whose whole instruction is to copy it and fill it in.
#
# `SHANNON_BUILD` is the commit the image was built from and the Dockerfile writes it. Naming it
# here would not merely be noise: `compose.prod.yaml` hands `.env` to the container as real
# environment variables, and those beat the image's own, so a copied line would pin `/health` to
# whatever the example said and it would go on naming that commit through every deploy afterwards.
# The endpoint exists to say which build is running, so that is the one wrong answer it can give.
STAMPED_BY_THE_BUILD = {"SHANNON_BUILD"}


def test_the_example_env_file_names_every_setting() -> None:
    """The file says to copy it and fill it in, so a setting it leaves out is a feature nobody
    setting the bot up will find. A board number was the one that mattered, back when a board
    could be named here: it defaulted to zero, zero meant the board was never read, and the whole
    board mirror was therefore invisible to anybody who started from this file.
    """
    from pathlib import Path

    example = Path(__file__).parents[2] / ".env.example"
    named = {
        line.partition("=")[0].strip()
        for line in example.read_text(encoding="utf-8").splitlines()
        if line.startswith("SHANNON_") and "=" in line
    }
    wanted = {f"SHANNON_{field.upper()}" for field in Settings.model_fields} - STAMPED_BY_THE_BUILD

    assert not wanted - named, f"missing from .env.example: {sorted(wanted - named)}"


def test_nothing_stamped_by_the_build_is_offered_to_fill_in() -> None:
    """The other half, or the exclusion above is a hole rather than a rule: a line added to the
    example for one of these would be waved through by the test that is supposed to police it."""
    from pathlib import Path

    example = Path(__file__).parents[2] / ".env.example"
    named = {
        line.partition("=")[0].strip()
        for line in example.read_text(encoding="utf-8").splitlines()
        if "=" in line
    }

    assert not named & STAMPED_BY_THE_BUILD, (
        f"{sorted(named & STAMPED_BY_THE_BUILD)} is written by the image. A value here reaches "
        "the container and overrides it, so /health would report a build that is not running."
    )


def test_no_credential_reaches_the_api_response_model() -> None:
    """The settings object lives on app.state, so anything that serialises it must stay safe."""
    payload = json.loads(Settings(discord_token=SecretStr(BOT_TOKEN)).model_dump_json())

    assert payload["discord_token"] == "**********"


class TestTheLeaseCoversItsBatch:
    """Three settings have to agree, and nothing made them before."""

    def test_the_defaults_agree(self) -> None:
        settings = Settings()

        assert settings.worker_lease_seconds >= (
            settings.worker_batch_size * settings.worker_delivery_timeout_seconds
        )

    def test_a_lease_shorter_than_its_batch_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="worker_lease_seconds"):
            Settings(
                worker_lease_seconds=60,
                worker_batch_size=10,
                worker_delivery_timeout_seconds=60,
            )

    def test_raising_the_batch_size_without_the_lease_is_refused(self) -> None:
        """The way somebody would actually hit this: tuning throughput and nothing else."""
        with pytest.raises(ValidationError):
            Settings(worker_batch_size=100)

    def test_raising_both_together_is_accepted(self) -> None:
        settings = Settings(worker_batch_size=100, worker_lease_seconds=6000)

        assert settings.worker_batch_size == 100


def test_a_setting_that_is_refused_is_not_printed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue #216. Pydantic shows what it was given, and that starts with the bot's token."""
    monkeypatch.setenv("SHANNON_DISCORD_TOKEN", BOT_TOKEN)
    monkeypatch.setenv("SHANNON_WORKER_LEASE_SECONDS", "1")

    with pytest.raises(ValidationError) as refused:
        Settings()

    assert "worker_lease_seconds" in str(refused.value)
    assert "input_value" not in str(refused.value)
    assert BOT_TOKEN[:6] not in str(refused.value)


class TestTheLogFormat:
    """Issue #216. `.env.example` ships it blank, and compose is what turns blank into json."""

    @pytest.mark.parametrize(
        ("written", "read"),
        [("", "text"), ("  ", "text"), ("json", "json"), ("JSON", "json"), ("text", "text")],
    )
    def test_it_is_read_as_it_is_written(
        self, written: str, read: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SHANNON_LOG_FORMAT", written)

        assert Settings().log_format == read

    def test_anything_else_stops_the_start(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SHANNON_LOG_FORMAT", "yaml")

        with pytest.raises(ValidationError, match="log_format"):
            Settings()

    def test_the_server_asks_for_json_and_a_laptop_does_not(self) -> None:
        from pathlib import Path

        root = Path(__file__).parents[2]
        asked = "SHANNON_LOG_FORMAT: ${SHANNON_LOG_FORMAT:-json}"

        # The main process and the workers.
        assert (root / "compose.prod.yaml").read_text("utf-8").count(asked) == 2
        assert "SHANNON_LOG_FORMAT" not in (root / "docker-compose.yml").read_text("utf-8")
        assert Settings().log_format == "text"


class TestReadingSettingsOnce:
    """`get_settings` is what wiring calls, and it had never been called by anything else."""

    def test_every_caller_gets_the_same_settings(self) -> None:
        """Two callers reading the environment separately could disagree about it.

        Nothing rereads the environment mid-process today, but the container is built from this
        and a second build picking up a different database URL is not a failure anybody would
        see until the queries started going somewhere else.
        """
        get_settings.cache_clear()
        try:
            assert get_settings() is get_settings()
        finally:
            get_settings.cache_clear()


def test_every_value_compose_demands_is_in_the_example() -> None:
    """A value `compose.prod.yaml` names with `:?` stops the whole stack, not one feature.

    The test above this one polices `Settings` fields, and these are not `Settings` fields:
    `ACME_EMAIL` has no prefix at all and `SHANNON_HOSTNAME` is read by Caddy rather than by the
    application, so both were missing from the example for as long as it has existed and nothing
    said so. `scripts/deploy.sh` has meanwhile been reading `SHANNON_HOSTNAME` out of the same
    file and refusing to deploy without it, so the live path depended on a key the file that
    tells you what to write never offered.

    Read off the compose file rather than listed here, because a list is the thing that goes
    stale the next time somebody adds a `:?`.
    """
    import re
    from pathlib import Path

    root = Path(__file__).parents[2]
    demanded = set(re.findall(r"\$\{([A-Z_]+):\?", (root / "compose.prod.yaml").read_text("utf-8")))
    assert demanded, "no hard-required values found; the pattern stopped matching"

    offered = {
        line.partition("=")[0].strip()
        for line in (root / ".env.example").read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }

    assert not demanded - offered, (
        f"compose refuses to start without {sorted(demanded - offered)}, and .env.example does "
        "not say so, so a .env copied from it cannot bring the stack up"
    )
