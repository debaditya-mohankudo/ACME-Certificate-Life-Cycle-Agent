import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

_PATH = Path(__file__).parent.parent / ".claude/skills/tls-hygiene/check.py"
_SPEC = importlib.util.spec_from_file_location("tls_hygiene", _PATH)
check = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check)

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _der(days_used, days_left):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "example.com")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(1)
            .not_valid_before(NOW - timedelta(days=days_used))
            .not_valid_after(NOW + timedelta(days=days_left))
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.DER)


@pytest.mark.parametrize("used,left,status", [
    (10, 80, "PASS"), (70, 20, "WARN"), (85, 5, "FAIL"), (91, -1, "FAIL"), (1, 5, "PASS"),
])
def test_expiry_is_relative_to_lifetime(used, left, status):
    assert check.check_cert(_der(used, left), NOW)[0][0] == status


@pytest.mark.parametrize("header,status", [
    (None, "WARN"), ("max-age=300", "WARN"), ("max-age=31536000; includeSubDomains", "PASS"),
])
def test_hsts(header, status):
    assert check.check_hsts(header)[0] == status


@pytest.mark.parametrize("name", ["localhost", "10.0.0.1", "https://example.com", "-a.com"])
def test_rejects_non_fqdn(name):
    with pytest.raises(ValueError):
        check.resolve_public(name, 443)


def test_rejects_name_resolving_to_private_address(monkeypatch):
    monkeypatch.setattr(check.socket, "getaddrinfo",
                        lambda *a, **k: [(0, 0, 0, "", ("127.0.0.1", 443))])
    with pytest.raises(ValueError):
        check.resolve_public("internal.example.com", 443)


@pytest.mark.parametrize("output,expected", [
    ("New, TLSv1.3, Cipher is TLS_AES_256_GCM_SHA384\n", True),
    ("error:ssl/tls alert handshake failure:SSL alert number 40\nNew, (NONE), Cipher is (NONE)\n", False),
    ("Call to SSL_CONF_cmd(-groups, MLKEM1024) failed\n", None),
    ("connect:errno=61\n", None),
])
def test_group_probe_parsing(output, expected):
    assert check.parse_group_probe(output) is expected


@pytest.mark.parametrize("answers,status", [
    ((True, False, False), "PASS"), ((False, False, False), "WARN"), ((False, None, False), "SKIP"),
])
def test_untested_group_is_never_reported_as_missing(monkeypatch, answers, status):
    replies = iter(answers + (False, True))
    monkeypatch.setattr(check, "probe_tls13", lambda *a: next(replies))
    assert check.check_post_quantum("192.0.2.1", 443, "example.com")[0][0] == status


def test_weak_families_the_library_cannot_offer_are_named():
    assert check.untestable_families(["NULL-SHA256", "AECDH-AES128-SHA"]) == ["3DES", "RC4"]
