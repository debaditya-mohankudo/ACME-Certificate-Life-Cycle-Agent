"""
Shared pytest fixtures.

Pebble fixture
--------------
The `pebble_settings` fixture patches the module-level `config.settings`
singleton so every node in the graph talks to a local Pebble instance instead
of the configured CA. It also patches ANTHROPIC_API_KEY so no real credential
is needed for the planner's LLM-based tests.
"""
from __future__ import annotations

import json
import os
import socket
from pathlib import Path
from unittest.mock import MagicMock, patch

from langchain_core.messages import AIMessage

import pytest


# ─── Hermetic settings ────────────────────────────────────────────────────────
# A developer's own .env (gitignored, typically the Pebble one) must not change
# test outcomes. `Settings(_env_file=None)` cannot detach it — see
# test_env_example_safe — so the dotenv source is detached through model_config,
# and the import-time singleton is rebuilt without it, before any test module
# imports `config.settings`. Tests that want a file pass values explicitly.

import config as _config

_config.Settings.model_config["env_file"] = None
_config.settings = _config.Settings()


# ─── Pebble availability check ────────────────────────────────────────────────

_PEBBLE_HOST = os.getenv("PEBBLE_HOST", "localhost")


def _pebble_running(host: str = _PEBBLE_HOST, port: int = 14000) -> bool:
    """Return True if Pebble's ACME port is open."""
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


requires_pebble = pytest.mark.skipif(
    not _pebble_running(),
    reason="Pebble not running — start with: docker compose -f docker-compose.pebble.yml up -d",
)


# ─── Settings patch ───────────────────────────────────────────────────────────
# These fixtures swap the whole config.settings singleton object rather than
# mutating individual fields, and restore the original after the test.

@pytest.fixture()
def pebble_settings(tmp_path: Path):
    """
    Replace the live settings singleton with a Settings pointed at local
    Pebble, restore the original singleton object after the test.
    """
    import config
    from config import Settings

    original_settings = config.settings

    webroot = tmp_path / "webroot"
    webroot.mkdir()
    cert_store = tmp_path / "certs"
    cert_store.mkdir()
    account_key = tmp_path / "account.key"

    config.settings = Settings(
        CA_PROVIDER="custom",
        ACME_DIRECTORY_URL=f"https://{_PEBBLE_HOST}:14000/dir",
        ACME_EAB_KEY_ID="",
        ACME_EAB_HMAC_KEY="",
        MANAGED_DOMAINS=["acme-test.localhost"],
        CERT_STORE_PATH=str(cert_store),
        ACCOUNT_KEY_PATH=str(account_key),
        HTTP_CHALLENGE_MODE="webroot",
        WEBROOT_PATH=str(webroot),
        ACME_INSECURE=True,
        ACME_CA_BUNDLE="",
        MAX_RETRIES=1,
        ANTHROPIC_API_KEY="dummy-key-for-testing",  # For LLM credential check
    )

    yield config.settings

    config.settings = original_settings


# ─── DNS-01 settings fixture ──────────────────────────────────────────────────

@pytest.fixture()
def dns_settings(pebble_settings):
    """
    Extend pebble_settings to use DNS-01 challenge mode with a mocked provider.

    Mutates the already-swapped Settings instance's attrs directly — no
    separate restore needed, since pebble_settings' own teardown discards the
    whole object (DNS-field mutations included).
    """
    pebble_settings.HTTP_CHALLENGE_MODE = "dns"
    pebble_settings.DNS_PROVIDER = "cloudflare"
    pebble_settings.DNS_PROPAGATION_WAIT_SECONDS = 0
    pebble_settings.CLOUDFLARE_API_TOKEN = "fake-token-for-testing"

    yield pebble_settings


# ─── LLM mock helpers ─────────────────────────────────────────────────────────
# Scoped to the renewal planner only — error_handler/reporter's LLM paths were
# removed in task:0fecd30e and stay removed (task:362053db restores the
# planner's LLM path only).

def _mock_llm_response(content: str) -> MagicMock:
    """Return a mock that behaves like a chat model instance.

    llm.invoke() must return a real AIMessage so LangGraph's add_messages
    reducer can accept it — MagicMock is not a BaseMessage subclass.
    """
    llm = MagicMock()
    llm.invoke.return_value = AIMessage(content=content)
    return llm


PLANNER_RESPONSE = json.dumps({
    "urgent": [],
    "routine": ["acme-test.localhost"],
    "skip": [],
    "notes": "Test run — renew acme-test.localhost",
})


@pytest.fixture()
def mock_llm_nodes():
    """
    Patch init_chat_model in llm.factory so tests don't need an API key.
    Returns a planner-compatible response.
    """
    with patch(
        "llm.factory.init_chat_model",
        return_value=_mock_llm_response(PLANNER_RESPONSE),
    ):
        yield
