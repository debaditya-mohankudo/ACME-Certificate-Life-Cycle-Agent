import importlib.util
import ssl
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed25519, rsa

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


def _signed(key, algorithm):
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "example.com")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(1)
            .not_valid_before(NOW - timedelta(days=1))
            .not_valid_after(NOW + timedelta(days=89))
            .sign(key, algorithm))
    return cert.public_bytes(serialization.Encoding.DER)


def _rows(results):
    return {label: status for status, label, _ in results}


@pytest.mark.parametrize("make_key,algorithm,key_status,signature_status", [
    (lambda: dsa.generate_private_key(1024), hashes.SHA256(), "SKIP", "PASS"),
    (ed25519.Ed25519PrivateKey.generate, None, "PASS", "PASS"),
    (lambda: rsa.generate_private_key(65537, 1024), hashes.SHA256(), "FAIL", "PASS"),
    (lambda: rsa.generate_private_key(65537, 2048), hashes.SHA224(), "PASS", "SKIP"),
    (lambda: rsa.generate_private_key(65537, 2048), hashes.SHA3_256(), "PASS", "PASS"),
])
def test_only_listed_key_and_signature_types_pass(make_key, algorithm, key_status,
                                                  signature_status):
    rows = _rows(check.check_cert(_signed(make_key(), algorithm), NOW))
    assert (rows["key"], rows["signature"]) == (key_status, signature_status)


def test_unreadable_algorithms_are_skipped():
    class Unreadable:
        signature_algorithm_oid = x509.ObjectIdentifier("1.2.3.4")

        def public_key(self):
            raise UnsupportedAlgorithm("unknown key")

        @property
        def signature_hash_algorithm(self):
            raise UnsupportedAlgorithm("unknown signature")

    assert check.check_key(Unreadable())[0] == "SKIP"
    assert check.check_signature(Unreadable())[0] == "SKIP"


def _run(monkeypatch, versions, ciphers=False, head=None, trust_error=None, port=443):
    """run() with every network call replaced. `versions` maps TLSVersion to a probe answer."""
    der = _der(10, 80)

    def handshake(ip, port, name, ctx):
        if trust_error and ctx.verify_mode == ssl.CERT_REQUIRED:
            raise trust_error
        return "TLSv1.3", "TLS_AES_256_GCM_SHA384", der

    def probe(ip, port, name, version, suites):
        return versions.get(version) if suites in ("DEFAULT", "ALL:@SECLEVEL=0") else ciphers

    def http_head(ip, port, name, tls):
        if head:
            raise head
        return 301, {"Location": "https://example.com/",
                     "Strict-Transport-Security": "max-age=31536000"}

    monkeypatch.setattr(check, "resolve_public", lambda *a: "192.0.2.1")
    monkeypatch.setattr(check, "handshake", handshake)
    monkeypatch.setattr(check, "probe", probe)
    monkeypatch.setattr(check, "probe_tls13", lambda *a: None)
    monkeypatch.setattr(check, "http_head", http_head)
    return _rows(check.run("example.com", port))


@pytest.mark.parametrize("answer,statuses", [
    (True, ("FAIL", "FAIL", "PASS", "PASS")),
    (False, ("PASS", "PASS", "PASS", "WARN")),
    (None, ("SKIP", "SKIP", "SKIP", "SKIP")),
])
def test_run_maps_protocol_probes(monkeypatch, answer, statuses):
    v = ssl.TLSVersion
    rows = _run(monkeypatch, dict.fromkeys((v.TLSv1, v.TLSv1_1, v.TLSv1_2, v.TLSv1_3), answer))
    assert tuple(rows[f"TLS 1.{n}"] for n in range(4)) == statuses


@pytest.mark.parametrize("answer,weak,no_fs", [
    (True, "FAIL", "WARN"), (None, "SKIP", "SKIP"),
])
def test_run_maps_cipher_probes(monkeypatch, answer, weak, no_fs):
    rows = _run(monkeypatch, {}, ciphers=answer)
    assert (rows["weak ciphers"], rows["no forward secrecy"]) == (weak, no_fs)


@pytest.mark.parametrize("error,status", [
    (None, "PASS"), (ssl.SSLCertVerificationError("bad chain"), "FAIL"), (OSError("reset"), "SKIP"),
])
def test_run_maps_trust(monkeypatch, error, status):
    if isinstance(error, ssl.SSLCertVerificationError):
        error.verify_message = "bad chain"
    assert _run(monkeypatch, {}, trust_error=error)["trust"] == status


@pytest.mark.parametrize("error,hsts,redirect", [
    (None, "PASS", "PASS"), (ConnectionRefusedError(), "SKIP", "PASS"),
    (TimeoutError(), "SKIP", "SKIP"),
])
def test_run_maps_http(monkeypatch, error, hsts, redirect):
    rows = _run(monkeypatch, {}, head=error)
    assert (rows["hsts"], rows["http redirect"]) == (hsts, redirect)


def test_run_checks_redirect_only_on_443(monkeypatch):
    assert "http redirect" not in _run(monkeypatch, {}, port=8443)
