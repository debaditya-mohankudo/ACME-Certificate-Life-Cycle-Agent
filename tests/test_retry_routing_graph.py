"""
Regression tests for task:0b35f55f — retry/skip routing in the ACME renewal
graph, built from the probe in doc/history/REVIEW_OPERATOR_2026-12-07.md.

The real build_graph, routers, error_handler, pick_next_domain and
retry_scheduler run; only the I/O nodes are faked. "a.test" always fails its
challenge. Before the fix:
  - order a,b: the retry edge went to pick_next_domain, which moved on to b and
    reset retry_count — a was never retried nor recorded (completed=[b],
    failed=[]);
  - order b,a: skipping the last domain went to pick_next_domain, a no-op on an
    empty queue, so a was re-ordered ~2,000 times until GraphRecursionError.
"""
from __future__ import annotations


import pytest

import agent.graph as graph_module
import agent.nodes.retry_scheduler as retry_scheduler_module
from agent.nodes import registry
from agent.nodes.error_handler import ErrorHandlerNode
from agent.nodes.router import error_action_router

FAILING = "a.test"
MAX_RETRIES = 3


def _fake(fn):
    class _Node:
        def __call__(self, state):
            return fn(state)

    return _Node


@pytest.fixture
def run_graph(monkeypatch):
    """Return run(domains) -> (final_state, newOrder domains, backoff sleeps)."""
    orders: list[str] = []
    sleeps: list[float] = []

    def scanner(s):
        return {"cert_records": [
            {"domain": d, "days_until_expiry": None, "expiry_date": None}
            for d in s["managed_domains"]
        ]}

    def order(s):
        orders.append(s["current_domain"])
        return {"current_order": {"status": "pending"}}

    def verifier(s):
        if s["current_domain"] == FAILING:
            return {
                "current_order": {"status": "invalid"},
                "error_log": s["error_log"] + [f"challenge failed {FAILING}"],
            }
        # challenge_router gates success positively on "ready" (task:2f27cd6c).
        return {"current_order": {"status": "ready"}}

    def store(s):
        return {"completed_renewals": s["completed_renewals"] + [s["current_domain"]]}

    fakes = {
        "certificate_scanner": scanner,
        # An account URL is required to enter the domain loop (task:2f27cd6c).
        "acme_account_setup": lambda s: {"acme_account_url": "https://ca/acct/1"},
        "order_initializer": order,
        "challenge_setup": lambda s: {},
        "challenge_verifier": verifier,
        "csr_generator": lambda s: {},
        "order_finalizer": lambda s: {},
        "cert_downloader": lambda s: {},
        "storage_manager": store,
        "summary_reporter": lambda s: {},
    }
    for name, fn in fakes.items():
        monkeypatch.setitem(registry.NODE_REGISTRY, name, _fake(fn))
    monkeypatch.setattr(retry_scheduler_module.time_module, "sleep", sleeps.append)

    def run(domains: list[str]):
        graph = graph_module.build_graph()
        state = graph_module.initial_state(managed_domains=domains, max_retries=MAX_RETRIES)
        # A small limit turns any regression into a fast failure instead of
        # thousands of fake newOrder calls.
        final = graph.invoke(state, config={"recursion_limit": 100})
        return final, orders, sleeps

    return run


@pytest.mark.parametrize("domains", [["a.test", "b.test"], ["b.test", "a.test"]])
def test_failing_domain_retried_then_failed_and_run_moves_on(run_graph, domains):
    final, orders, sleeps = run_graph(domains)

    # Retried on the SAME domain, bounded: initial attempt + max_retries retries.
    assert orders.count(FAILING) == MAX_RETRIES + 1
    assert orders.count("b.test") == 1
    # The failing domain's attempts are contiguous — a retry never hops to b.
    first = orders.index(FAILING)
    assert orders[first:first + MAX_RETRIES + 1] == [FAILING] * (MAX_RETRIES + 1)

    # Recorded as failed exactly once; the other domain still renews.
    assert final["failed_renewals"] == [FAILING]
    assert final["completed_renewals"] == ["b.test"]
    assert final["pending_renewals"] == []

    # Backoff was actually applied before every retry.
    assert len(sleeps) == MAX_RETRIES
    assert all(wait > 0 for wait in sleeps)


def test_handler_last_retry_is_honoured_and_then_skip_records_failure():
    """The router must follow the handler's final retry (retry_count reaches
    max_retries) rather than turn it into an unrecorded skip."""
    state = {
        "current_domain": FAILING,
        "error_log": ["connection timeout"],
        "retry_count": MAX_RETRIES - 1,
        "max_retries": MAX_RETRIES,
        "retry_delay_seconds": 5,
        "pending_renewals": [],
        "failed_renewals": [],
    }
    result = ErrorHandlerNode().run(state)
    assert result["error_action"] == "retry"
    assert result["retry_count"] == MAX_RETRIES
    assert error_action_router({**state, **result}) == "retry"

    state = {**state, **result, "error_log": state["error_log"] + ["timeout again"]}
    result = ErrorHandlerNode().run(state)
    assert result["error_action"] == "skip"
    assert result["failed_renewals"] == [FAILING]
    assert error_action_router({**state, **result}) == "all_done"
