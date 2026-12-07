# Setup

## See also

- Operations hub: [OPERATIONS.md](OPERATIONS.md)
- Configuration reference: [CONFIGURATION.md](CONFIGURATION.md)
- Usage guide: [USAGE.md](USAGE.md)

---

## 0. Prerequisites

- **Python 3.11+**
- **Port 80 available** (for standalone HTTP-01 challenge mode). On Linux, use `authbind` or `sudo` to bind port 80 as a non-root user. See [HTTP challenge modes](HTTP_CHALLENGE_MODES.md) for options.
- **CA credentials** — for DigiCert: a DigiCert account with ACME enabled (Console → Automation → ACME), obtain your `ACME_EAB_KEY_ID` and `ACME_EAB_HMAC_KEY`. For Let's Encrypt: no credentials needed.
- An **LLM API key** (only if you set `LLM_DISABLED=false`; the default planner is deterministic and needs none) — supports **Anthropic Claude** (default), **OpenAI**, or **Ollama** (local). See [LLM nodes and provider support](LLM_NODES.md).

## 1. Clone and install dependencies

```bash
git clone <repo-url>
cd acme-agent

uv sync
```

## 2. Configure environment

```bash
cp .env.example .env
```

`.env.example` ships pointed at **Let's Encrypt staging**, which needs no
credentials and so runs out of the box — but its certificates are **not trusted
by browsers**, and the agent logs a WARNING at every startup saying so. The two
things to change before serving real traffic are the CA and your domains:

```dotenv
# CA provider (letsencrypt | letsencrypt_staging | digicert | zerossl | sectigo | custom)
CA_PROVIDER=letsencrypt

# EAB credentials — required for DigiCert, ZeroSSL and Sectigo only;
# leave empty for Let's Encrypt
# ACME_EAB_KEY_ID=your-eab-key-id
# ACME_EAB_HMAC_KEY=your-base64url-hmac-key

# Domains to monitor (comma-separated)
MANAGED_DOMAINS=api.example.com,shop.example.com
```

TLS verification of the CA is on by default and should stay on: to trust a
private or enterprise CA, point `ACME_CA_BUNDLE` at its bundle rather than
setting `ACME_INSECURE=true`. For local testing against the Pebble stub CA, use
`.env.pebble` instead of editing `.env` — see
[PEBBLE_TESTING_SERVER.md](PEBBLE_TESTING_SERVER.md).

The renewal planner runs deterministically out of the box (`LLM_DISABLED=true`),
so no LLM provider or API key is needed; see
[CONFIGURATION.md](CONFIGURATION.md) for the `LLM_*` options.

All available options are documented in [`.env.example`](../.env.example) and the [Configuration reference](CONFIGURATION.md).
