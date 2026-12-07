from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
import sys

import pytest

import config
import main


def test_suppress_core_dumps_sets_rlimit_core_to_zero():
    resource = pytest.importorskip("resource")

    # setrlimit(0, 0) lowers the hard limit too, which cannot be raised back
    # without privilege — so there is no restorable prior state to save here.
    main.suppress_core_dumps()
    assert resource.getrlimit(resource.RLIMIT_CORE) == (0, 0)


def test_suppress_core_dumps_no_resource_module_is_noop(monkeypatch):
    monkeypatch.setitem(sys.modules, "resource", None)
    main.suppress_core_dumps()  # must not raise


def test_apply_runtime_settings_overrides_custom(monkeypatch):
    original_settings = config.settings
    monkeypatch.setenv("CA_PROVIDER", "digicert")
    monkeypatch.setenv("ACME_DIRECTORY_URL", "")

    try:
        main.apply_runtime_settings_overrides(
            ca_provider="custom",
            acme_directory_url="https://localhost:14000/dir",
        )
        assert config.settings.CA_PROVIDER == "custom"
        assert config.settings.ACME_DIRECTORY_URL == "https://localhost:14000/dir"
    finally:
        config.settings = original_settings


def test_apply_runtime_settings_overrides_named_provider_uses_preset(monkeypatch):
    original_settings = config.settings
    monkeypatch.setenv("CA_PROVIDER", "custom")
    monkeypatch.setenv("ACME_DIRECTORY_URL", "https://example.invalid/dir")

    try:
        main.apply_runtime_settings_overrides(
            ca_provider="letsencrypt",
            acme_directory_url="https://override.invalid/dir",
        )
        assert config.settings.CA_PROVIDER == "letsencrypt"
        assert config.settings.ACME_DIRECTORY_URL == "https://acme-v02.api.letsencrypt.org/directory"
    finally:
        config.settings = original_settings


def test_list_domains_expiring_within_filters_and_sorts(monkeypatch):
    original_settings = config.settings

    try:
        config.settings = SimpleNamespace(
            MANAGED_DOMAINS=["a.example.com", "b.example.com", "c.example.com", "d.example.com"],
            CERT_STORE_PATH="/tmp/certs",
        )

        pem_by_domain = {
            "a.example.com": "pem_a",
            "b.example.com": "pem_b",
            "c.example.com": "pem_c",
            "d.example.com": None,
        }
        days_by_pem = {
            "pem_a": 40,
            "pem_b": 30,
            "pem_c": -2,
        }

        monkeypatch.setattr(
            "storage.filesystem.read_cert_pem",
            lambda cert_store_path, domain: pem_by_domain[domain],
        )
        monkeypatch.setattr("storage.filesystem.parse_expiry", lambda pem: pem)
        monkeypatch.setattr(
            "storage.filesystem.days_until_expiry",
            lambda expiry: days_by_pem[expiry],
        )

        result = main.list_domains_expiring_within(days=30)

        assert result == ["c.example.com", "b.example.com"]
    finally:
        config.settings = original_settings


def test_list_domains_expiring_within_exits_when_no_domains_configured():
    original_settings = config.settings

    try:
        config.settings = SimpleNamespace(MANAGED_DOMAINS=[], CERT_STORE_PATH="/tmp/certs")
        with pytest.raises(SystemExit) as exc:
            main.list_domains_expiring_within(days=30)
        assert exc.value.code == 1
    finally:
        config.settings = original_settings


