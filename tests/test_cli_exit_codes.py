"""Exit codes for `main.py --once` (task:b974b683).

The contract cron, systemd timers and Kubernetes Jobs rely on:
  0  every due certificate renewed, or nothing was due
  1  could not start: bad config, bad flag, no domains, missing LLM key, crash
  2  the run finished but one or more domains failed (failed_renewals non-empty)

And the placement rule behind it: only the CLI handler exits. run_once returns
the final state to every caller, so the MCP server and the scheduler still see
a partial failure as data rather than a SystemExit.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import config
import main

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_cli_once(monkeypatch, final_state: dict) -> None:
    monkeypatch.setattr(main, "apply_runtime_settings_overrides", lambda **_: None)
    monkeypatch.setattr(main, "run_once", lambda domains=None, use_checkpoint=False: final_state)
    monkeypatch.setattr(sys, "argv", ["main.py", "--once"])
    main.main()


def test_exit_codes_are_distinct_and_fixed():
    assert (main.EXIT_OK, main.EXIT_STARTUP_ERROR, main.EXIT_DOMAINS_FAILED) == (0, 1, 2)


def test_once_all_renewed_exits_0(monkeypatch):
    # Returning normally from main() is exit 0.
    _run_cli_once(monkeypatch, {"completed_renewals": ["a.example.com"], "failed_renewals": []})


def test_once_nothing_due_exits_0(monkeypatch):
    _run_cli_once(monkeypatch, {"completed_renewals": [], "failed_renewals": []})


def test_once_any_failed_domain_exits_2(monkeypatch):
    with pytest.raises(SystemExit) as exc:
        _run_cli_once(
            monkeypatch,
            {"completed_renewals": ["a.example.com"], "failed_renewals": ["b.example.com"]},
        )
    assert exc.value.code == main.EXIT_DOMAINS_FAILED


def test_once_no_managed_domains_exits_1(monkeypatch):
    monkeypatch.setattr(main, "apply_runtime_settings_overrides", lambda **_: None)
    monkeypatch.setattr(config, "settings", SimpleNamespace(MANAGED_DOMAINS=[], LLM_DISABLED=True))
    monkeypatch.setattr(sys, "argv", ["main.py", "--once"])

    with pytest.raises(SystemExit) as exc:
        main.main()
    assert exc.value.code == main.EXIT_STARTUP_ERROR


def test_bad_flag_value_exits_1_not_argparse_2(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["main.py", "--once", "--days", "not-a-number"])

    with pytest.raises(SystemExit) as exc:
        main.main()
    assert exc.value.code == main.EXIT_STARTUP_ERROR
    assert "invalid int value" in capsys.readouterr().err


def test_once_invalid_config_exits_1(tmp_path):
    """An invalid setting fails Settings() at import time; the process exits 1.

    Real subprocess, because the failure happens while importing config.
    MANAGED_DOMAINS is empty, so even if validation somehow passed the run
    would stop at the no-domains check (also exit 1) before any network call;
    the ValidationError assertion tells the two apart.
    """
    env = {
        **os.environ,
        "CA_PROVIDER": "bogus",
        "MANAGED_DOMAINS": "",
        "LLM_DISABLED": "true",
    }
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "main.py"), "--once"],
        cwd=tmp_path,  # no .env here
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == main.EXIT_STARTUP_ERROR, proc.stderr[-2000:]
    assert "ValidationError" in proc.stderr
    assert "CA_PROVIDER" in proc.stderr


def _fake_settings(tmp_path) -> SimpleNamespace:
    return SimpleNamespace(
        MANAGED_DOMAINS=["a.example.com"],
        LLM_DISABLED=True,
        CERT_STORE_PATH=str(tmp_path / "certs"),
        ACCOUNT_KEY_PATH=str(tmp_path / "account.key"),
        RENEWAL_THRESHOLD_DAYS=30,
        MAX_RETRIES=3,
        WEBROOT_PATH=None,
    )


def _fake_graph_returning(final_state: dict):
    class _Graph:
        def invoke(self, state, config=None):
            return final_state

    return lambda use_checkpointing=False: _Graph()


def test_run_once_returns_state_with_failed_domains(monkeypatch, tmp_path):
    import agent.graph

    final_state = {"completed_renewals": [], "failed_renewals": ["a.example.com"]}
    monkeypatch.setattr(agent.graph, "build_graph", _fake_graph_returning(final_state))

    assert main.run_once(settings=_fake_settings(tmp_path)) is final_state


def test_mcp_renew_once_keeps_state_on_failed_domains(monkeypatch, tmp_path):
    """The MCP path turns SystemExit into RuntimeError; a failed domain must not reach it."""
    import agent.graph
    import mcp_server

    final_state = {"completed_renewals": [], "failed_renewals": ["a.example.com"]}
    monkeypatch.setattr(agent.graph, "build_graph", _fake_graph_returning(final_state))

    result = mcp_server._run_renew_once(
        domains=["a.example.com"], checkpoint=False, settings=_fake_settings(tmp_path)
    )
    assert result["failed_renewals"] == ["a.example.com"]


def _run_cli_revoke(monkeypatch, final_state: dict) -> None:
    monkeypatch.setattr(main, "apply_runtime_settings_overrides", lambda **_: None)
    monkeypatch.setattr(main, "run_revocation", lambda **_: final_state)
    monkeypatch.setattr(sys, "argv", ["main.py", "--revoke-cert", "a.example.com"])
    main.main()


def test_revoke_all_revoked_exits_0(monkeypatch):
    _run_cli_revoke(monkeypatch, {"revoked_domains": ["a.example.com"], "failed_revocations": []})


def test_revoke_any_failed_domain_exits_2(monkeypatch):
    with pytest.raises(SystemExit) as exc:
        _run_cli_revoke(
            monkeypatch,
            {"revoked_domains": ["a.example.com"], "failed_revocations": ["b.example.com"]},
        )
    assert exc.value.code == main.EXIT_DOMAINS_FAILED


def test_mcp_revoke_keeps_state_on_failed_domains(monkeypatch, tmp_path):
    """run_revocation returns the state; only the CLI handler exits."""
    import agent.revocation_graph
    import mcp_server

    final_state = {"revoked_domains": [], "failed_revocations": ["a.example.com"]}
    monkeypatch.setattr(
        agent.revocation_graph, "build_revocation_graph", _fake_graph_returning(final_state)
    )
    result = mcp_server._run_revoke(
        domains=["a.example.com"], reason=0, checkpoint=False, settings=_fake_settings(tmp_path)
    )
    assert result["failed_revocations"] == ["a.example.com"]
