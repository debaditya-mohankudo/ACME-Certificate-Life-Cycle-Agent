from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import config
from agent.nodes import account as account_module
from agent.nodes import scanner as scanner_module
from agent.state import AgentState


def test_scanner_marks_missing_cert_for_renewal(monkeypatch):
    original_settings = config.settings

    try:
        config.settings = SimpleNamespace(CA_PROVIDER="custom")

        monkeypatch.setattr(scanner_module.fs, "read_cert_pem", lambda _store, _domain: None)
        monkeypatch.setattr(
            scanner_module.fs,
            "cert_dir",
            lambda _store, domain: SimpleNamespace(__truediv__=lambda self, p: f"{domain}/{p}"),
        )

        state = cast(
            AgentState,
            {
                "cert_store_path": "./certs",
                "managed_domains": ["example.com"],
                "renewal_threshold_days": 30,
            },
        )

        result = scanner_module.CertificateScannerNode().run(state)

        assert result["cert_records"][0]["domain"] == "example.com"
        assert result["cert_records"][0]["needs_renewal"] is True
    finally:
        config.settings = original_settings


def test_account_setup_returns_url_and_next_nonce(monkeypatch):
    class FakeClient:
        def get_directory(self):
            return {"newAccount": "https://acme.test/newAccount"}

        def get_nonce(self, _directory):
            return "nonce-1"

        def lookup_account(self, _account_key, _nonce, _directory):
            return "https://acme.test/acct/1", "nonce-2"

    monkeypatch.setattr(account_module, "make_client", lambda: FakeClient())
    monkeypatch.setattr(account_module.jwslib, "account_key_exists", lambda _p: True)
    monkeypatch.setattr(account_module.jwslib, "load_account_key", lambda _p: object())

    state = cast(
        AgentState,
        {
            "account_key_path": "./account.key",
        },
    )

    result = account_module.AcmeAccountSetupNode().run(state)

    assert result["acme_account_url"] == "https://acme.test/acct/1"
    assert result["current_nonce"] == "nonce-2"