def test_get_domain_statuses_classifies_domains(monkeypatch):
    original_settings = config.settings

    try:
        config.settings = SimpleNamespace(CERT_STORE_PATH="/tmp/certs", RENEWAL_THRESHOLD_DAYS=30)

        class FakeExpiry:
            def __init__(self, value: str):
                self.value = value

            def isoformat(self) -> str:
                return self.value

        pem_by_domain = {
            "missing.example.com": None,
            "expired.example.com": "pem_expired",
            "soon.example.com": "pem_soon",
            "ok.example.com": "pem_ok",
        }
        expiry_by_pem = {
            "pem_expired": FakeExpiry("2025-01-01T00:00:00+00:00"),
            "pem_soon": FakeExpiry("2026-03-01T00:00:00+00:00"),
            "pem_ok": FakeExpiry("2026-07-01T00:00:00+00:00"),
        }
        days_by_expiry = {
            expiry_by_pem["pem_expired"]: -1,
            expiry_by_pem["pem_soon"]: 7,
            expiry_by_pem["pem_ok"]: 120,
        }

        monkeypatch.setattr(
            "storage.filesystem.read_cert_pem",
            lambda cert_store_path, domain: pem_by_domain[domain],
        )
        monkeypatch.setattr("storage.filesystem.parse_expiry", lambda pem: expiry_by_pem[pem])
        monkeypatch.setattr(
            "storage.filesystem.days_until_expiry",
            lambda expiry: days_by_expiry[expiry],
        )
        monkeypatch.setattr("storage.filesystem.parse_issuer", lambda pem: f"issuer-for-{pem}")

        statuses = main.get_domain_statuses(
            ["missing.example.com", "expired.example.com", "soon.example.com", "ok.example.com"]
        )

        assert statuses[0]["status"] == "missing"
        assert statuses[0]["cert_found"] is False
        assert statuses[0]["issuer"] is None

        assert statuses[1]["issuer"] == "issuer-for-pem_expired"

        assert statuses[1]["status"] == "expired"
        assert statuses[1]["expired"] is True
        assert statuses[1]["days_until_expiry"] == -1

        assert statuses[2]["status"] == "expiring_soon"
        assert statuses[2]["expired"] is False
        assert statuses[2]["days_until_expiry"] == 7

        assert statuses[3]["status"] == "valid"
        assert statuses[3]["expired"] is False
        assert statuses[3]["days_until_expiry"] == 120
    finally:
        config.settings = original_settings


def test_get_domain_statuses_exits_when_empty_domains():
    with pytest.raises(SystemExit) as exc:
        main.get_domain_statuses([])
    assert exc.value.code == 1


def test_cli_domain_status_prints_results(monkeypatch, capsys):
    received_domains = []

    def _fake_statuses(domains):
        received_domains.extend(domains)
        return [
            {"domain": "a.example.com", "status": "valid"},
            {"domain": "b.example.com", "status": "expired"},
        ]

    monkeypatch.setattr(main, "get_domain_statuses", _fake_statuses)
    monkeypatch.setattr(main, "apply_runtime_settings_overrides", lambda **_: None)
    monkeypatch.setattr(sys, "argv", ["main.py", "--domain-status", "a.example.com", "b.example.com"])

    main.main()

    assert received_domains == ["a.example.com", "b.example.com"]
    stdout = capsys.readouterr().out.strip().splitlines()
    assert stdout == [
        '{"domain": "a.example.com", "status": "valid"}',
        '{"domain": "b.example.com", "status": "expired"}',
    ]


@pytest.mark.parametrize("flag", ["--expiring", "--expiring-in-30-days"])
def test_cli_expiring_uses_threshold_and_domains_override(monkeypatch, capsys, flag):
    calls = []
    monkeypatch.setattr(
        config, "settings", SimpleNamespace(RENEWAL_THRESHOLD_DAYS=21), raising=False
    )

    def _fake_list(days, domains=None):
        calls.append((days, domains))
        return ["b.example.com", "a.example.com"]

    monkeypatch.setattr(main, "list_domains_expiring_within", _fake_list)
    monkeypatch.setattr(main, "apply_runtime_settings_overrides", lambda **_: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "main.py",
            flag,
            "--domains",
            "a.example.com",
            "b.example.com",
        ],
    )

    main.main()

    assert calls == [(21, ["a.example.com", "b.example.com"])]
    assert capsys.readouterr().out.strip().splitlines() == [
        "b.example.com",
        "a.example.com",
    ]


