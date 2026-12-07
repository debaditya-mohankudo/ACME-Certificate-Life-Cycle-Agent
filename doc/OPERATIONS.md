# Operations and Troubleshooting

Day-to-day running of the agent. Setup is in [SETUP.md](SETUP.md), every setting in
[CONFIGURATION.md](CONFIGURATION.md), every command and exit code in [USAGE.md](USAGE.md),
the threat model in [SECURITY.md](SECURITY.md), CA-specific notes in [CA_PROVIDERS.md](CA_PROVIDERS.md).

## Supervising a run

Use `--once` from a systemd timer ([example units](USAGE.md#deploy-a-systemd-timer-or-cron-recommended)), cron or a Kubernetes Job and alert on any non-zero exit
(`1` = could not start or crashed, `2` = ran but one or more domains failed). Details and a
cron example: [Exit codes](USAGE.md#exit-codes). `--schedule` keeps running and reports no
per-run exit code.

An interrupted run never leaves a half-written certificate: files are written to a temporary
name and renamed into place, and a renewed key and its certificate go live together or not at
all ([CERTIFICATE_STORAGE.md](CERTIFICATE_STORAGE.md)).

## Logs

The logger writes one JSON object per line (JSONL) to stderr at INFO level. Every line carries
`timestamp`, `level`, `run_id`, `logger` and `message`, plus any extra fields the call attached.
Each process start generates a new `run_id` (a UUID), so one execution can be followed with:

```bash
python main.py --once 2>&1 | jq -c 'select(.run_id == "<id>")'
```

Source: `logger.py` (`JSONLFormatter`, `RunIDFilter`). The level is fixed; there is no
environment variable for it.

## LangSmith tracing (optional)

```dotenv
LANGCHAIN_TRACING_V2=true
LANGCHAIN_API_KEY=ls__...
LANGCHAIN_PROJECT=acme-cert-agent
```

The ACME account private key is not part of `AgentState`, so it does not appear in traces
([SECURITY.md](SECURITY.md)).

## Challenge modes

| `HTTP_CHALLENGE_MODE` | What it does | Extra setting |
|---|---|---|
| `standalone` (default) | Built-in HTTP server on port 80 | none |
| `webroot` | Writes tokens under an existing web server's root | `WEBROOT_PATH` (required) |
| `dns` | DNS-01 through a provider API | `DNS_PROVIDER`: `cloudflare` (default), `route53`, `google`, plus that provider's credentials |

Setup: [HTTP_CHALLENGE_CONFIGURATION.md](HTTP_CHALLENGE_CONFIGURATION.md). Short orientation:
[HTTP_CHALLENGE_MODES.md](HTTP_CHALLENGE_MODES.md). Internals:
[HTTP_01_VALIDATION_EXPLAINED.md](HTTP_01_VALIDATION_EXPLAINED.md).

## Revocation

`python main.py --revoke-cert example.com --reason 1`. Reason codes and exit codes are in
[USAGE.md](USAGE.md#revocation-reason-codes-rfc-5280); behaviour in
[REVOCATION_IMPLEMENTATION.md](REVOCATION_IMPLEMENTATION.md).

## Docker, Pebble and MCP

| Topic | Doc |
|---|---|
| Running in Docker | [DOCKER.md](DOCKER.md), [DOCKER_NONROOT.md](DOCKER_NONROOT.md) |
| Local ACME test server | [PEBBLE_TESTING_SERVER.md](PEBBLE_TESTING_SERVER.md) |
| MCP server | [MCP_SERVER.md](MCP_SERVER.md), [MCP_IMPLEMENTATION_DETAILS.md](MCP_IMPLEMENTATION_DETAILS.md), [MCP_TOOL_SERIALIZATION.md](MCP_TOOL_SERIALIZATION.md) |
| Let's Encrypt specifics | [LETS_ENCRYPT.md](LETS_ENCRYPT.md) |
| Dependencies | [DEPENDENCIES.md](DEPENDENCIES.md) |

## Understanding the system

| Topic | Doc |
|---|---|
| How a run works | [HOW_IT_WORKS.md](HOW_IT_WORKS.md) |
| Source layout | [PROJECT_STRUCTURE.md](PROJECT_STRUCTURE.md) |
| Design principles and rationale (kept current) | [design/](design/DESIGN_PRINCIPLES.md) |
| Historical plans and analyses (not maintained) | [history/](history/) |
