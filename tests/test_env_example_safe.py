"""The example config users are told to copy must be production-safe.

docker-compose.yml, doc/SETUP.md and doc/DOCKER.md all instruct `cp .env.example
.env`, so whatever .env.example says is what a first deploy runs with. It once
shipped pointing at Pebble with ACME_INSECURE=true, which meant a production
deploy started with CA TLS verification disabled. Nothing asserted otherwise, so
nothing would have caught it coming back.

These tests pin the promise, not the wording: the file must not disable TLS
verification, must not point at a local test CA, and must agree with the code's
own default so the two cannot drift apart silently. The accompanying startup
warnings are tested here too because a log line that stops firing fails silently
— no test, no error, no one notices.
"""
from __future__ import annotations

import logging
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_EXAMPLE = REPO_ROOT / ".env.example"
ENV_PEBBLE = REPO_ROOT / ".env.pebble"


def _assignments(path: Path) -> dict[str, str]:
    """Parse the live (non-comment) KEY=VALUE assignments out of a dotenv file.

    Commented-out examples are documentation, not configuration: only what
    pydantic-settings would actually read counts.
    """
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


# ── .env.example is safe to copy ──────────────────────────────────────────────


def test_env_example_does_not_disable_tls_verification():
    """ACME_INSECURE must not be set at all in the file users copy."""
    assert "ACME_INSECURE" not in _assignments(ENV_EXAMPLE), (
        "ACME_INSECURE is assigned in .env.example. Disabling CA TLS verification "
        "belongs only in .env.pebble / docker-compose.pebble.yml."
    )


def test_env_example_does_not_point_at_a_local_test_ca():
    """ACME_DIRECTORY_URL must not be aimed at Pebble or any loopback address."""
    url = _assignments(ENV_EXAMPLE).get("ACME_DIRECTORY_URL", "")
    assert not any(host in url for host in ("localhost", "127.0.0.1", "[::1]", "pebble")), (
        f"ACME_DIRECTORY_URL={url!r} in .env.example points at a local test CA."
    )


def test_env_example_ca_provider_matches_the_code_default():
    """The example and config.py must agree, so a first-time user is never wrong either way.

    Before this, the example said `custom` (+ Pebble) while the code defaulted to
    `digicert` (which needs EAB credentials). Asserting the two are equal is what
    keeps item 3 true instead of true once.
    """
    from config import Settings

    example = _assignments(ENV_EXAMPLE)["CA_PROVIDER"]
    code_default = Settings.model_fields["CA_PROVIDER"].default
    assert example == code_default, (
        f".env.example says CA_PROVIDER={example!r} but config.py defaults to "
        f"{code_default!r}; the file users copy must match the code."
    )


def test_env_example_ca_provider_needs_no_eab_credentials():
    """The default must run out of the box: EAB-requiring CAs cannot be the example."""
    assert _assignments(ENV_EXAMPLE)["CA_PROVIDER"] not in {
        "digicert",
        "zerossl",
        "sectigo",
    }


def test_env_example_is_a_usable_settings_config(monkeypatch):
    """Loading the example as the only config source must construct Settings.

    Detaching the dotenv source matters here: a developer's own .env (gitignored,
    and typically the Pebble one) would otherwise supply the very values this test
    exists to prove the example does not. It has to be done through model_config —
    `Settings(_env_file=None)` does not work, because settings_customise_sources
    builds _CSVDotEnvSource(settings_cls) with no kwargs, so the per-call
    `_env_file` override never reaches it and `.env` is read regardless.
    """
    from config import Settings

    for key in ("ACME_INSECURE", "ACME_DIRECTORY_URL", "CA_PROVIDER", "ACME_CA_BUNDLE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", None)

    settings = Settings(**_assignments(ENV_EXAMPLE))  # type: ignore[arg-type]
    assert settings.ACME_INSECURE is False
    assert settings.ACME_DIRECTORY_URL.startswith("https://")


def test_pebble_config_still_selects_the_local_ca_with_verification_off():
    """The Pebble path keeps what .env.example gave up — it is where this belongs."""
    pebble = _assignments(ENV_PEBBLE)
    assert pebble["ACME_INSECURE"] == "true"
    assert "localhost:14000" in pebble["ACME_DIRECTORY_URL"]
    assert pebble["CA_PROVIDER"] == "custom"


# ── Startup warnings ──────────────────────────────────────────────────────────


def test_insecure_tls_logs_a_warning_at_startup(caplog):
    """ACME_INSECURE=true must be loud: it is the one setting that voids CA TLS."""
    from config import Settings

    with caplog.at_level(logging.WARNING, logger="agent"):
        Settings(
            CA_PROVIDER="custom",
            ACME_DIRECTORY_URL="https://localhost:14000/dir",
            ACME_INSECURE=True,
        )

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("ACME_INSECURE=true" in m for m in warnings), warnings
    assert any("DISABLED" in m for m in warnings), warnings


def test_verified_tls_logs_no_insecure_warning(caplog):
    """The warning must distinguish the two states, not fire unconditionally."""
    from config import Settings

    with caplog.at_level(logging.WARNING, logger="agent"):
        Settings(CA_PROVIDER="letsencrypt", ACME_INSECURE=False)

    assert not [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "ACME_INSECURE" in r.getMessage()
    ]


@pytest.mark.parametrize("provider", ["letsencrypt_staging"])
def test_test_ca_logs_a_warning_at_startup(caplog, provider):
    """A staging CA issues untrusted certs; the default must announce itself."""
    from config import Settings

    with caplog.at_level(logging.WARNING, logger="agent"):
        Settings(CA_PROVIDER=provider)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("TEST certificate authority" in m for m in warnings), warnings


def test_production_ca_logs_no_test_ca_warning(caplog):
    """A production CA must stay quiet, or the warning means nothing."""
    from config import Settings

    with caplog.at_level(logging.WARNING, logger="agent"):
        Settings(CA_PROVIDER="letsencrypt")

    assert not [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "TEST certificate authority" in r.getMessage()
    ]