def _run_expiring(monkeypatch, argv, threshold=30, found=("b.example.com", "a.example.com")):
    calls = []
    monkeypatch.setattr(
        config, "settings", SimpleNamespace(RENEWAL_THRESHOLD_DAYS=threshold), raising=False
    )

    def _fake_list(days, domains=None):
        calls.append(days)
        return list(found)

    monkeypatch.setattr(main, "list_domains_expiring_within", _fake_list)
    monkeypatch.setattr(main, "apply_runtime_settings_overrides", lambda **_: None)
    monkeypatch.setattr(sys, "argv", ["main.py", *argv])
    main.main()
    return calls


def test_cli_expiring_within_uses_explicit_window_not_threshold(monkeypatch, capsys):
    calls = _run_expiring(monkeypatch, ["--expiring-within", "7"], threshold=30)

    assert calls == [7]
    assert capsys.readouterr().out.strip().splitlines() == ["b.example.com", "a.example.com"]


def test_cli_expiring_within_empty_message_names_window(monkeypatch, capsys):
    _run_expiring(monkeypatch, ["--expiring-within", "7"], found=())

    assert capsys.readouterr().out.strip() == "No domains expiring within 7 days."


@pytest.mark.parametrize(
    "argv, days",
    [
        (["--expiring", "--json"], 21),
        (["--expiring-in-30-days", "--json"], 21),
        (["--expiring-within", "7", "--json"], 7),
    ],
)
def test_cli_expiring_json_is_one_sorted_object(monkeypatch, capsys, argv, days):
    calls = _run_expiring(monkeypatch, argv, threshold=21)

    assert calls == [days]
    assert capsys.readouterr().out == (
        '{"domains": ["b.example.com", "a.example.com"], "within_days": %d}\n' % days
    )


def test_cli_expiring_json_with_no_domains_is_still_json(monkeypatch, capsys):
    _run_expiring(monkeypatch, ["--expiring", "--json"], threshold=21, found=())

    assert capsys.readouterr().out == '{"domains": [], "within_days": 21}\n'


@pytest.mark.parametrize("bad", ["0", "-3", "abc"])
def test_cli_expiring_within_rejects_non_positive_or_non_integer(monkeypatch, capsys, bad):
    monkeypatch.setattr(sys, "argv", ["main.py", "--expiring-within", bad])

    with pytest.raises(SystemExit) as exc:
        main.main()

    assert exc.value.code == main.EXIT_STARTUP_ERROR


def test_cli_json_rejected_outside_expiring_queries(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["main.py", "--domain-status", "a.example.com", "--json"])

    with pytest.raises(SystemExit) as exc:
        main.main()

    assert exc.value.code == main.EXIT_STARTUP_ERROR
    assert "--json applies only to" in capsys.readouterr().err


def test_cli_expiring_within_conflicts_with_expiring(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["main.py", "--expiring", "--expiring-within", "7"])

    with pytest.raises(SystemExit) as exc:
        main.main()

    assert exc.value.code == main.EXIT_STARTUP_ERROR
    assert "not allowed with argument" in capsys.readouterr().err


def test_cli_applies_runtime_overrides_before_action(monkeypatch):
    order = []

    def _fake_apply_runtime_settings_overrides(**kwargs):
        order.append(("override", kwargs))

    def _fake_run_once(domains=None, use_checkpoint=False):
        order.append(("run_once", domains, use_checkpoint))
        return {}

    monkeypatch.setattr(main, "apply_runtime_settings_overrides", _fake_apply_runtime_settings_overrides)
    monkeypatch.setattr(main, "run_once", _fake_run_once)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "main.py",
            "--once",
            "--domains",
            "a.example.com",
            "b.example.com",
            "--ca-provider",
            "custom",
            "--acme-directory-url",
            "https://localhost:14000/dir",
        ],
    )

    main.main()

    assert order[0][0] == "override"
    assert order[0][1] == {
        "ca_provider": "custom",
        "acme_directory_url": "https://localhost:14000/dir",
        "optional_finalize_params": None,
    }
    assert order[1] == ("run_once", ["a.example.com", "b.example.com"], False)


