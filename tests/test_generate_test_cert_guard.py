"""--generate-test-cert never replaces a key or certificate it did not generate."""
from __future__ import annotations

import datetime

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from scripts.generate_test_cert import generate_self_signed_cert


def _pair(org: str) -> tuple[bytes, bytes]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, org)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return cert.public_bytes(serialization.Encoding.PEM), key_pem


def _snapshot(path):
    return {p.name: p.read_bytes() for p in path.iterdir()}


OTHER_CERT, OTHER_KEY = _pair("Real Org")
TEST_CERT, _ = _pair("Test Org")


@pytest.mark.parametrize(
    "files",
    [
        {"cert.pem": OTHER_CERT, "privkey.pem": OTHER_KEY},
        {"privkey.pem": OTHER_KEY},
        {"cert.pem": TEST_CERT, "privkey.pem": OTHER_KEY},
        {"cert.pem": b"garbage"},
        {"fullchain.pem": OTHER_CERT},
    ],
    ids=["other-self-signed", "key-only", "mismatched-key", "unreadable", "chain"],
)
def test_foreign_material_is_refused_and_untouched(tmp_path, files):
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)

    with pytest.raises(FileExistsError):
        generate_self_signed_cert("example.com", 30, output_dir=tmp_path)

    assert _snapshot(tmp_path) == files


@pytest.mark.parametrize("days", [30, -5])
def test_own_test_certificate_is_replaced(tmp_path, days):
    generate_self_signed_cert("example.com", days, output_dir=tmp_path)
    first = _snapshot(tmp_path)

    generate_self_signed_cert("example.com", 30, output_dir=tmp_path)

    assert _snapshot(tmp_path)["privkey.pem"] != first["privkey.pem"]
