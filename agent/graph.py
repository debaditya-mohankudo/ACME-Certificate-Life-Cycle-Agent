"""
LangGraph StateGraph builder for the certificate lifecycle agent.

Topology:
  START
    → certificate_scanner
    → renewal_info_fetcher      (RFC 9773 ARI, advisory; never raises)
    → renewal_planner           (deterministic)
    → [conditional: no_renewals → summary_reporter → END]
    → acme_account_setup
    → [conditional: account_failed → summary_reporter (every pending domain recorded failed)]
    → pick_next_domain          ← loop entry point
    → order_initializer         ─┐
    → challenge_setup            │ each: [conditional: step_failed → error_handler]
    → challenge_verifier
    → [conditional: challenge_failed → error_handler  (success gated on status == "ready")]
         error_handler → [conditional: retry       → retry_scheduler → order_initializer
                                                     (SAME domain; pick_next_domain would
                                                      pop the next one and reset retry_count)
                                        next_domain → pick_next_domain   (skip, more pending)
                                        all_done    → summary_reporter   (skip, queue empty)
                                        abort       → summary_reporter]
    → csr_generator             ─┐
    → order_finalizer            │ each: [conditional: step_failed → error_handler]
    → cert_downloader           ─┘
    → storage_manager           (records its own failures; never raises)
    → domain_loop_router
    → [conditional: next_domain → pick_next_domain]
                   all_done   → summary_reporter
    → END

Note: retry_scheduler applies backoff (time.sleep) before retrying. See: agent/nodes/retry_scheduler.py

Failure boundary (task:2f27cd6c): every per-domain node is wrapped in
FailureBoundary, so an exception becomes a domain failure (error_log +
failure_kind) and never escapes graph.invoke; later domains are always
attempted. order_finalizer and cert_downloader are post-issuance: their
failures are never retried, because a retry re-orders and would issue a
duplicate certificate. storage_manager (also post-issuance) records its own
failures and never raises. See agent/nodes/failure_boundary.py.
"""
from __future__ import annotations

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from agent.nodes.failure_boundary import AccountFailureBoundary, FailureBoundary
from agent.nodes.registry import get_node
from agent.nodes.router import (
    account_router,
    challenge_router,
    domain_loop_router,
    error_action_router,
    renewal_router,
    step_router,
)
from agent.state import AgentState


def build_graph(use_checkpointing: bool = False):
    """
    Build and compile the certificate lifecycle agent's StateGraph.

    Args:
        use_checkpointing: If True, attach a MemorySaver for resumable runs.

    Returns:
        CompiledGraph ready to invoke / stream.
    """
    builder = StateGraph(AgentState)

    _build_acme_graph(builder)

    checkpointer = MemorySaver() if use_checkpointing else None
    return builder.compile(checkpointer=checkpointer)


