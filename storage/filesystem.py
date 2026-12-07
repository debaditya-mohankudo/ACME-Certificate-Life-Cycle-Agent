"""
PEM filesystem storage for certificate lifecycle management.

Directory layout:
  ./certs/<domain>              — relative symlink to .versions/<domain>/<n>
  ./certs/.versions/<domain>/<n>/
      cert.pem        — Leaf certificate
      chain.pem       — Intermediate CA chain
      fullchain.pem   — cert + chain (nginx uses this)
      privkey.pem     — Private key (mode 0o600)
      metadata.json   — Issued/expires/order metadata
  ./certs/.staging/<domain>/    — the renewal in progress; never served

Web servers read ./certs/<domain>/fullchain.pem and ./certs/<domain>/privkey.pem
through the symlink. A renewal builds the complete new set in staging, renames
staging to a new version directory, and then replaces the symlink with one
os.replace — so a reader, or a run that dies at any point, sees the old
key+cert pair or the new one, never a blend (task:fc923093).

Each file is written atomically: temp file + fsync + atomic rename.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from cryptography import x509
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import NameOID

from logger import logger
from storage.atomic import atomic_write_text

STAGING_DIR = ".staging"
VERSIONS_DIR = ".versions"
LEGACY_VERSION = "legacy"

# ─── Public helpers ────────────────────────────────────────────────────────────


def sanitize_domain_for_path(domain: str) -> str:
    """
    Sanitize a domain name for use as a filesystem directory name.
    
    Transformations:
      - Wildcards: "*.example.com" → "wildcard.example.com"
      - Path separators: Remove "/" and "\\" to prevent directory traversal
    
    Args:
        domain: Raw domain name (may contain wildcards or unsafe characters)
    
    Returns:
        Filesystem-safe directory name

    Raises:
        ValueError: the name is empty or starts with a dot once separators are
            removed. Such a name is refused, never rewritten: "." and ".." leave
            the store, and ".staging" / ".versions" are the store's own.
    
    Examples:
        >>> sanitize_domain_for_path("*.example.com")
        'wildcard.example.com'
        >>> sanitize_domain_for_path("example.com")
        'example.com'
    """
    safe = domain.replace("*.", "wildcard.").replace("/", "").replace("\\", "")
    if not safe or safe.startswith("."):
        raise ValueError(f"invalid domain name {domain!r}: empty or starts with a dot")
    return safe


def cert_dir(cert_store_path: str, domain: str) -> Path:
    """
    Return the live path for a domain's certificate files.

    Pure: it creates nothing. The live path is a symlink that only
    publish_staged_version creates; a real directory planted here would have
    to be migrated out of the way at the next renewal.
    """
    return Path(cert_store_path) / sanitize_domain_for_path(domain)


def staging_dir(cert_store_path: str, domain: str) -> Path:
    """
    Return the staging directory for a domain's in-progress renewal.

    csr_generator writes the new private key here; storage_manager adds the
    certificate files and publishes the whole directory. Nothing serves from it.
    """
    return Path(cert_store_path) / STAGING_DIR / sanitize_domain_for_path(domain)


def staged_key_path(cert_store_path: str, domain: str) -> Path:
    """Return where csr_generator stages the new private key."""
    return staging_dir(cert_store_path, domain) / "privkey.pem"


def write_staged_key(cert_store_path: str, domain: str, key_pem: str) -> Path:
    """
    Start a fresh staging directory holding only the new private key (0o600).

    Any leftover staging content from an earlier failed attempt is removed
    first, so a staging directory never mixes files from two attempts.
    """
    d = staging_dir(cert_store_path, domain)
    if d.exists():
        shutil.rmtree(d)
    key_path = d / "privkey.pem"
    _write(key_path, key_pem)
    os.chmod(key_path, stat.S_IRUSR | stat.S_IWUSR)  # 0o600 (mkstemp already is; kept explicit)
    return key_path


def read_cert_pem(cert_store_path: str, domain: str) -> Optional[str]:
    """Return the PEM text of the live leaf cert, or None if not found."""
    path = cert_dir(cert_store_path, domain) / "cert.pem"
    if path.exists():
        return path.read_text()
    return None


def parse_expiry(pem_text: str) -> datetime:
    """Parse the notAfter field from a PEM certificate and return a UTC datetime."""
    cert = x509.load_pem_x509_certificate(pem_text.encode(), default_backend())
    # cryptography >= 42 exposes .not_valid_after_utc (timezone-aware)
    try:
        return cert.not_valid_after_utc
    except AttributeError:
        # Older cryptography: naive datetime — attach UTC
        return cert.not_valid_after.replace(tzinfo=timezone.utc)


def parse_issuer(pem_text: str) -> str:
    """Parse the issuer CommonName from a PEM certificate for display
    purposes (e.g. "R11", "Pebble Intermediate CA"). Falls back to the full
    RFC 4514 issuer string when the issuer has no CN attribute."""
    cert = x509.load_pem_x509_certificate(pem_text.encode(), default_backend())
    cn_attrs = cert.issuer.get_attributes_for_oid(NameOID.COMMON_NAME)
    if cn_attrs:
        return str(cn_attrs[0].value)
    return cert.issuer.rfc4514_string()


def days_until_expiry(expiry: datetime) -> int:
    """Return integer days until expiry (negative if already expired)."""
    now = datetime.now(tz=timezone.utc)
    return (expiry - now).days


def write_cert_files(
    cert_store_path: str,
    domain: str,
    cert_pem: str,
    chain_pem: str,
    acme_order_url: str = "",
    ca_provider: str = "",
) -> dict:
    """
    Publish a renewed certificate together with its staged private key.

    Writes cert.pem, chain.pem, fullchain.pem and metadata.json into the
    staging directory beside the privkey.pem csr_generator put there, checks
    that the leaf certifies that key, and then publishes the directory as the
    new live version (publish_staged_version).

    Raises FileNotFoundError when no key is staged and ValueError when the
    leaf's public key is not the staged key's; in both cases the live
    certificate and key are untouched.

    Returns a metadata dict with issued_at, expires_at, acme_order_url, ca_provider.
    """
    d = staging_dir(cert_store_path, domain)
    key_path = d / "privkey.pem"
    if not key_path.exists():
        raise FileNotFoundError(f"no staged privkey.pem for {domain}")
    if not _cert_matches_key(cert_pem, key_path.read_bytes()):
        raise ValueError(f"certificate public key does not match the staged private key for {domain}")

    _write(d / "cert.pem", cert_pem)
    _write(d / "chain.pem", chain_pem)
    _write(d / "fullchain.pem", cert_pem + chain_pem)

    expiry = parse_expiry(cert_pem)
    metadata = {
        "issued_at": datetime.now(tz=timezone.utc).isoformat(),
        "expires_at": expiry.isoformat(),
        "acme_order_url": acme_order_url,
        "renewed_by": "acme-cert-agent",
        "ca_provider": ca_provider,
    }
    _write(d / "metadata.json", json.dumps(metadata, indent=2))

    publish_staged_version(cert_store_path, domain)
    return metadata


def publish_staged_version(cert_store_path: str, domain: str) -> Path:
    """
    Make the staging directory the live version, in one atomic step.

      1. rename .staging/<d> -> .versions/<d>/<n>   (n = 1 + highest integer version)
      2. if certs/<d> is a real directory (layout before task:fc923093),
         rename it to .versions/<d>/legacy
      3. os.replace a fresh relative symlink onto certs/<d>
      4. prune versions other than the new one and the one previously live

    Step 3 is the only moment a reader's view changes, and it is atomic. A
    failure before it leaves the old version live; if step 3 itself raises
    after step 2, the legacy directory is renamed back. The one window not
    closed is a hard crash between steps 2 and 3, once per domain: certs/<d>
    is then missing until the next renewal publishes.

    Returns the new version directory.
    """
    store = Path(cert_store_path)
    safe = sanitize_domain_for_path(domain)
    live = store / safe
    stage = staging_dir(cert_store_path, domain)
    versions = store / VERSIONS_DIR / safe
    versions.mkdir(parents=True, exist_ok=True)

    _fsync_dir(stage)
    version = versions / str(_next_version(versions))
    os.rename(stage, version)
    _fsync_dir(versions)

    previous = Path(os.readlink(live)).name if live.is_symlink() else None

    legacy: Optional[Path] = None
    if live.exists() and not live.is_symlink():
        legacy = versions / LEGACY_VERSION
        if legacy.exists():
            raise FileExistsError(f"{legacy} already exists; refusing to migrate {live} over it")
        os.rename(live, legacy)
        previous = LEGACY_VERSION

    tmp_link = store / f".{safe}.link.tmp"
    try:
        if tmp_link.is_symlink() or tmp_link.exists():
            tmp_link.unlink()
        os.symlink(os.path.join(VERSIONS_DIR, safe, version.name), tmp_link)
        os.replace(tmp_link, live)
    except BaseException:
        if tmp_link.is_symlink():
            tmp_link.unlink()
        if legacy is not None and not live.exists() and not live.is_symlink():
            os.rename(legacy, live)
        raise
    _fsync_dir(store)

    _prune_versions(versions, keep={version.name, previous})
    return version


def detect_ca_for_domain(cert_store_path: str, domain: str, pem_text: str) -> Optional[str]:
    """
    Return the CA provider string for the given domain and PEM certificate text.

    Strategy (in order):
      1. Read `ca_provider` from metadata.json in cert_store_path/<domain>/ if present
         (written by storage_manager).
      2. If not set in metadata, fall back to X.509 issuer inspection of the provided
         `pem_text` via acme.ca_detection.detect_ca_from_cert().

    Returns:
        The CA provider string from metadata.json, or the provider (or default provider,
        e.g. "digicert") inferred by detect_ca_from_cert(pem_text). May be None if the
        CA cannot be determined at all.
    """
    meta = read_metadata(cert_store_path, domain)
    if meta and meta.get("ca_provider"):
        return meta["ca_provider"]

    from acme.ca_detection import detect_ca_from_cert  # avoid circular import at module level
    return detect_ca_from_cert(pem_text)


def read_metadata(cert_store_path: str, domain: str) -> Optional[dict]:
    """Return the stored metadata dict for a domain, or None."""
    path = cert_dir(cert_store_path, domain) / "metadata.json"
    if path.exists():
        return json.loads(path.read_text())
    return None


# ─── Internal ──────────────────────────────────────────────────────────────────


def _next_version(versions: Path) -> int:
    numbers = [int(p.name) for p in versions.iterdir() if p.name.isdigit()]
    return max(numbers, default=0) + 1


def _prune_versions(versions: Path, keep: set) -> None:
    """Remove superseded versions (and their private keys). Never fails the renewal."""
    for p in sorted(versions.iterdir()):
        if p.name in keep:
            continue
        try:
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p)
            else:
                p.unlink()
        except OSError as exc:
            logger.warning("could not prune old certificate version %s: %s", p, exc)


def _cert_matches_key(cert_pem: str, key_pem: bytes) -> bool:
    cert = x509.load_pem_x509_certificate(cert_pem.encode(), default_backend())
    key = serialization.load_pem_private_key(key_pem, password=None)
    spki = serialization.PublicFormat.SubjectPublicKeyInfo
    der = serialization.Encoding.DER
    return cert.public_key().public_bytes(der, spki) == key.public_key().public_bytes(der, spki)


def _fsync_dir(path: Path) -> None:
    """fsync a directory so a rename inside it is durable."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path: Path, content: str) -> None:
    """Atomically write text with fsync to prevent corruption."""
    atomic_write_text(path, content)
