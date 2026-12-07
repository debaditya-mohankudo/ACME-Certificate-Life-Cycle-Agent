---
name: tls-hygiene
description: >
  Read-only TLS hygiene test of a publicly accessible server name: certificate
  trust, hostname, expiry, key and signature strength, protocol versions, weak
  ciphers, post-quantum key exchange, HSTS and HTTP-to-HTTPS redirect. WHEN: "check TLS for <domain>",
  "TLS hygiene", "is my site post-quantum ready", "is my HTTPS configured properly", "test the SSL setup of
  <domain>". Project-scoped to this repo only.
---

# TLS hygiene check

```bash
uv run python .claude/skills/tls-hygiene/check.py <servername> [--port 443]
```

One server name per run; for several, run them one after another. If no name
was given, ask for it. A URL is not a server name: pass the host only.

The script holds every rule and verdict. Do not upgrade, downgrade or add
findings by judgment, and do not change the server, the cert store or any key.

Exit codes: `0` no FAIL, `1` at least one FAIL, `2` target refused (not a
public name) or unreachable — nothing was assessed.

## Key and signature

PASS only for listed types: keys RSA 2048+, EC 256+, Ed25519, Ed448; signatures
SHA-2 or SHA-3 (256 bits or more), Ed25519, Ed448. Smaller RSA or EC keys and
MD5 or SHA-1 signatures FAIL. Anything else (DSA, ML-DSA, SHA-224, ...) is SKIP:
not assessed, which does not mean safe.

## Post-quantum

NSA advisory PP-26-4956, "Immediate Actions to Push Toward Post-Quantum"
(December 2026), pushes US National Security Systems to move now. As of
2026-12-08 its PDF had not been read (HTTP 403); what we know is from secondary
coverage, which disagrees on hybrid versus pure ML-KEM. So:

- `pq key exchange` (hybrid ML-KEM, RFC 10024) is the only post-quantum verdict:
  WARN if no hybrid group is accepted.
- `cnsa2 *` rows are INFO. Do not call a public site non-compliant from them,
  and do not call it CNSA 2.0 compliant either.
- Certificate signatures are not judged for post-quantum safety.
- A local `openssl` 3.5 or later is needed; otherwise these rows are untested.

## Report

A table of FAIL, WARN and SKIP rows, each with a one-line plain-English fix,
then the count of passes. SKIP means untested: say so, never count it as clean.
If a certificate needs replacing, point to the `enroll-cert` skill.

## Limits (state them when relevant)

- Only one resolved address is tested (IPv4 preferred); other nodes behind the
  same name may differ.
- Cipher probes cover only suites the local OpenSSL can offer (the row says how
  many), at TLS 1.2. A weak family it cannot offer turns the row into SKIP, and
  a server offering only such suites ends with exit `2`.
- Not checked: revocation status, CT logs, CAA records, known protocol CVEs.
- Trust is judged against the Mozilla roots shipped in `certifi`.
