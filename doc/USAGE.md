# Usage

## See also

- Operations hub: [OPERATIONS.md](OPERATIONS.md)
- Configuration reference: [CONFIGURATION.md](CONFIGURATION.md)
- Runtime flow: [HOW_IT_WORKS.md](HOW_IT_WORKS.md)

## Run one renewal cycle immediately

```bash
python main.py --once
```

### Exit codes

`--once` exits with a code a supervisor (cron, a systemd timer, a Kubernetes Job) can alert on:

| Code | Meaning | What to do |
|------|---------|------------|
| `0` | Every due certificate renewed, or nothing was due | Nothing |
| `1` | The run could not start or crashed: invalid configuration, a bad command-line flag, no `MANAGED_DOMAINS`, a missing LLM API key, or an unhandled exception | Fix the configuration, or read the traceback. A configuration or flag error stops the run before any domain is processed; a crash can happen mid-run, so check the log for domains that did renew |
| `2` | The run finished, but one or more domains failed to renew (`failed_renewals` is non-empty) | Read the run log — the summary line lists renewed and failed domains; the next run retries them |

Each code has one meaning. A command-line usage error exits `1`, not argparse's usual `2`, so `2` always means failed domains.

Any non-zero code should raise an alert, for example in a cron line:

```bash
python main.py --once || logger -t acme-agent "certificate renewal failed (exit $?)"
```

`--schedule` keeps running and does not report per-run exit codes; use `--once` from a timer when you want one. `--revoke-cert` uses the same codes: `2` means one or more domains failed to revoke (`failed_revocations` is non-empty), so a key that is still trusted is never reported as success.

## Run on a daily schedule

```bash
python main.py --schedule
```

Runs immediately on start, then repeats daily at `SCHEDULE_TIME` (default `06:00` UTC).

## Override domains for a single run

```bash
python main.py --once --domains api.example.com shop.example.com
```

## Override CA provider for a run

Use CLI overrides when you want to switch CA without editing `.env`:

```bash
python main.py --once --ca-provider letsencrypt --domains api.example.com
python main.py --once --ca-provider custom --acme-directory-url https://localhost:14000/dir --domains my.local
```

## Enable checkpointing (resume interrupted runs)

```bash
python main.py --once --checkpoint
```

Uses LangGraph's `MemorySaver` to checkpoint state after each node. If a run is interrupted mid-flow (e.g., a network failure during finalization), the graph can resume from the last completed node.

## List domains due for renewal

Prints managed domains that already have a stored certificate expiring within `RENEWAL_THRESHOLD_DAYS` (the same rule the renewal planner uses: fewer than `RENEWAL_THRESHOLD_DAYS` days left), one domain per line. Prints `No domains expiring within N days.` (N is `RENEWAL_THRESHOLD_DAYS - 1`, the inclusive window equivalent of "fewer than the threshold") when none qualify:

```bash
python main.py --expiring
```

Use with `--domains` to scope the check to a subset:

```bash
python main.py --expiring --domains api.example.com shop.example.com
```

Ask for an explicit window instead of the configured threshold with `--expiring-within N` (N is an integer >= 1; it cannot be combined with `--expiring`):

```bash
python main.py --expiring-within 14
```

Add `--json` to either form for machine-readable output: one JSON object with sorted keys, `{"domains": [...], "within_days": N}`, printed even when the list is empty. `--json` is accepted only with the expiring queries; `--domain-status` already prints one JSON object per line.

`--expiring-in-30-days` is a deprecated alias for `--expiring`: it logs a warning and uses the configured threshold, not a fixed 30 days.

## Check status for specific domains

Print certificate status details (`missing`, `expired`, `expiring_soon`, `valid`) for one or more domains:

```bash
python main.py --domain-status my.local
python main.py --domain-status my.local api.example.com
```

## Revoke certificates

Revoke one or more certificates via ACME POST /revokeCert:

```bash
python main.py --revoke-cert example.com
python main.py --revoke-cert example.com api.example.com --reason 4
```

### Revocation reason codes (RFC 5280)

| Code | Meaning |
|------|---------|
| `0` | Unspecified (default) |
| `1` | Key compromise |
| `4` | Superseded |
| `5` | Cessation of operation |

Example — revoke due to key compromise:

```bash
python main.py --revoke-cert example.com --reason 1
```

The revocation graph:
1. Sets up an ACME account (reuses existing key or creates new)
2. Loops through each target domain
3. Reads the certificate file from disk (`CERT_STORE_PATH/<domain>/cert.pem`)
4. POSTs a revoke request with the specified reason code
5. Generates a summary report of successes and failures

If a certificate file is not found, revocation fails for that domain and continues with the next one (best-effort).

### Scheduled bulk revocation

Revocation cannot be undone, so the scheduler never picks targets. You plan and approve an exact list; `--schedule` (or `--run-revocations` from a timer) then carries it out once it is due.

```bash
# 1. Preview and store a PENDING manifest. Contacts no CA; revokes nothing.
python main.py --plan-revocation a.example.com b.example.com --reason 4 --not-before 2026-12-09T02:00:00Z

# 2. Approve it by echoing back the digest the preview printed.
python main.py --approve-revocation <id> --digest <sha256>

# 3. --schedule runs approved, due manifests after each renewal cycle. Or, from a timer:
python main.py --run-revocations
```

`--not-before` needs a timezone and defaults to now. Domains are sorted and de-duplicated; every domain must have a certificate on disk. A manifest is bound to the serial of each certificate at plan time and is never executed if:

| Status | Cause |
|---|---|
| `stale` | a certificate changed (e.g. was renewed) after approval |
| `expired` | more than 7 days past `--not-before` without running |
| `invalid` | the manifest file no longer matches its digest |

Each manifest runs at most once. `executing`, `partial`, `failed` and the statuses above are never retried automatically; read the log and plan a new manifest. Manifests are JSON files in `REVOCATION_MANIFEST_PATH` (default `./revocations`) and record per-domain `revoked`/`failed` outcomes. `--run-revocations` exits `2` unless every manifest it touched finished `executed`.

## Run as MCP server

```bash
python mcp_server.py
```

See [MCP server usage](MCP_SERVER.md) for the tool list and integration notes.
