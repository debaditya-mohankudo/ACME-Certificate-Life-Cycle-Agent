"""A domain name must never resolve outside its own directory in the store."""
import sys

import pytest
from pydantic import ValidationError

import config
import main
from storage import filesystem as fs

BAD = ["", ".", "..", ".staging", ".versions", "../etc", "/", "./.."]


@pytest.mark.parametrize("domain", BAD)
def test_no_path_is_built(domain, tmp_path):
    for build in (fs.cert_dir, fs.staging_dir):
        with pytest.raises(ValueError, match="invalid domain name"):
            build(str(tmp_path), domain)


def test_wildcard_and_plain_names_still_pass():
    assert fs.sanitize_domain_for_path("*.example.com") == "wildcard.example.com"
    assert fs.sanitize_domain_for_path("example.com") == "example.com"


def test_managed_domains_rejected_at_startup():
    with pytest.raises(ValidationError, match="invalid domain name"):
        config.Settings(MANAGED_DOMAINS="ok.example.com,..")


@pytest.mark.parametrize(
    "flag", ["--domains", "--domain-status", "--revoke-cert", "--plan-revocation", "--generate-test-cert"]
)
def test_cli_rejects_before_acting(flag, monkeypatch, capsys):
    def acted(*args, **kwargs):
        raise AssertionError("acted on a rejected domain list")

    for name in ("run_once", "run_revocation", "plan_revocation", "get_domain_statuses", "generate_test_cert"):
        monkeypatch.setattr(main, name, acted)
    names = [".."] if flag == "--generate-test-cert" else ["ok.example.com", ".."]
    extra = ["--once"] if flag == "--domains" else []
    monkeypatch.setattr(sys, "argv", ["main.py", *extra, flag, *names])

    with pytest.raises(SystemExit) as exc:
        main.main()

    assert exc.value.code == main.EXIT_STARTUP_ERROR
    assert "invalid domain name" in capsys.readouterr().err
