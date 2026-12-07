#!/usr/bin/env python3
"""Read-only TLS hygiene check for one public server name.

Every verdict comes from a fixed rule in this file. A probe that could not be
carried out is SKIP, never PASS. INFO rows are facts that carry no verdict.

Exit: 0 no FAIL, 1 at least one FAIL, 2 target refused or unreachable.
"""
import argparse
import http.client
import ipaddress
import re
import shutil
import socket
import ssl
import subprocess
import sys
import warnings
from datetime import datetime, timezone

import certifi
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric import ec, ed448, ed25519, rsa

TIMEOUT = 10
HSTS_MIN_AGE = 15552000  # 180 days
STRONG_HASHES = {f"{family}{bits}" for family in ("sha", "sha3-") for bits in (256, 384, 512)}
WORDS = {True: "accepted", False: "refused", None: "could not test"}
NAME_RE = re.compile(
    r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]$"
)


def resolve_public(name, port):
    """Return one address for name. Refuse if any address is not globally routable."""
    if not NAME_RE.match(name):
        raise ValueError(f"not a fully qualified domain name: {name!r}")
    addrs = sorted({i[4][0] for i in socket.getaddrinfo(name, port, type=socket.SOCK_STREAM)})
    private = [a for a in addrs if not ipaddress.ip_address(a).is_global]
    if private:
        raise ValueError(f"{name} resolves to non-public address(es): {', '.join(private)}")
    # IPv4 first: many networks have no IPv6 route.
    return sorted(addrs, key=lambda a: (":" in a, a))[0]


def handshake(ip, port, name, ctx):
    with socket.create_connection((ip, port), timeout=TIMEOUT) as sock:
        with ctx.wrap_socket(sock, server_hostname=name) as tls:
            return tls.version(), tls.cipher()[0], tls.getpeercert(binary_form=True)


def unverified_context():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    # Permissive on purpose: the worst servers must still be assessed.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        ctx.set_ciphers("ALL:@SECLEVEL=0")
        ctx.minimum_version = ssl.TLSVersion.TLSv1
    return ctx


def probe(ip, port, name, version, ciphers):
    """True = server accepted, False = server refused, None = could not test."""
    ctx = unverified_context()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            ctx.set_ciphers(ciphers)
            ctx.minimum_version = ctx.maximum_version = version
        handshake(ip, port, name, ctx)
        return True
    except ssl.SSLError as exc:
        local = ("NO_PROTOCOLS_AVAILABLE", "NO_CIPHERS_AVAILABLE", "No cipher can be selected")
        return None if any(m in str(exc) for m in local) else False
    except ConnectionResetError:
        return False
    except (OSError, ValueError):
        return None


def parse_group_probe(output):
    """Read `openssl s_client` output: True accepted, False refused, None unknown."""
    if re.search(r"^New, TLSv1\.3, Cipher is ", output, re.M):
        return True
    return False if re.search(r"alert (handshake failure|illegal parameter)|alert number (40|47)\b",
                              output) else None