def _build_acme_graph(builder: StateGraph) -> None:
    """Wire the ACME issuance node set and edge chain into `builder`."""
    acme_nodes = [
        "certificate_scanner",
        "renewal_info_fetcher",
        "renewal_planner",
        "acme_account_setup",
        "pick_next_domain",
        "order_initializer",
        "challenge_setup",
        "challenge_verifier",
        "csr_generator",
        "order_finalizer",
        "cert_downloader",
        "storage_manager",
        "error_handler",
        "retry_scheduler",
        "summary_reporter",
    ]
    for node_name in acme_nodes:
        node = get_node(node_name)
        if node_name == "acme_account_setup":
            node = AccountFailureBoundary(node)
        elif node_name in _BOUNDARY_NODES:
            node = FailureBoundary(node_name, node, post_issuance=_BOUNDARY_NODES[node_name])
        builder.add_node(node_name, node)

    builder.add_edge(START, "certificate_scanner")
    builder.add_edge("certificate_scanner", "renewal_info_fetcher")
    builder.add_edge("renewal_info_fetcher", "renewal_planner")

    # After planner: route on whether renewals are needed
    builder.add_conditional_edges(
        "renewal_planner",
        renewal_router,
        {
            "renewals_needed": "acme_account_setup",
            "no_renewals": "summary_reporter",
        },
    )

    # A failed account setup has already recorded every pending domain failed.
    builder.add_conditional_edges(
        "acme_account_setup",
        account_router,
        {
            "account_ok": "pick_next_domain",
            "account_failed": "summary_reporter",
        },
    )

    # pick_next_domain feeds into the per-domain renewal pipeline
    builder.add_edge("pick_next_domain", "order_initializer")

    # Every per-domain step: a recorded failure goes to error_handler.
    builder.add_conditional_edges(
        "order_initializer",
        step_router,
        {
            "step_ok": "challenge_setup",
            "step_failed": "error_handler",
        },
    )
    builder.add_conditional_edges(
        "challenge_setup",
        step_router,
        {
            "step_ok": "challenge_verifier",
            "step_failed": "error_handler",
        },
    )

    # After challenge verification: success only on a "ready" order
    builder.add_conditional_edges(
        "challenge_verifier",
        challenge_router,
        {
            "challenge_ok": "csr_generator",
            "challenge_failed": "error_handler",
        },
    )

    # Happy path: CSR → finalize → download → store
    builder.add_conditional_edges(
        "csr_generator",
        step_router,
        {
            "step_ok": "order_finalizer",
            "step_failed": "error_handler",
        },
    )
    builder.add_conditional_edges(
        "order_finalizer",
        step_router,
        {
            "step_ok": "cert_downloader",
            "step_failed": "error_handler",
        },
    )
    builder.add_conditional_edges(
        "cert_downloader",
        step_router,
        {
            "step_ok": "storage_manager",
            "step_failed": "error_handler",
        },
    )

    # After storage: loop router decides next domain or done
    builder.add_conditional_edges(
        "storage_manager",
        domain_loop_router,
        {
            "next_domain": "pick_next_domain",
            "all_done": "summary_reporter",
        },
    )

    # Error handler routing. error_handler owns the retry bound and records a
    # skipped/aborted domain in failed_renewals; the router only follows it.
    # A skip makes the same next_domain/all_done decision domain_loop_router
    # makes after a store: routing a skip of the LAST domain to
    # pick_next_domain would no-op on the empty queue and re-order the same
    # domain forever.
    builder.add_conditional_edges(
        "error_handler",
        error_action_router,
        {
            "retry": "retry_scheduler",         # Apply backoff via scheduler
            "next_domain": "pick_next_domain",  # skip, more domains pending
            "all_done": "summary_reporter",     # skip, nothing left
            "abort": "summary_reporter",
        },
    )

    # Retry scheduler → order_initializer: a retry re-orders the SAME domain.
    # Never via pick_next_domain, which would advance to the next domain and
    # reset retry_count (the revocation graph's retry edge has the same shape).
    builder.add_edge("retry_scheduler", "order_initializer")

    builder.add_edge("summary_reporter", END)


# Per-domain nodes wrapped in FailureBoundary -> post_issuance. From the
# finalize POST onwards a certificate may already exist, so a failure there is
# never retried (a retry re-orders and would issue a duplicate). storage_manager
# is not listed: it catches every exception itself and records the domain in
# failed_renewals directly, so a wrapper around it could never fire.
_BOUNDARY_NODES: dict[str, bool] = {
    "order_initializer": False,
    "challenge_setup": False,
    "challenge_verifier": False,
    "csr_generator": False,
    "order_finalizer": True,
    "cert_downloader": True,
}


def initial_state(
    managed_domains: list[str],
    cert_store_path: str = "./certs",
    account_key_path: str = "./account.key",
    renewal_threshold_days: int = 30,
    max_retries: int = 3,
    webroot_path: str | None = None,
) -> dict:
    """
    Build the initial AgentState dict for a fresh agent run.
    Callers can override any field by merging the returned dict.
    """
    return {
        "managed_domains": managed_domains,
        "renewal_threshold_days": renewal_threshold_days,
        "cert_store_path": cert_store_path,
        "account_key_path": account_key_path,
        "webroot_path": webroot_path,
        "cert_records": [],
        "pending_renewals": [],
        "current_domain": None,
        "current_order": None,
        "acme_account_url": None,
        "current_nonce": None,
        "messages": [],
        "renewal_plan": None,
        "error_analysis": None,
        "error_action": None,
        "failure_kind": None,
        "completed_renewals": [],
        "failed_renewals": [],
        "error_log": [],
        "retry_count": 0,
        "retry_delay_seconds": 5,
        "retry_not_before": None,
        "max_retries": max_retries,
        "cert_metadata": {},
        "revocation_targets": [],
        "current_revocation_domain": None,
        "revocation_reason": 0,
        "revoked_domains": [],
        "failed_revocations": [],
    }
