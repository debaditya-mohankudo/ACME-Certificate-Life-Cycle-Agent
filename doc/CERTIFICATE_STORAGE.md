# Certificate Storage Layout

## When to use this page

- "Where are certificates stored?"
- "What is the directory structure?"
- "How does atomic write safety work?"
- "What files are created per domain?"

## Canonicality

- **Canonical for**: Certificate file layout, atomic write pattern, storage safety, resilience properties
- **Not canonical for**: Filesystem implementation details (→ [storage/filesystem.py](../storage/filesystem.py)), security controls (→ [SECURITY.md](SECURITY.md)), configuration paths (→ [CONFIGURATION.md](CONFIGURATION.md))

## See also

- Wiki home: [WIKI_HOME.md](WIKI_HOME.md)
- Security & quality hub: [WIKI_SECURITY_QUALITY.md](WIKI_SECURITY_QUALITY.md)
- Security controls: [SECURITY.md](SECURITY.md)
- Atomic write implementation: [storage/atomic.py](../storage/atomic.py)

Each renewed domain is a symlink to its current version directory:

```
./certs/
├── api.example.com -> .versions/api.example.com/3
├── .versions/api.example.com/
│   ├── 2/                  # previous version (kept for rollback)
│   └── 3/
│       ├── cert.pem        # Leaf certificate (end-entity only)
│       ├── chain.pem       # Intermediate CA chain
│       ├── fullchain.pem   # cert.pem + chain.pem — use this in nginx/apache
│       ├── privkey.pem     # Private key (mode 0o600)
│       └── metadata.json   # {"issued_at", "expires_at", "acme_order_url", "renewed_by", "ca_provider"}
└── .staging/api.example.com/   # renewal in progress; never served
```

Only the live version and the one before it are kept; older versions (and
their private keys) are deleted after each successful renewal. Mount the whole
`certs/` directory into containers, not a single `certs/<domain>` — the
symlink is relative and points at a sibling `.versions/` directory.

Point your web server at `fullchain.pem` and `privkey.pem`:

```nginx
ssl_certificate     /path/to/certs/api.example.com/fullchain.pem;
ssl_certificate_key /path/to/certs/api.example.com/privkey.pem;
```

---

## Atomic Writes for Data Safety

All PEM file writes are **atomic** to prevent corruption from crashes, power failures, or disk errors.

### Pattern

1. **Write to temp file** in same directory (same filesystem)
2. **fsync()** to flush to disk
3. **os.replace()** to atomically rename temp → target

### Why It Matters

Without atomic writes, a crash during file write leaves corrupt files:

```
Process writes cert.pem
  [wrote 2048 / 4096 bytes]
  [CRASH]
cert.pem on disk: truncated/corrupt ← Application sees invalid cert!
```

With atomic writes:

```
Process writes .cert.pem.XXXXXX.tmp
  [wrote 4096 bytes]
  [fsync() → disk]
  [os.replace() → atomic rename]
cert.pem on disk: intact, valid, or unchanged ← Always consistent!
```

### Implementation

- **Module:** `storage/atomic.py`
- **Functions:**
  - `atomic_write_text(path, content)` — for PEM, metadata, text files
  - `atomic_write_bytes(path, content)` — for binary PEM formats
- **Used by:**
  - `storage/filesystem.py:_write()` — writes cert, chain, fullchain, metadata into staging
  - `acme/jws.py:save_account_key()` — writes account key
  - `storage/filesystem.py:write_staged_key()` (called by `agent/nodes/csr.py`) — stages the domain private key

### Key and certificate change together

Per-file atomic writes are not enough on their own: a crash between writing
`privkey.pem` and `fullchain.pem` would leave a key that does not match the
served certificate, and the next web-server reload would break TLS. So a
renewal never writes into the live directory (task:fc923093):

1. `csr_generator` stages the new key in `certs/.staging/<domain>/privkey.pem`.
2. `storage_manager` writes the certificate files beside it and refuses to
   continue unless the leaf certifies that key.
3. `publish_staged_version` renames staging to `.versions/<domain>/<n>` and
   replaces the `certs/<domain>` symlink with one atomic `os.replace`.

Any failure before step 3 — finalize, download, a write error, a mismatched
certificate — leaves the live key and certificate exactly as they were.

**Upgrading from the old layout:** an existing real `certs/<domain>/`
directory is moved to `.versions/<domain>/legacy` immediately before the first
swap (and moved back if the swap fails). A hard crash between those two
renames, once per domain, leaves `certs/<domain>` missing until the next
renewal publishes.

### Resilience Properties

| Scenario | Before | After |
|----------|--------|-------|
| Crash during write | File truncated/corrupt | Old file intact |
| Power failure | Incomplete write on disk | Atomic rename ensures consistency |
| Concurrent writes | Race conditions | Unique temp names → safe |
| Disk full | Partial write visible | Atomic rename fails → old file untouched |

### Performance

Negligible impact:
- `fsync()` flushes OS buffers → small latency (typically < 10ms)
- For a 4 KB PEM file: ~0.4ms added cost
- ACME network operations dominate (100s of ms), making this cost imperceptible

### Test Coverage

12 unit tests in `tests/test_atomic_writes.py`:
- Atomic writes create files correctly
- Overwrites preserve atomicity
- No orphaned temp files
- Large file handling (10 MB)
- Concurrent writes are thread-safe
- Error handling cleans up temp files

**Result:** ✅ All tests pass with zero regressions.

---

## Metadata

- **Owner**: Storage / Infrastructure team
- **Status**: active (storage safety is a hard requirement)
- **Last reviewed**: 2026-02-27
- **Next review due**: 2026-05-27 (quarterly)
