# Configuration Reference

All settings are read from environment variables or `.env`. Any variable can be overridden by setting it in the shell before running.

## When to use this page

- "What environment variables are available?"
- "How do I configure the CA provider?"
- "What are the default values?"

## Canonicality

- **Canonical for**: Configuration field reference, defaults, valid values, environment variables
- **Not canonical for**: Setup instructions (→ [SETUP.md](SETUP.md)), operational guidance (→ [OPERATIONS.md](OPERATIONS.md)), CA-specific setup (→ [CA_PROVIDERS.md](CA_PROVIDERS.md))

## See also

- Operations hub: [OPERATIONS.md](OPERATIONS.md)
- Usage guide: [USAGE.md](USAGE.md)
- Security constraints: [SECURITY.md](SECURITY.md)

## Retrieval keywords

`env`, `.env`, `CA_PROVIDER`, `ACME_DIRECTORY_URL`, `EAB`, `MANAGED_DOMAINS`, `RENEWAL_THRESHOLD_DAYS`, `HTTP_CHALLENGE_MODE`, `WEBROOT_PATH`, `MAX_RETRIES`, `ACME_INSECURE`, `ACME_CA_BUNDLE`
[negative keywords / not-this-doc]
backoff, retry, exponential, scheduler, error handler, integration, protocol, bounded, cap, deterministic, safety, graph, node, pebble, langgraph, acme, workflow, async, concurrency, parallel, checkpoint, nonce, stateful, planner, CI, MCP, revoke, HTTP-01, DNS-01, EAB, CA, storage, atomic, certificate, account, key, private, TLS, docker, container, test, coverage, audit, RFC, design principles, scaling, throughput, performance, optimization, operator, wiki, hub, navigation, see also

| Variable | Default | Description |
|---|---|---|
| `CA_PROVIDER` | `letsencrypt_staging` | *(acme mode only)* CA to use: `digicert` · `letsencrypt` · `letsencrypt_staging` · `zerossl` · `sectigo` · `custom`. For named providers the config is authoritative and X.509 issuer detection is skipped. For `custom`, the scanner detects the issuing CA from existing certs and warns on mismatch (advisory only). The default is a **test** CA whose certificates no browser trusts — startup logs a WARNING for as long as it is selected, so switch to `letsencrypt` or another production CA before serving real traffic. Matches `.env.example`. |
| `ACME_EAB_KEY_ID` | — | EAB key identifier (DigiCert only) |
| `ACME_EAB_HMAC_KEY` | — | Base64url-encoded HMAC key (DigiCert only) |
| `ACME_DIRECTORY_URL` | *(auto-set)* | ACME directory URL — auto-populated from `CA_PROVIDER`; required only when `CA_PROVIDER=custom` |
| `MANAGED_DOMAINS` | *(required)* | *(acme mode only)* Comma-separated list of domains to monitor. A name that is empty or starts with a dot stops startup |
| `RENEWAL_THRESHOLD_DAYS` | `30` | Renew when fewer than N days remain |
| `CERT_STORE_PATH` | `./certs` | Root directory for PEM files |
| `ACCOUNT_KEY_PATH` | `./account.key` | Path to persist the ACME account key |
| `REVOCATION_MANIFEST_PATH` | `./revocations` | Directory of scheduled-revocation manifests (see USAGE.md) |
| `HTTP_CHALLENGE_MODE` | `standalone` | *(acme mode only)* `standalone` or `webroot` |
| `HTTP_CHALLENGE_PORT` | `80` | *(acme mode only)* Port for the standalone HTTP-01 server |
| `WEBROOT_PATH` | — | *(acme mode only)* Required when `HTTP_CHALLENGE_MODE=webroot` |
| `SCHEDULE_TIME` | `06:00` | `--schedule` only: daily run time (HH:MM, host local time) |
| `MAX_RETRIES` | `3` | Per-domain retry attempts before skipping |
| `ACME_INSECURE` | `false` | Disable TLS verification of the CA entirely (sets `session.verify = False`) — **testing only, never in production**; startup logs a WARNING whenever it is true. To trust a private CA, use `ACME_CA_BUNDLE` instead |
| `ACME_CA_BUNDLE` | — | Path to custom CA certificate bundle for private ACME servers |
| `LANGCHAIN_TRACING_V2` | `false` | Enable LangSmith tracing |
| `LANGCHAIN_API_KEY` | — | LangSmith API key (required when tracing is enabled) |
| `LANGCHAIN_PROJECT` | `acme-cert-agent` | LangSmith project name |

---

## Renewal Selection

- **Renewal planner:** renews every domain with `RENEWAL_THRESHOLD_DAYS` days left or fewer, every domain without a certificate, and any domain the CA selects through ARI. See [the planner design](design/DESIGN_RENEWAL_PLANNER_DETERMINISTIC.md).
- **Error handler:** retries up to `MAX_RETRIES` times with exponential backoff (capped at 300s), aborts on fatal ACME errors, skips after max retries.
- **Summary reporter:** plain-text summary.

There are no LLM settings. `LLM_*`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` and `OLLAMA_BASE_URL` left in an older `.env` are ignored.

---

## Metadata

- **Owner**: DevOps / Operations team
- **Status**: active (runtime configuration reference)
- **Last reviewed**: 2026-03-03
- **Next review due**: 2026-06-03 (quarterly, or on new config options)
