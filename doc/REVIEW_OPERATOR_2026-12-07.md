# ACME Cert Agent — operator review (2026-12-07)

Reviewed at commit `d476741`. Viewpoint: an operator who wants certificates renewed with no attention, and wants to know clearly when renewal fails. Tracked as taskfw epic `fc8812b7` (see Tracking).

**Verdict:** the issuing logic itself (JWS, nonces, atomic writes) is careful. But four bugs would hurt an operator before any of the extra layers matter. And the parts that aren't the renewal engine are much bigger than the engine, which is about 3k lines out of 8.7k.

## Bugs that break unattended runs (all confirmed)

| # | Problem | Evidence | Effect for the operator |
|---|---|---|---|
| 1 | **A retry moves on to a different domain.** `retry_scheduler → pick_next_domain` takes the next domain off the queue and resets `retry_count=0`. The failed domain is never retried and never added to `failed_renewals`. | Test graph with the real routers: domains `a,b`, where `a` fails → `completed: [b], failed: []` | The certificate silently doesn't renew. The run summary says nothing failed. |
| 2 | **Endless order loop if the last domain fails.** On skip, `pick_next_domain` does nothing when the queue is empty, so `order_initializer` runs the same domain again with no backoff. | Domains `b,a` → **1,999 `newOrder` calls**, then `GraphRecursionError` | The CA gets hammered, which risks rate limits or a lockout. The run then crashes. This breaks "fail toward doing nothing". |
| 3 | **The Docker production image can't start.** The Dockerfile copies `agent/ acme/ llm/ storage/ config.py main.py` but not `logger.py`, which both `config.py:25` and `main.py:25` import. | `Dockerfile:33-37` | `ModuleNotFoundError` on boot, and `restart: unless-stopped` keeps restarting it. |
| 4 | **SPIFFE mode crashes on `--once`.** `run_once` reads `MANAGED_DOMAINS`, `RENEWAL_THRESHOLD_DAYS` and `WEBROOT_PATH`, which exist only on `AcmeConfig`. | Ran it: `AttributeError: 'SpiffeConfig' object has no attribute 'MANAGED_DOMAINS'` | The documented SPIFFE feature doesn't work from the command line. |

Two related issues:

- **Only challenge failures go to `error_handler`.** Any exception in `order_initializer`, `account`, `csr` or `finalizer` (network errors, bad responses) ends the whole run, and the domains after it are never tried.
- **`order.py:76`'s "no challenge found" error only writes `error_log`.** `challenge_router` then sees an order that isn't `invalid` and routes to the success path anyway.

## Ease of operation

- **No failure exit code.** `run_once` never exits non-zero when renewals fail, so cron, systemd and Kubernetes can't alert. This is the most important operational fix after the bugs above.
- **Unsafe example config.** `.env.example` defaults to Pebble with `ACME_INSECURE=true`, and `docker-compose.yml` tells users to copy it to `.env`. A production setup therefore starts with TLS verification turned off. Meanwhile the code's own default is `CA_PROVIDER=digicert`, which needs EAB credentials, so a first-time user is wrong either way.
- **CLI action flags aren't mutually exclusive.** Passing `--once --domain-status x` silently runs only the status check. Using an argparse mutually exclusive group would fix this.
- **Output isn't machine-readable.** `--domain-status` prints Python `dict` reprs rather than JSON or a table. Its "expiring soon" status is hardcoded to 30 days and ignores `RENEWAL_THRESHOLD_DAYS`.
- **`--expiring-in-30-days` has a fixed window.** The MCP server already has `expiring_within(days)`. The CLI should have `--expiring-within N`.
- **`--checkpoint` doesn't make runs resumable.** It uses `MemorySaver`, which lives in memory and is lost when the process dies.
- **The scheduler's timezone is mislabelled.** The log says "UTC", but the `schedule` library uses local time. A `--once` run from cron or a systemd timer would be simpler and more observable than an in-process `while True` loop.
- **The production image is larger than it needs to be.** It runs `uv sync --group dev`, which installs pytest, mcp, langsmith and every LLM, DNS and SPIFFE extra. The build-time test stage runs only `test_unit_acme.py`, which is why bug #3 wasn't caught.
- **MCP `revoke_cert` can be driven by an LLM.** It accepts any `acme_directory_url` and has no confirmation step, so an LLM client can trigger an irreversible revocation. That conflicts with "automated judgment is advisory, never authoritative".

