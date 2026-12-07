# The Renewal Planner Is Deterministic

**Date:** 2026-12-08
**Status:** Architectural Decision (task:9d115f85)
**Supersedes:** "Why Keep the LLM for Renewal Planner" (2026-02-21)

## Decision

`renewal_planner` is plain code. No model output adds, drops or reorders a
domain, and the project has no LLM dependency or setting.

`pending_renewals` is, in order:

1. domains with no readable certificate;
2. domains with `days_until_expiry <= RENEWAL_THRESHOLD_DAYS`, closest first;
3. domains the CA selected through ARI (RFC 9773) that the above did not.

## Why the LLM was removed

The opt-in LLM planner contradicted the project's principles:

- it could put an expiring domain in `skip`, or a healthy one in `urgent`;
- on unparseable output it renewed every managed domain, in set order, so the
  same inputs did not give the same actions;
- it did nothing the threshold rule does not do.

## If per-domain rules are needed

Add them as reviewed configuration read by deterministic code. The earlier
document argued that prompt edits could change renewal behaviour without a
deployment; that is a reason against it here.

## Existing installations

`LLM_*`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` and `OLLAMA_BASE_URL` left in
`.env` are ignored.