def test_cli_rejects_unknown_ca_provider(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["main.py", "--once", "--ca-provider", "nope"])

    with pytest.raises(SystemExit) as exc:
        main.main()

    # A usage error is a startup error (1); exit 2 is reserved for failed
    # domains (task:b974b683), so argparse's own 2 must not leak through.
    assert exc.value.code == main.EXIT_STARTUP_ERROR == 1
    stderr = capsys.readouterr().err
    assert "invalid choice" in stderr


def test_cli_domain_status_requires_domains(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["main.py", "--domain-status"])

    with pytest.raises(SystemExit) as exc:
        main.main()

    assert exc.value.code == main.EXIT_STARTUP_ERROR == 1
    stderr = capsys.readouterr().err
    assert "expected at least one argument" in stderr


def test_cli_help_contains_all_supported_flags(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["main.py", "--help"])

    with pytest.raises(SystemExit) as exc:
        main.main()

    assert exc.value.code == 0
    help_text = capsys.readouterr().out

    expected_flags = [
        "--once",
        "--schedule",
        "--revoke-cert",
        "--reason",
        "--domains",
        "--checkpoint",
        "--expiring",
        "--expiring-in-30-days",
        "--domain-status",
        "--ca-provider",
        "--acme-directory-url",
        "--generate-test-cert",
        "--days",
    ]

    for flag in expected_flags:
        assert flag in help_text


def test_generate_test_cert_with_custom_days(monkeypatch, tmp_path):
    """Test generate_test_cert with explicit validity period."""
    original_settings = config.settings
    
    try:
        config.settings = SimpleNamespace(
            CERT_STORE_PATH=str(tmp_path),
        )
        main.generate_test_cert(domain="test.example.com", days=90)
        
        # Verify files were created
        cert_file = tmp_path / "test.example.com" / "cert.pem"
        key_file = tmp_path / "test.example.com" / "privkey.pem"
        metadata_file = tmp_path / "test.example.com" / "metadata.json"
        
        assert cert_file.exists()
        assert key_file.exists()
        assert metadata_file.exists()
    finally:
        config.settings = original_settings


def test_generate_test_cert_with_default_days(monkeypatch, tmp_path):
    """Test generate_test_cert with default 30 days."""
    original_settings = config.settings
    
    try:
        config.settings = SimpleNamespace(
            CERT_STORE_PATH=str(tmp_path),
        )
        main.generate_test_cert(domain="another.example.com")
        
        # Verify files were created
        cert_file = tmp_path / "another.example.com" / "cert.pem"
        key_file = tmp_path / "another.example.com" / "privkey.pem"
        
        assert cert_file.exists()
        assert key_file.exists()
    finally:
        config.settings = original_settings


def test_generate_test_cert_rejects_empty_domain(monkeypatch, tmp_path):
    """Test generate_test_cert rejects empty domain."""
    original_settings = config.settings
    
    try:
        config.settings = SimpleNamespace(
            CERT_STORE_PATH=str(tmp_path),
        )
        with pytest.raises(SystemExit) as exc:
            main.generate_test_cert(domain="", days=30)
        assert exc.value.code == 1
    finally:
        config.settings = original_settings


def test_generate_test_cert_rejects_invalid_days(monkeypatch, tmp_path):
    """Test generate_test_cert rejects invalid days range."""
    original_settings = config.settings
    
    try:
        config.settings = SimpleNamespace(
            CERT_STORE_PATH=str(tmp_path),
        )
        # Too few days
        with pytest.raises(SystemExit) as exc:
            main.generate_test_cert(domain="test.com", days=0)
        assert exc.value.code == 1
        
        # Too many days
        with pytest.raises(SystemExit) as exc:
            main.generate_test_cert(domain="test.com", days=3651)
        assert exc.value.code == 1
    finally:
        config.settings = original_settings