## Fluff to cut, roughly in order of payoff

| Area | Size | Why it can go |
|---|---|---|
| **LLM planner** (`llm/`, `prompts.py`, 4 provider extras, `claude_cli` shelling) | ~460 lines plus deps and 4 docs | The LLM only decides urgent/routine/skip. That is a sort by days until expiry, which the deterministic path already does. It also breaks the project's own rules: on a JSON parse failure it **renews every domain** (in set order, so not deterministic), it can put an expiring domain in `skip`, and it can mark a healthy domain `urgent`. Remove it, or make it a read-only commentary field that can't change the queue. |
| **Docs** | 56 files, ~18k lines | Historical plans (`ACME_AGENT_PLAN`, `PLAN_LLM_OPTIONAL_MODE`, `DESIGN_ASYNC_SCHEDULER_PLAN`, `DNS_01_IMPLEMENTATION_PLAN`, `LOGGER_IMPLEMENTATION_PLAN`), `PYTHONIC_IDIOMS.md` (1,768 lines), 7 `WIKI_*` meta files, and test-coverage write-ups that go stale. Some references already point at files that don't exist (`README_DOCKER_NONROOT.md`, `ASYNC_SCHEDULER_IMPLEMENTATION_PLAN.md`). An operator needs about 5 docs: Setup, Configuration, Operations/Troubleshooting, Security, CA providers. Archive the rest under `doc/history/`. |
| **Four knowledge-map layers** (ontology, concept store with `concepts.db` committed, SysML, RFC graph JSON) plus `build_code_embeddings.py` and the `rag` dep group | ~3k lines | All four describe 8.7k lines of code and all have to be kept in sync. They help AI-assisted development, not operators. Keep at most one (`concepts.json`) and stop committing the `.db`. |
| **Four front-ends**: CLI, TUI (~1,250 lines), MCP server (621 lines), 2 Claude skills, plus `diagnostics.py` | ~2.3k lines | They all wrap the same functions. Pick the CLI plus one other. The MCP server's write tools should be removed or put behind a gate. |
| **SPIFFE mode** | config split, `getattr` checks everywhere, SPIRE compose and docs | It's broken from the CLI (#4) and complicates shared code. SPIRE already rotates SVIDs itself, so drop it unless someone actually uses it. |
| **Code ceremony** | small | Every node has both a class and a "compatibility wrapper" function, there's a registry indirection, unused `retry_scheduler_async`, and `domain_loop_router` reads `current` without using it. |
| **Repo root** | — | Tracked 977 KB screenshot in the README, plus local `tui.log` (724 KB) and `run-log-*.txt` files (git-ignored but cluttering). |

## Suggested shape for an operator

One CLI with `--once`, `--status [--json]`, `--expiring-within N` and `--revoke`. Exit codes: 0 when everything renewed or nothing was due, 1 for config errors, 2 when a domain failed. Run it from a systemd timer or cron. The image would hold runtime dependencies only. Retry and skip would be a small per-domain loop, not graph edges. That is roughly the current `acme/` and `storage/` plus about 600 lines of orchestration.

## Not done

- No fixes applied at review time; line counts are approximate (`wc`-level).
- Fluff cuts are recommendations, not decisions: the repo's CLAUDE.md treats the knowledge-map layers as intentional, so removing them needs a written argument.

## Tracking (taskfw epic `fc8812b7`)

