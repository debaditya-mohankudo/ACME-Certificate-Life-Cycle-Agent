"""
domain_loop_router — conditional edge logic for the main renewal loop.

This is not a node itself but a routing function used with
graph.add_conditional_edges().  It decides whether to:
  - Process the next pending domain (loop back to order_initializer)
  - Go to the summary reporter (all domains done)
"""
from __future__ import annotations

from agent.state import AgentState

from logger import logger


class PickNextDomainNode:
    """Callable domain router implementation."""

    def __call__(self, state: AgentState) -> dict:
        return self.run(state)

    def run(self, state: AgentState) -> dict:
        """
        Node that pops the next domain from pending_renewals and sets current_domain.
        Also resets per-domain state (retry_count, current_order, current_nonce).
        """
        pending = list(state.get("pending_renewals", []))
        if not pending:
            return {}

        next_domain = pending[0]
        remaining = pending[1:]

        logger.info("Starting renewal for domain: %s", next_domain)
        return {
            "current_domain": next_domain,
            "pending_renewals": remaining,
            "current_order": None,
            "current_nonce": None,
            "retry_count": 0,
            "retry_delay_seconds": 5,
            "failure_kind": None,
        }


# ─── Compatibility wrapper ────────────────────────────────────────────────────


def pick_next_domain(state: AgentState) -> dict:
    """Compatibility wrapper delegating to PickNextDomainNode."""
    return PickNextDomainNode().run(state)


def domain_loop_router(state: AgentState) -> str:
    """
    Routing function for add_conditional_edges().

    Returns:
      "next_domain"  — more domains to process
      "all_done"     — no more pending, go to reporter
    """
    pending = state.get("pending_renewals", [])
    current = state.get("current_domain")

    if pending:
        return "next_domain"
    return "all_done"


def challenge_router(state: AgentState) -> str:
    """
    After challenge_verifier: route to csr_generator (success) or
    error_handler (failure).

    Success is gated POSITIVELY: only an order challenge_verifier marked
    "ready", with no failure recorded, may proceed to csr_generator. Anything
    else (no order, no status, a recorded failure) is a failure. The old
    negative gate (fail only on "invalid") let an order with no usable
    challenge reach csr_generator, which wrote a private key for a domain that
    was never validated (task:2f27cd6c).

    Returns: "challenge_ok" | "challenge_failed"
    """
    order = state.get("current_order") or {}
    if state.get("failure_kind") is None and order.get("status") == "ready":
        return "challenge_ok"
    return "challenge_failed"


def step_router(state: AgentState) -> str:
    """
    After any other per-domain node: a recorded failure (failure_kind set by
    agent/nodes/failure_boundary.py) goes to error_handler; otherwise the
    pipeline continues. error_handler clears failure_kind, so a value seen here
    is always this attempt's.

    Returns: "step_ok" | "step_failed"
    """
    return "step_ok" if state.get("failure_kind") is None else "step_failed"


def account_router(state: AgentState) -> str:
    """
    After acme_account_setup: continue into the domain loop only with an
    account URL and something left to renew. AccountFailureBoundary empties
    the queue into failed_renewals on failure, so the failure branch goes
    straight to summary_reporter.

    Returns: "account_ok" | "account_failed"
    """
    if state.get("acme_account_url") and state.get("pending_renewals"):
        return "account_ok"
    return "account_failed"


def renewal_router(state: AgentState) -> str:
    """
    After planner: route to acme_account_setup (renewals needed) or
    directly to summary_reporter (nothing to do).

    Returns: "renewals_needed" | "no_renewals"
    """
    pending = state.get("pending_renewals", [])
    return "renewals_needed" if pending else "no_renewals"


def error_action_router(state: AgentState) -> str:
    """
    After error_handler: route on the "retry" | "skip" | "abort" decision
    error_handler set directly in state["error_action"] (a plain field, not
    JSON-encoded text — error_handler.py's error_analysis is human-readable
    prose, never machine-parseable, so this router must never re-parse it).

    error_handler is the single owner of the retry bound: it has already
    compared retry_count to max_retries and recorded the outcome (retry_count
    incremented, or the domain appended to failed_renewals). This router
    therefore never second-guesses a "retry" — re-gating it here once let the
    handler's last retry become a skip that no node recorded as failed.

    On skip (or a missing/unrecognized action, treated as skip) it inlines
    domain_loop_router's decision rather than routing to pick_next_domain:
    if the failed domain was the last one pending, pick_next_domain would
    no-op on an empty queue and order_initializer would re-order the same
    domain forever.

    Returns: "retry" | "next_domain" | "all_done" | "abort"
    """
    action = state.get("error_action")
    domain = state.get("current_domain", "unknown")

    if action == "retry":
        logger.info(
            "error_action_router: RETRY for %s (%d/%d)",
            domain, state.get("retry_count", 0), state.get("max_retries", 3),
        )
        return "retry"
    if action == "abort":
        logger.info("error_action_router: ABORT for %s", domain)
        return "abort"
    if action != "skip":
        logger.warning(
            "error_action_router: missing or unrecognized error_action=%r for %s — treating as skip",
            action, domain,
        )
    else:
        logger.info("error_action_router: SKIP for %s", domain)
    return domain_loop_router(state)
