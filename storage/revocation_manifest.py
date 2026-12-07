"""
Revocation manifests — the human approval that a scheduled revocation runs on.

Revocation cannot be undone, so the scheduler never chooses what to revoke. An
operator plans a manifest (an exact, sorted, de-duplicated domain list bound to
the serial number of each certificate currently on disk, a reason code and a
not-before time), reads the preview, and approves it by echoing back its digest.
The scheduler only executes manifests that are approved, due, unexpired and
still match what is on disk.

State machine (one JSON file per manifest, always written atomically):

    pending ──approve──▶ approved ──▶ executing ──▶ executed | partial | failed
                            │
                            ├──▶ stale    (a cert on disk no longer has the approved serial)
                            ├──▶ expired  (not run within MAX_AGE of not_before)
                            └──▶ invalid  (file content no longer matches its digest)

"executing" is written BEFORE any request is sent to the CA and is terminal for
the scheduler: a crash mid-run leaves the manifest there and it is never
re-run automatically. Fail toward doing nothing; the operator reads the log and
plans a new manifest.

Nothing here touches private keys or the network.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from cryptography import x509
from cryptography.hazmat.backends import default_backend

from storage import filesystem as fs
from storage.atomic import atomic_write_text

VALID_REASONS = frozenset({0, 1, 4, 5})
MANIFEST_VERSION = 1

# A manifest not executed within this long after its not_before is expired, not
# run. An approval is a decision about a moment; a scheduler that was down for a
# week should not act on it silently.
MAX_AGE = timedelta(days=7)

# Statuses a manifest can be left in. Only "approved" is ever executed.
PENDING, APPROVED, EXECUTING = "pending", "approved", "executing"
EXECUTED, PARTIAL, FAILED = "executed", "partial", "failed"
STALE, EXPIRED, INVALID = "stale", "expired", "invalid"


class ManifestError(ValueError):
    """A manifest could not be planned, approved or read."""


@dataclass(frozen=True)
class CertRef:
    domain: str
    serial: str          # lowercase hex, no prefix
    not_after: str       # ISO-8601 UTC


def cert_serial_hex(pem_text: str) -> str:
    cert = x509.load_pem_x509_certificate(pem_text.encode(), default_backend())
    return format(cert.serial_number, "x")


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_not_before(value: str) -> datetime:
    """Parse an ISO-8601 time. A naive time is rejected: 'revoke at 02:00' is
    ambiguous across machines, and this runs unattended."""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ManifestError(f"not-before {value!r} is not an ISO-8601 time") from exc
    if dt.tzinfo is None:
        raise ManifestError(f"not-before {value!r} has no timezone; use e.g. 2026-12-09T02:00:00Z")
    return dt.astimezone(timezone.utc)


def compute_digest(domains: list[str], serials: dict[str, str], reason: int, not_before: str) -> str:
    """SHA-256 over the canonical decision: what, which exact certs, why, when."""
    canonical = json.dumps(
        {
            "domains": domains,
            "serials": {d: serials[d] for d in domains},
            "reason": reason,
            "not_before": not_before,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def resolve_certs(cert_store_path: str, domains: list[str]) -> list[CertRef]:
    """Sorted, de-duplicated certs for `domains`. Raises if any has no cert on
    disk — a plan that cannot be carried out is refused now, not at 06:00."""
    unique = sorted(set(domains))
    refs: list[CertRef] = []
    missing: list[str] = []
    for domain in unique:
        pem = fs.read_cert_pem(cert_store_path, domain)
        if pem is None:
            missing.append(domain)
            continue
        refs.append(
            CertRef(domain, cert_serial_hex(pem), _utc_iso(fs.parse_expiry(pem)))
        )
    if missing:
        raise ManifestError("no certificate on disk for: " + ", ".join(missing))
    return refs


def manifest_dir(root: str) -> Path:
    return Path(root)


def _path(root: str, manifest_id: str) -> Path:
    return manifest_dir(root) / f"{manifest_id}.json"


def plan(
    root: str,
    cert_store_path: str,
    domains: list[str],
    reason: int,
    not_before: datetime,
    now: datetime,
) -> dict:
    """Build and store a pending manifest. Idempotent: the same decision yields
    the same id, and re-planning never downgrades an already-approved manifest."""
    if reason not in VALID_REASONS:
        raise ManifestError(f"invalid reason {reason}; must be one of {sorted(VALID_REASONS)}")
    if not domains:
        raise ManifestError("no domains given")
    refs = resolve_certs(cert_store_path, domains)
    ordered = [r.domain for r in refs]
    serials = {r.domain: r.serial for r in refs}
    nb = _utc_iso(not_before)
    digest = compute_digest(ordered, serials, reason, nb)
    manifest_id = digest[:16]

    existing = _path(root, manifest_id)
    if existing.exists():
        return load(root, manifest_id)

    manifest = {
        "version": MANIFEST_VERSION,
        "id": manifest_id,
        "digest": digest,
        "domains": ordered,
        "serials": serials,
        "not_after": {r.domain: r.not_after for r in refs},
        "reason": reason,
        "not_before": nb,
        "created_at": _utc_iso(now),
        "status": PENDING,
        "approved_at": None,
        "outcome": None,
    }
    save(root, manifest)
    return manifest


def approve(root: str, manifest_id: str, digest: str, now: datetime) -> dict:
    """Approve a pending manifest. The caller must supply the full digest from
    the preview: approval is 'I reviewed exactly this', not 'yes to id X'."""
    manifest = load(root, manifest_id)
    if manifest["status"] != PENDING:
        raise ManifestError(f"manifest {manifest_id} is {manifest['status']}, not pending")
    if _recompute(manifest) != manifest["digest"]:
        raise ManifestError(f"manifest {manifest_id} does not match its digest")
    if digest != manifest["digest"]:
        raise ManifestError("digest does not match the manifest; re-read the preview")
    manifest["status"] = APPROVED
    manifest["approved_at"] = _utc_iso(now)
    save(root, manifest)
    return manifest


def _recompute(manifest: dict) -> str:
    try:
        return compute_digest(
            manifest["domains"], manifest["serials"], manifest["reason"], manifest["not_before"]
        )
    except (KeyError, TypeError):
        return ""


def integrity_ok(manifest: dict) -> bool:
    return _recompute(manifest) == manifest.get("digest")


def is_expired(manifest: dict, now: datetime) -> bool:
    return now > parse_not_before(manifest["not_before"]) + MAX_AGE


def is_due(manifest: dict, now: datetime) -> bool:
    return now >= parse_not_before(manifest["not_before"])


def serial_mismatches(manifest: dict, cert_store_path: str) -> list[str]:
    """Domains whose cert on disk is not the one that was approved."""
    bad: list[str] = []
    for domain in manifest["domains"]:
        pem = fs.read_cert_pem(cert_store_path, domain)
        if pem is None or cert_serial_hex(pem) != manifest["serials"].get(domain):
            bad.append(domain)
    return bad


def save(root: str, manifest: dict) -> None:
    atomic_write_text(
        _path(root, manifest["id"]),
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
    )


def load(root: str, manifest_id: str) -> dict:
    path = _path(root, manifest_id)
    if not path.is_file():
        raise ManifestError(f"no manifest {manifest_id} in {root}")
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ManifestError(f"manifest {manifest_id} is not valid JSON") from exc


def list_manifests(root: str) -> list[dict]:
    """All readable manifests, ordered by (not_before, id) so execution order is
    the same on every run. An unreadable file is skipped with a warning by the
    caller's log, never silently executed."""
    out: list[dict] = []
    base = manifest_dir(root)
    if not base.is_dir():
        return out
    for path in sorted(base.glob("*.json")):
        try:
            out.append(json.loads(path.read_text()))
        except (json.JSONDecodeError, OSError):
            from logger import logger
            logger.error("Skipping unreadable revocation manifest %s", path)
    out.sort(key=lambda m: (m.get("not_before", ""), m.get("id", "")))
    return out


def find_unambiguous(root: str, prefix: Optional[str]) -> str:
    """Resolve an id prefix to a full id; ambiguity is an error, not a guess."""
    matches = [m["id"] for m in list_manifests(root) if prefix and m.get("id", "").startswith(prefix)]
    if len(matches) != 1:
        raise ManifestError(f"{len(matches)} manifests match {prefix!r}")
    return matches[0]