| Pri | Task | Item |
|---|---|---|
| P0 | `0b35f55f` | Bugs 1+2: retry drops failed domain; endless newOrder loop |
| P0 | `2f27cd6c` | Non-challenge exceptions abort run; "no challenge" routes to success (after `0b35f55f`) |
| P0 | `afc12d71` | Bug 3: Docker image can't boot; dev deps in prod image |
| P0 | `21003a87` | Bug 4: SPIFFE `--once` crash (after keep/drop decision `acb02227`) |
| P1 | `b974b683` | Exit codes 0/1/2 |
| P1 | `c4a1cba8` | Safe `.env.example` |
| P1 | `07c33287` | CLI: exclusive actions, `--status --json`, `--expiring-within N` |
| P1 | `e03e99e7` | Scheduler timezone label; non-resumable `--checkpoint` |
| P1 | `b300ed71` | Gate MCP `revoke_cert` |
| P2 | `9d115f85` | LLM planner: remove or demote (was removed once in `0fecd30e`, restored in `362053db`) |
| P2 | `caf3099c` | Docs consolidation (after `b974b683`, `c4a1cba8`) |
| P2 | `40efaf52` | Decide: knowledge-map layers |
| P2 | `5676e520` | Decide: front-ends |
| P2 | `acb02227` | Decide: keep/drop SPIFFE |
| P2 | `aa1be6b1` | Node ceremony + repo-root clutter (after `0b35f55f`, `2f27cd6c`) |

## Appendix: probe that reproduces bugs 1 and 2

Real `build_graph`, routers, `error_handler` and `pick_next_domain`; fake I/O nodes. `a.test` always fails its challenge. Run: `uv run python probe_retry.py . a.test,b.test` (bug 1) and `... . b.test,a.test` (bug 2).

```python
"""Probe: real build_graph + real routers/error_handler/pick_next_domain,
fake I/O nodes. Domain 'a.test' always fails its challenge."""
import os, sys
os.environ.update(CERT_ISSUANCE_MODE="acme", CA_PROVIDER="letsencrypt_staging",
                  LLM_DISABLED="true", MANAGED_DOMAINS="a.test,b.test")
sys.path.insert(0, sys.argv[1])

import agent.nodes.retry_scheduler as rs
rs.time_module.sleep = lambda s: None
from agent.nodes import registry
from agent.graph import build_graph, initial_state

def fake(fn):
    class N:
        def __call__(self, s): return fn(s)
    return N

calls = []
def scanner(s):
    return {"cert_records": [{"domain": d, "days_until_expiry": None, "expiry_date": None}
                             for d in s["managed_domains"]]}
def order(s):
    calls.append(s["current_domain"])
    return {"current_order": {"status": "pending"}}
def verifier(s):
    if s["current_domain"] == "a.test":
        return {"current_order": {"status": "invalid"},
                "error_log": s["error_log"] + ["challenge failed a.test"]}
    return {}
def store(s):
    return {"completed_renewals": s["completed_renewals"] + [s["current_domain"]]}

registry.NODE_REGISTRY.update({
    "certificate_scanner": fake(scanner),
    "acme_account_setup": fake(lambda s: {}),
    "order_initializer": fake(order),
    "challenge_setup": fake(lambda s: {}),
    "challenge_verifier": fake(verifier),
    "csr_generator": fake(lambda s: {}),
    "order_finalizer": fake(lambda s: {}),
    "cert_downloader": fake(lambda s: {}),
    "storage_manager": fake(store),
    "summary_reporter": fake(lambda s: {}),
})

order_arg = sys.argv[2].split(",")
g = build_graph()
st = initial_state(managed_domains=order_arg)
try:
    out = g.invoke(st)
    print("orders attempted:", calls)
    print("completed:", out["completed_renewals"], "failed:", out["failed_renewals"])
except Exception as e:
    print("orders attempted:", calls[:12], "... total", len(calls))
    print("EXCEPTION:", type(e).__name__, str(e)[:120])
```
