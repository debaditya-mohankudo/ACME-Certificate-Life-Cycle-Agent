# ACME Certificate Lifecycle Agent
An agentic TLS certificate manager built on **LangGraph**. It monitors certificate expiry across multiple domains, plans renewals, executes the full **ACME RFC 8555** flow against RFC 8555-compliant CAs (Let's Encrypt, DigiCert, ZeroSSL, Sectigo, or a custom directory URL; EAB credentials where the CA requires them), and stores issued certificates as PEM files on the local filesystem. It runs once on demand (`--once`) or on a configurable daily schedule (`--schedule`, `SCHEDULE_TIME`, host local time); a [systemd timer or cron running `--once`](doc/USAGE.md#deploy-a-systemd-timer-or-cron-recommended) is the recommended deployment. Revocation is supported through the CLI. The default CA is Let's Encrypt **staging**, whose certificates are not browser-trusted; select a production CA explicitly.

**Deterministic:** renewal selection is plain code with no model in the loop, so it is fully auditable. The agent needs network access to the CA only (and to your DNS provider's API for DNS-01).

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

`OPERATIONS.md` indexes the rest (Docker, Pebble, revocation, challenge modes, architecture).

## Quick CLI examples

```bash
python main.py --once
python main.py --schedule
python main.py --expiring
python main.py --expiring-within 14 --json
python main.py --domain-status my.local api.example.com
python main.py --generate-test-cert example.com --days 90
python main.py --revoke-cert example.com --reason 4
```

The CLI is the only program interface. In Claude Code, three guided skills in `.claude/skills/` are available: `enroll-cert` (say "enroll a certificate for my domain"; collects the inputs in plain English and diagnoses DNS/HTTP challenge failures), `revoke-cert` (revoke a certificate, with a plain-English reason) and `tls-hygiene` (read-only check of how a public server name serves TLS).

## Project Planning
Epic planning, subtask creation, task grooming, task implementation using https://github.com/debaditya-mohankudo/Lite-Task-Framework

## License

This project is licensed under the MIT License – see the [LICENSE](LICENSE) file for details.