def test_cli_tui_dispatches_to_tui_command(monkeypatch):
    called = []
    monkeypatch.setattr(main, "apply_runtime_settings_overrides", lambda **_: None)
    monkeypatch.setattr(sys, "argv", ["main.py", "--tui"])

    class _FakeApp:
        def run(self):
            called.append(True)

    # Patch the import site inside cmd_tui, not a module-level main.AcmeTuiApp
    # (there is none — the import is intentionally lazy so main.py doesn't
    # require the optional `tui` extra to be installed for non-TUI usage).
    import types

    fake_tui_app_module = types.ModuleType("tui.app")
    fake_tui_app_module.AcmeTuiApp = _FakeApp
    monkeypatch.setitem(sys.modules, "tui.app", fake_tui_app_module)

    main.main()

    assert called == [True]


def test_cli_tui_missing_extra_exits_cleanly(monkeypatch):
    monkeypatch.setattr(main, "apply_runtime_settings_overrides", lambda **_: None)
    monkeypatch.setattr(sys, "argv", ["main.py", "--tui"])
    monkeypatch.delitem(sys.modules, "tui.app", raising=False)
    monkeypatch.setitem(sys.modules, "tui.app", None)  # forces ImportError on `from tui.app import ...`

    with pytest.raises(SystemExit) as exc:
        main.main()
    assert exc.value.code == 1




def test_cli_rejects_combined_actions(monkeypatch, capsys):
    """--once plus a query flag used to run only the query and exit 0."""
    monkeypatch.setattr(sys, "argv", ["main.py", "--once", "--domain-status", "a.example.com"])

    with pytest.raises(SystemExit) as exc:
        main.main()

    assert exc.value.code == main.EXIT_STARTUP_ERROR == 1
    assert "not allowed with argument" in capsys.readouterr().err


def test_get_domain_statuses_uses_renewal_threshold(monkeypatch):
    monkeypatch.setattr("storage.filesystem.read_cert_pem", lambda path, domain: "pem")
    monkeypatch.setattr("storage.filesystem.parse_expiry", lambda pem: _Expiry())
    monkeypatch.setattr("storage.filesystem.days_until_expiry", lambda expiry: 40)
    monkeypatch.setattr("storage.filesystem.parse_issuer", lambda pem: "ca")

    def status(threshold):
        settings = SimpleNamespace(CERT_STORE_PATH="/tmp/certs", RENEWAL_THRESHOLD_DAYS=threshold)
        return main.get_domain_statuses(["a.example.com"], settings=settings)[0]["status"]

    assert status(30) == "valid"
    assert status(45) == "expiring_soon"


@pytest.mark.parametrize("days,expected", [(29, True), (30, True), (31, False)])
def test_boundary_agrees_across_planner_scanner_status_and_expiring(monkeypatch, capsys, days, expected):
    """Every surface selects exactly what the planner renews: days <= threshold."""
    from agent.nodes.planner import _renewal_planner_deterministic
    from agent.nodes.scanner import CertificateScannerNode

    domain = "a.example.com"
    monkeypatch.setattr("storage.filesystem.read_cert_pem", lambda path, d: "pem")
    monkeypatch.setattr("storage.filesystem.parse_expiry", lambda pem: datetime(2027, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr("storage.filesystem.parse_issuer", lambda pem: "ca")
    monkeypatch.setattr("storage.filesystem.days_until_expiry", lambda expiry: days)
    settings = SimpleNamespace(
        CERT_STORE_PATH="/tmp/certs", RENEWAL_THRESHOLD_DAYS=30,
        MANAGED_DOMAINS=[domain], CA_PROVIDER="letsencrypt_staging",
    )
    monkeypatch.setattr("config.settings", settings)

    records = CertificateScannerNode().run(
        {"cert_store_path": "/tmp/certs", "managed_domains": [domain], "renewal_threshold_days": 30}
    )["cert_records"]
    status = main.get_domain_statuses([domain], settings=settings)[0]["status"]
    monkeypatch.setattr(sys, "argv", ["main.py", "--expiring"])
    main.main()

    assert (_renewal_planner_deterministic(records, {domain}, 30) == [domain]) is expected
    assert records[0]["needs_renewal"] is expected
    assert (status == "expiring_soon") is expected
    assert (domain in capsys.readouterr().out.splitlines()) is expected


class _Expiry:
    def isoformat(self) -> str:
        return "2027-01-01T00:00:00+00:00"
