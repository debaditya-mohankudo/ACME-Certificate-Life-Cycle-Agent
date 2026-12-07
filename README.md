# ACME Certificate Lifecycle Agent
![alt text](<Screenshot 2026-07-15 at 17.29.05.png>)
An agentic TLS certificate manager built on **LangGraph**. It monitors certificate expiry across multiple domains, plans renewals, executes the full **ACME RFC 8555** flow against RFC 8555-compliant CAs (Let's Encrypt, DigiCert, ZeroSSL, Sectigo, or a custom directory URL; EAB credentials where the CA requires them), and stores issued certificates as PEM files on the local filesystem. It runs once on demand (`--once`) or on a configurable daily schedule (`--schedule`, `SCHEDULE_TIME`, UTC). Revocation is supported through the CLI. The default CA is Let's Encrypt **staging**, whose certificates are not browser-trusted; select a production CA explicitly.

**Deterministic by default** (`LLM_DISABLED=true`): no LLM API calls and fully auditable renewal logic. Set `LLM_DISABLED=false` to add an LLM planner (Claude or another provider) whose output is advisory and validated against the managed domains. In the default mode it needs network access to the CA only; with `LLM_DISABLED=false` it also needs access to the configured LLM provider.

---

## Documentation

| Topic | Link |
|---|---|
| Setup (includes prerequisites) | [SETUP.md](doc/SETUP.md) |
| Configuration reference | [CONFIGURATION.md](doc/CONFIGURATION.md) |
| Usage, CLI flags and exit codes | [USAGE.md](doc/USAGE.md) |
| Operations and troubleshooting | [OPERATIONS.md](doc/OPERATIONS.md) |
| Security considerations | [SECURITY.md](doc/SECURITY.md) |
| CA providers | [CA_PROVIDERS.md](doc/CA_PROVIDERS.md) |

`OPERATIONS.md` indexes the rest (Docker, Pebble, MCP, revocation, challenge modes, architecture).

## Quick CLI examples

```bash
python main.py --once
python main.py --schedule
python main.py --expiring
python main.py --expiring-within 14 --json
python main.py --domain-status my.local api.example.com
python main.py --generate-test-cert example.com --days 90
python main.py --revoke-cert example.com --reason 4
# Deterministic mode (no LLM API calls)
LLM_DISABLED=true python main.py --once
# MCP server: renewal, expiry and status queries only (see OPERATIONS.md)
python mcp_server.py
```

Revocation (`--revoke-cert`) and test-certificate generation (`--generate-test-cert`) are CLI-only: the MCP server deliberately offers neither, and its write tools take no CA override.

Non-technical users running this repo in Claude Code can instead say "enroll a certificate for my domain" to invoke the guided `enroll-cert` skill (`.claude/skills/enroll-cert/`), which collects the needed inputs in plain English and diagnoses challenge failures (DNS/HTTP checks) automatically.

## Terminal UI

```bash
uv sync --extra tui
python main.py --tui
```

A live dashboard over the same CLI: a Home screen with the active config, a
config editor, a Domain Status screen (expiry countdown per managed domain), and Run/Revoke
screens that launch `main.py --once`/`--revoke-cert` as a subprocess and
stream its output live, with automatic plain-English diagnosis (DNS/HTTP
checks, same logic as the `enroll-cert` skill) if a run fails.

## Project Planning
Epic planning, subtask creation, task grooming, task implementation using https://github.com/debaditya-mohankudo/Lite-Task-Framework

## License

This project is licensed under the MIT License – see the [LICENSE](LICENSE) file for details.
