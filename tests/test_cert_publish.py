"""
Contract tests for publishing a renewed certificate (task:fc923093).

The promise: the live certs/<domain>/privkey.pem and cert.pem change together
or not at all. csr_generator stages the key under certs/.staging/<domain>/;
write_cert_files adds the certificate files there and publishes the whole set
with one atomic symlink swap. Every failure before the swap leaves the live
pair byte-for-byte as it was.

Real keys, real certificates, real filesystem — nothing here is mocked except
the single syscall a test makes fail.
"""
from __future__ import annotations

import datetime
import os
import stat
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from storage import filesystem as fs

DOMAIN = "example.com"


def _key_pem() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _cert_for(key_pem: str, cn: str = DOMAIN) -> str:
    key = serialization.load_pem_private_key(key_pem.encode(), password=None)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = datetime.datetime.now(tz=datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=90))
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM).decode()


def _stage_and_publish(store: Path, domain: str = DOMAIN) -> tuple[str, str]:
    key = _key_pem()
    cert = _cert_for(key)
    fs.write_staged_key(str(store), domain, key)
    fs.write_cert_files(str(store), domain, cert_pem=cert, chain_pem="")
    return key, cert


def _seed_legacy_pair(store: Path, domain: str = DOMAIN) -> tuple[str, str]:
    """A pre-fc923093 install: certs/<domain>/ is a real directory."""
    key = _key_pem()
    cert = _cert_for(key)
    d = store / domain
    d.mkdir(parents=True)
    (d / "privkey.pem").write_text(key)
    (d / "cert.pem").write_text(cert)
    (d / "fullchain.pem").write_text(cert)
    return key, cert


def _live(store: Path, domain: str = DOMAIN) -> tuple[str, str]:
    d = store / domain
    return (d / "privkey.pem").read_text(), (d / "cert.pem").read_text()


def _versions(store: Path, domain: str = DOMAIN) -> list[str]:
    return sorted(p.name for p in (store / ".versions" / domain).iterdir())


# ─── Success ─────────────────────────────────────────────────────────────────


def test_first_publish_makes_live_path_a_relative_symlink(tmp_path):
    key, cert = _stage_and_publish(tmp_path)

    live = tmp_path / DOMAIN
    assert live.is_symlink()
    assert os.readlink(live) == os.path.join(".versions", DOMAIN, "1")
    assert _live(tmp_path) == (key, cert)
    assert (live / "fullchain.pem").read_text() == cert
    assert stat.S_IMODE((live / "privkey.pem").stat().st_mode) == 0o600
    assert not (tmp_path / ".staging" / DOMAIN).exists(), "staging is consumed by the publish"
    assert fs.read_cert_pem(str(tmp_path), DOMAIN) == cert
    assert fs.read_metadata(str(tmp_path), DOMAIN)["expires_at"]


def test_renewals_keep_only_the_live_and_previous_version(tmp_path):
    _stage_and_publish(tmp_path)
    _stage_and_publish(tmp_path)
    assert _versions(tmp_path) == ["1", "2"]

    key3, cert3 = _stage_and_publish(tmp_path)

    assert _versions(tmp_path) == ["2", "3"], "version 1 and its private key are pruned"
    assert _live(tmp_path) == (key3, cert3)


def test_prune_failure_does_not_fail_the_renewal(tmp_path, monkeypatch):
    _stage_and_publish(tmp_path)
    _stage_and_publish(tmp_path)

    def refuse(_p):
        raise OSError("busy")

    monkeypatch.setattr(fs.shutil, "rmtree", refuse)
    key3, cert3 = _stage_and_publish(tmp_path)

    assert _live(tmp_path) == (key3, cert3)
    assert _versions(tmp_path) == ["1", "2", "3"]


def test_legacy_real_directory_is_migrated_on_first_publish(tmp_path):
    old = _seed_legacy_pair(tmp_path)

    new = _stage_and_publish(tmp_path)

    assert (tmp_path / DOMAIN).is_symlink()
    assert _live(tmp_path) == new
    legacy = tmp_path / ".versions" / DOMAIN / "legacy"
    assert ((legacy / "privkey.pem").read_text(), (legacy / "cert.pem").read_text()) == old


def test_empty_legacy_directory_from_old_scanner_is_migrated(tmp_path):
    (tmp_path / DOMAIN).mkdir()  # the old cert_dir() created one per managed domain

    new = _stage_and_publish(tmp_path)

    assert (tmp_path / DOMAIN).is_symlink()
    assert _live(tmp_path) == new


def test_cert_dir_creates_nothing(tmp_path):
    fs.cert_dir(str(tmp_path), DOMAIN)
    assert fs.read_cert_pem(str(tmp_path), DOMAIN) is None
    assert fs.read_metadata(str(tmp_path), DOMAIN) is None
    assert not (tmp_path / DOMAIN).exists()


# ─── Failure leaves the live pair untouched ─────────────────────────────────


@pytest.fixture(params=["legacy-dir", "symlinked"])
def live_pair(request, tmp_path):
    """A live key+cert pair in either layout; returns its bytes."""
    if request.param == "legacy-dir":
        return _seed_legacy_pair(tmp_path)
    return _stage_and_publish(tmp_path)


def test_mismatched_cert_is_refused_and_nothing_is_published(tmp_path, live_pair):
    fs.write_staged_key(str(tmp_path), DOMAIN, _key_pem())
    other_cert = _cert_for(_key_pem())

    with pytest.raises(ValueError, match="does not match"):
        fs.write_cert_files(str(tmp_path), DOMAIN, cert_pem=other_cert, chain_pem="")

    assert _live(tmp_path) == live_pair


def test_missing_staged_key_is_refused(tmp_path, live_pair):
    with pytest.raises(FileNotFoundError):
        fs.write_cert_files(str(tmp_path), DOMAIN, cert_pem=live_pair[1], chain_pem="")

    assert _live(tmp_path) == live_pair


def test_write_failure_in_staging_leaves_live_pair(tmp_path, live_pair, monkeypatch):
    key = _key_pem()
    fs.write_staged_key(str(tmp_path), DOMAIN, key)
    real_write = fs._write

    def failing_write(path, content):
        if path.name == "fullchain.pem":
            raise OSError("disk full")
        real_write(path, content)

    monkeypatch.setattr(fs, "_write", failing_write)
    with pytest.raises(OSError, match="disk full"):
        fs.write_cert_files(str(tmp_path), DOMAIN, cert_pem=_cert_for(key), chain_pem="")

    assert _live(tmp_path) == live_pair


def test_failed_symlink_swap_leaves_live_pair(tmp_path, live_pair, monkeypatch):
    """
    Grooming risk d85b1dc5: the swap step fails after a legacy directory was
    moved aside. The legacy directory must be moved back, so certs/<domain>
    still resolves to the old pair. (A hard crash between the two renames is
    the one window not closed; see publish_staged_version.)
    """
    key = _key_pem()
    fs.write_staged_key(str(tmp_path), DOMAIN, key)
    real_replace = os.replace

    def failing_replace(src, dst):
        if Path(dst) == tmp_path / DOMAIN:
            raise OSError("swap failed")
        real_replace(src, dst)

    monkeypatch.setattr(fs.os, "replace", failing_replace)
    with pytest.raises(OSError, match="swap failed"):
        fs.write_cert_files(str(tmp_path), DOMAIN, cert_pem=_cert_for(key), chain_pem="")

    assert _live(tmp_path) == live_pair
    assert not (tmp_path / f".{DOMAIN}.link.tmp").exists()
