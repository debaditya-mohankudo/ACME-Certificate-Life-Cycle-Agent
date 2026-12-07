"""
ACME Renewal Information (ARI, RFC 9773) — pure, offline helpers.

Nothing here touches the network or the clock; the HTTP fetch lives on
AcmeClient.get_renewal_info and the clock is injected by the fetcher node.

Deviation from the RFC, argued in doc/design/DESIGN_PRINCIPLES.md: §4.2 has
the client pick a *random* instant in suggestedWindow. This agent picks a
fixed, stable point derived from the certificate ID, so the same inputs always
produce the same action.
"""
from __future__ import annotations

import base64
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from cryptography import x509
from cryptography.hazmat.backends import default_backend


class AriError(ValueError):
    """The certificate or the CA's answer cannot be used for ARI."""


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def certificate_id(pem_text: str) -> str:
    """
    RFC 9773 §4.1 certificate identifier:
    base64url(AKI keyIdentifier) + "." + base64url(serial as DER INTEGER content).

    Both parts are unpadded. The serial is the DER *content octets* of the
    INTEGER: minimal two's complement, so a serial whose top bit is set carries
    a leading 0x00 byte. Raises AriError when the cert has no usable AKI
    keyIdentifier (the caller then simply has no ARI for that cert).
    """
    try:
        cert = x509.load_pem_x509_certificate(pem_text.encode(), default_backend())
    except Exception as exc:  # unparseable PEM
        raise AriError(f"cannot parse certificate: {exc}") from exc

    try:
        aki = cert.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value
    except x509.ExtensionNotFound as exc:
        raise AriError("certificate has no Authority Key Identifier") from exc
    if not aki.key_identifier:
        raise AriError("Authority Key Identifier has no keyIdentifier")

    serial = cert.serial_number
    if serial <= 0:
        raise AriError("certificate serial is not a positive integer")
    # bit_length()//8 + 1 bytes always leaves room for the sign bit, which
    # yields the minimal DER content for a positive integer.
    serial_der = serial.to_bytes(serial.bit_length() // 8 + 1, "big")

    return f"{_b64url(aki.key_identifier)}.{_b64url(serial_der)}"


def parse_suggested_window(body: Any) -> tuple[datetime, datetime]:
    """
    Extract (start, end) as timezone-aware UTC datetimes from a renewalInfo
    body. Raises AriError for anything malformed, including end <= start.
    """
    if not isinstance(body, dict):
        raise AriError("renewalInfo body is not an object")
    window = body.get("suggestedWindow")
    if not isinstance(window, dict):
        raise AriError("renewalInfo has no suggestedWindow")
    try:
        start = _parse_rfc3339(window["start"])
        end = _parse_rfc3339(window["end"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AriError(f"suggestedWindow is malformed: {exc}") from exc
    if end <= start:
        raise AriError("suggestedWindow end is not after start")
    return start, end


def _parse_rfc3339(value: Any) -> datetime:
    if not isinstance(value, str):
        raise TypeError("timestamp is not a string")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp has no UTC offset")
    return parsed.astimezone(timezone.utc)


def selection_point(start: datetime, end: datetime, cert_id: str) -> datetime:
    """
    Deterministic instant inside [start, end]: start plus a SHA-256-derived
    whole-second offset of the certificate ID. No RNG, no clock. Different
    certs spread across the window; one cert always gets the same point.
    """
    span = int((end - start).total_seconds())
    digest = hashlib.sha256(cert_id.encode("ascii")).digest()
    offset = int.from_bytes(digest[:8], "big") % (span + 1)
    return start + timedelta(seconds=offset)


def is_selected(now: datetime, point: Optional[datetime]) -> bool:
    return point is not None and now >= point