def probe_tls13(ip, port, name, option, value):
    """Offer exactly one TLS 1.3 group or suite. Python's ssl cannot pin groups."""
    openssl = shutil.which("openssl")
    if not openssl:
        return None
    target = f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"
    try:
        done = subprocess.run(
            [openssl, "s_client", "-connect", target, "-servername", name, "-tls1_3",
             option, value],
            input="", capture_output=True, text=True, errors="replace", timeout=TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_group_probe(done.stdout + done.stderr)


def check_post_quantum(ip, port, name):
    hybrid = {g: probe_tls13(ip, port, name, "-groups", g)
              for g in ("X25519MLKEM768", "SecP256r1MLKEM768", "SecP384r1MLKEM1024")}
    if any(hybrid.values()):
        status = "PASS"
    else:
        status = "SKIP" if None in hybrid.values() else "WARN"
    out = [(status, "pq key exchange",
            ", ".join(f"{g} {WORDS[ok]}" for g, ok in hybrid.items()))]
    # CNSA 2.0 binds US National Security Systems, not public sites: no verdict.
    for label, option, value in (("cnsa2 ML-KEM-1024", "-groups", "MLKEM1024"),
                                 ("cnsa2 AES-256", "-ciphersuites", "TLS_AES_256_GCM_SHA384")):
        out.append(("INFO", label, f"{value} {WORDS[probe_tls13(ip, port, name, option, value)]}"))
    return out


def untestable_families(suite_names):
    """Weak families for which the local OpenSSL has no suite to offer."""
    markers = {"3DES": "DES-CBC3", "RC4": "RC4", "NULL": "NULL"}
    return [f for f, m in markers.items() if not any(m in n for n in suite_names)]


def check_key(cert):
    """PASS only for a key type with a rule here; anything else is SKIP."""
    try:
        key = cert.public_key()
    except (UnsupportedAlgorithm, ValueError) as exc:
        return ("SKIP", "key", f"not assessed: {exc}")
    if isinstance(key, rsa.RSAPublicKey):
        return ("PASS" if key.key_size >= 2048 else "FAIL", "key", f"RSA {key.key_size}")
    if isinstance(key, ec.EllipticCurvePublicKey):
        return ("PASS" if key.key_size >= 256 else "FAIL", "key", f"EC {key.curve.name}")
    if isinstance(key, (ed25519.Ed25519PublicKey, ed448.Ed448PublicKey)):
        return ("PASS", "key", type(key).__name__)
    return ("SKIP", "key", f"not assessed: {type(key).__name__}")


def check_signature(cert):
    """FAIL for MD5/SHA-1, PASS for the listed algorithms, otherwise SKIP."""
    oid = cert.signature_algorithm_oid
    try:
        algo = cert.signature_hash_algorithm
    except UnsupportedAlgorithm:
        return ("SKIP", "signature", f"not assessed: OID {oid.dotted_string}")
    if algo is None:
        known = oid in (x509.SignatureAlgorithmOID.ED25519, x509.SignatureAlgorithmOID.ED448)
        name = "intrinsic" if known else f"OID {oid.dotted_string}"
    else:
        name, known = algo.name, algo.name in STRONG_HASHES
    if name in ("md5", "sha1"):
        return ("FAIL", "signature", name)
    return ("PASS", "signature", name) if known else ("SKIP", "signature", f"not assessed: {name}")


def check_cert(der, now):
    cert = x509.load_der_x509_certificate(der)
    start, end = cert.not_valid_before_utc, cert.not_valid_after_utc
    left = end - now
    fraction = left / (end - start)
    # Relative to lifetime, so short-lived certificates are not flagged forever.
    if now < start or fraction <= 0.10:
        status = "FAIL"
    else:
        status = "WARN" if fraction <= 1 / 3 else "PASS"
    out = [(status, "expiry", f"{left.days} days left (notAfter {end:%Y-%m-%d}, "
                              f"lifetime {(end - start).days} days)")]

    out += [check_key(cert), check_signature(cert)]
    out.append(("INFO", "issuer", cert.issuer.rfc4514_string()))
    return out


def check_hsts(header):
    if header is None:
        return ("WARN", "hsts", "no Strict-Transport-Security header")
    match = re.search(r"max-age\s*=\s*\"?(\d+)", header, re.I)
    age = int(match.group(1)) if match else 0
    return ("PASS" if age >= HSTS_MIN_AGE else "WARN", "hsts", header)


def http_head(ip, port, name, tls):
    sock = socket.create_connection((ip, port), timeout=TIMEOUT)
    try:
        if tls:
            sock = unverified_context().wrap_socket(sock, server_hostname=name)
        host = name if port in (80, 443) else f"{name}:{port}"
        sock.sendall(f"HEAD / HTTP/1.1\r\nHost: {host}\r\nUser-Agent: tls-hygiene\r\n"
                     "Connection: close\r\n\r\n".encode())
        response = http.client.HTTPResponse(sock, method="HEAD")
        response.begin()
        return response.status, response.headers
    finally:
        sock.close()


def run(name, port):
    ip = resolve_public(name, port)
    _, cipher, der = handshake(ip, port, name, unverified_context())
    results = [("PASS", "connect", f"{ip}:{port}")]

    try:
        # certifi (Mozilla roots), not the OS bundle, which can be stale.
        handshake(ip, port, name, ssl.create_default_context(cafile=certifi.where()))
        results.append(("PASS", "trust", "chain and hostname verify against Mozilla roots"))
    except ssl.SSLCertVerificationError as exc:
        results.append(("FAIL", "trust", exc.verify_message))
    except (ssl.SSLError, OSError) as exc:
        results.append(("SKIP", "trust", f"strict handshake failed: {exc}"))

    results += check_cert(der, datetime.now(timezone.utc))

    v = ssl.TLSVersion
    legacy = "ALL:@SECLEVEL=0"
    for label, version, suites, accepted, refused in (
        ("TLS 1.0", v.TLSv1, legacy, "FAIL", "PASS"),
        ("TLS 1.1", v.TLSv1_1, legacy, "FAIL", "PASS"),
        ("TLS 1.2", v.TLSv1_2, "DEFAULT", "PASS", "PASS"),
        ("TLS 1.3", v.TLSv1_3, "DEFAULT", "PASS", "WARN"),
    ):
        ok = probe(ip, port, name, version, suites)
        results.append(({True: accepted, False: refused, None: "SKIP"}[ok], label, WORDS[ok]))

    for label, suites, bad in (
        ("weak ciphers", "3DES:RC4:DES:NULL:aNULL:EXPORT:@SECLEVEL=0", "FAIL"),
        ("no forward secrecy", "kRSA:!NULL:!aNULL:@SECLEVEL=0", "WARN"),
    ):
        # Name what this OpenSSL build can actually offer; the rest is untested.
        ctx = unverified_context()
        try:
            ctx.set_ciphers(suites)
            names = [c["name"] for c in ctx.get_ciphers() if c["protocol"] != "TLSv1.3"]
        except ssl.SSLError:
            names = []
        offered = len(names)
        ok = probe(ip, port, name, v.TLSv1_2, suites) if offered else None
        status = {True: bad, False: "PASS", None: "SKIP"}[ok]
        detail = {True: "accepted", False: f"refused ({offered} suites offered)",
                  None: "could not test"}[ok]
        missing = untestable_families(names) if label == "weak ciphers" else []
        if missing and ok is not True:
            status, detail = "SKIP", f"{detail}; untested here: {', '.join(missing)}"
        results.append((status, label, detail))
    results.append(("INFO", "negotiated cipher", cipher))
    results += check_post_quantum(ip, port, name)

    try:
        _, headers = http_head(ip, port, name, tls=True)
        results.append(check_hsts(headers.get("Strict-Transport-Security")))
    except (OSError, http.client.HTTPException) as exc:
        results.append(("SKIP", "hsts", f"no HTTP response: {exc}"))

    if port == 443:
        try:
            status, headers = http_head(ip, 80, name, tls=False)
            location = headers.get("Location", "")
            redirects = 300 <= status < 400 and location.lower().startswith("https://")
            results.append(("PASS" if redirects else "WARN", "http redirect",
                            f"{status} {location}".strip()))
        except ConnectionRefusedError:
            results.append(("PASS", "http redirect", "port 80 closed"))
        except (OSError, http.client.HTTPException) as exc:
            results.append(("SKIP", "http redirect", str(exc)))
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("servername")
    parser.add_argument("--port", type=int, default=443)
    args = parser.parse_args(argv)
    name = args.servername.strip().rstrip(".").lower()
    try:
        results = run(name, args.port)
    except (ValueError, OSError) as exc:
        print(f"ERROR {name}: {exc}", file=sys.stderr)
        return 2
    for status, check, detail in results:
        print(f"{status:4}  {check:20}{detail}")
    counts = {s: sum(r[0] == s for r in results) for s in ("FAIL", "WARN", "SKIP")}
    print(f"\n{name}: " + ", ".join(f"{n} {s}" for s, n in counts.items()))
    return 1 if counts["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
