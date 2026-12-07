"""
Unit tests for agent/nodes/router.py routing functions.

All functions are pure state-dict → str (or dict) — no mocking required.
"""
from __future__ import annotations

import pytest

from agent.nodes.router import (
    PickNextDomainNode,
    account_router,
    challenge_router,
    domain_loop_router,
    error_action_router,
    PickNextDomainNode,
    renewal_router,
    step_router,
)


# ─── pick_next_domain / PickNextDomainNode ────────────────────────────────────


def test_pick_next_domain_pops_first_and_resets_state():
    state = {
        "pending_renewals": ["a.com", "b.com", "c.com"],
        "current_order": {"status": "ready"},
        "current_nonce": "old-nonce",
        "retry_count": 2,
        "retry_delay_seconds": 60,
    }
    result = PickNextDomainNode().run(state)

    assert result["current_domain"] == "a.com"
    assert result["pending_renewals"] == ["b.com", "c.com"]
    assert result["current_order"] is None
    assert result["current_nonce"] is None
    assert result["retry_count"] == 0
    assert result["retry_delay_seconds"] == 5


def test_pick_next_domain_last_item():
    state = {"pending_renewals": ["only.com"]}
    result = PickNextDomainNode().run(state)

    assert result["current_domain"] == "only.com"
    assert result["pending_renewals"] == []


def test_pick_next_domain_empty_returns_empty_dict():
    result = PickNextDomainNode().run({"pending_renewals": []})
    assert result == {}


def test_pick_next_domain_missing_key_returns_empty_dict():
    result = PickNextDomainNode().run({})
    assert result == {}


def test_pick_next_domain_node_callable_matches_run():
    state = {"pending_renewals": ["x.com"]}
    node = PickNextDomainNode()
    assert node(state) == node.run(state)


# ─── domain_loop_router ───────────────────────────────────────────────────────


def test_domain_loop_router_pending_returns_next_domain():
    state = {"pending_renewals": ["a.com"]}
    assert domain_loop_router(state) == "next_domain"


def test_domain_loop_router_empty_returns_all_done():
    state = {"pending_renewals": []}
    assert domain_loop_router(state) == "all_done"


def test_domain_loop_router_missing_key_returns_all_done():
    assert domain_loop_router({}) == "all_done"


# ─── challenge_router ─────────────────────────────────────────────────────────


def test_challenge_router_invalid_status_returns_failed():
    state = {"current_order": {"status": "invalid"}}
    assert challenge_router(state) == "challenge_failed"


def test_challenge_router_ready_status_returns_ok():
    state = {"current_order": {"status": "ready"}}
    assert challenge_router(state) == "challenge_ok"


# Success is gated positively (task:2f27cd6c). These two once asserted
# "challenge_ok": a verifier that returned only an error_log, with no order
# status, sent an unvalidated domain on to csr_generator.
def test_challenge_router_no_order_returns_failed():
    assert challenge_router({"current_order": None}) == "challenge_failed"


def test_challenge_router_no_key_returns_failed():
    assert challenge_router({}) == "challenge_failed"


@pytest.mark.parametrize("status", ["pending", "valid", "processing", None])
def test_challenge_router_only_ready_is_ok(status):
    assert challenge_router({"current_order": {"status": status}}) == "challenge_failed"


def test_challenge_router_ready_with_recorded_failure_returns_failed():
    state = {"current_order": {"status": "ready"}, "failure_kind": "retryable"}
    assert challenge_router(state) == "challenge_failed"


# ─── step_router / account_router ─────────────────────────────────────────────


def test_step_router_follows_failure_kind():
    assert step_router({}) == "step_ok"
    assert step_router({"failure_kind": None}) == "step_ok"
    assert step_router({"failure_kind": "retryable"}) == "step_failed"
    assert step_router({"failure_kind": "non_retryable"}) == "step_failed"


def test_account_router_needs_url_and_pending():
    assert account_router({"acme_account_url": "u", "pending_renewals": ["a"]}) == "account_ok"
    assert account_router({"acme_account_url": None, "pending_renewals": ["a"]}) == "account_failed"
    assert account_router({"acme_account_url": "u", "pending_renewals": []}) == "account_failed"


# ─── renewal_router ───────────────────────────────────────────────────────────


def test_renewal_router_with_pending_returns_renewals_needed():
    state = {"pending_renewals": ["example.com"]}
    assert renewal_router(state) == "renewals_needed"


def test_renewal_router_empty_returns_no_renewals():
    state = {"pending_renewals": []}
    assert renewal_router(state) == "no_renewals"


def test_renewal_router_missing_key_returns_no_renewals():
    assert renewal_router({}) == "no_renewals"


# ─── error_action_router ──────────────────────────────────────────────────────
# error_action_router reads state["error_action"] directly (a plain string set
# by error_handler.py) — it must never re-parse state["error_analysis"], which
# is human-readable prose, not JSON (this was the task:06284d87 bug: routing
# always fell through to skip_domain because it tried json.loads() on prose).


def test_error_action_router_retry_under_limit():
    state = {
        "error_action": "retry",
        "retry_count": 1,
        "max_retries": 3,
    }
    assert error_action_router(state) == "retry"


def test_error_action_router_follows_handler_retry_at_limit():
    """error_handler owns the bound and already incremented retry_count, so
    retry_count == max_retries after its last retry is legitimate. The router
    once re-gated it to skip_domain, and since the handler had taken the
    retry branch the domain was never recorded in failed_renewals (task:0b35f55f)."""
    state = {
        "error_action": "retry",
        "retry_count": 3,
        "max_retries": 3,
    }
    assert error_action_router(state) == "retry"


def test_error_action_router_abort():
    state = {
        "error_action": "abort",
        "retry_count": 0,
        "max_retries": 3,
    }
    assert error_action_router(state) == "abort"


def test_error_action_router_skip_last_domain_is_all_done():
    """Skipping the last pending domain must end the loop, never route to
    pick_next_domain (which no-ops on an empty queue) — task:0b35f55f."""
    state = {
        "error_action": "skip",
        "retry_count": 0,
        "max_retries": 3,
        "pending_renewals": [],
    }
    assert error_action_router(state) == "all_done"


def test_error_action_router_skip_with_pending_is_next_domain():
    state = {
        "error_action": "skip",
        "retry_count": 0,
        "max_retries": 3,
        "pending_renewals": ["b.example.com"],
    }
    assert error_action_router(state) == "next_domain"


def test_error_action_router_unknown_action_treated_as_skip():
    state = {
        "error_action": "explode",
        "retry_count": 0,
        "max_retries": 3,
        "pending_renewals": ["b.example.com"],
    }
    assert error_action_router(state) == "next_domain"


def test_error_action_router_missing_action_treated_as_skip():
    state = {"retry_count": 0, "max_retries": 3}
    assert error_action_router(state) == "all_done"


def test_error_action_router_none_action_treated_as_skip():
    state = {"error_action": None, "retry_count": 0, "max_retries": 3}
    assert error_action_router(state) == "all_done"


def test_error_action_router_uses_default_max_retries_when_missing():
    """Defaults: max_retries=3, retry_count=0 → retry allowed."""
    state = {"error_action": "retry"}
    assert error_action_router(state) == "retry"


def test_error_action_router_ignores_stale_error_analysis_text():
    """error_action_router must route on error_action, never re-parse
    error_analysis (which is prose, not JSON) — regression test for
    task:06284d87."""
    state = {
        "error_action": "retry",
        "error_analysis": "Deterministic error handler:\nDomain: api.example.com\nAction: RETRY",
        "retry_count": 0,
        "max_retries": 3,
    }
    assert error_action_router(state) == "retry"


# ─── Integration: error_handler → error_action_router ─────────────────────────
# The missing test category that let task:06284d87 through — both units were
# tested in isolation but never wired together against real output.


def _base_error_state(**overrides) -> dict:
    state = {
        "current_domain": "api.example.com",
        "error_log": ["some transient failure"],
        "retry_count": 0,
        "max_retries": 3,
        "retry_delay_seconds": 5,
        "pending_renewals": [],
        "failed_renewals": [],
    }
    state.update(overrides)
    return state


def test_error_handler_output_routes_to_retry():
    from agent.nodes.error_handler import ErrorHandlerNode

    state = _base_error_state(error_log=["connection timeout"])
    result = ErrorHandlerNode().run(state)
    routed = error_action_router({**state, **result})

    assert result["error_action"] == "retry"
    assert routed == "retry"


def test_error_handler_output_routes_to_skip_after_max_retries():
    from agent.nodes.error_handler import ErrorHandlerNode

    state = _base_error_state(error_log=["connection timeout"], retry_count=3, max_retries=3)
    result = ErrorHandlerNode().run(state)
    routed = error_action_router({**state, **result})

    assert result["error_action"] == "skip"
    assert routed == "all_done"
    assert result["failed_renewals"] == ["api.example.com"]


def test_error_handler_output_routes_to_abort_on_fatal_error():
    from agent.nodes.error_handler import ErrorHandlerNode

    state = _base_error_state(error_log=["urn:ietf:params:acme:error:unauthorized"])
    result = ErrorHandlerNode().run(state)
    routed = error_action_router({**state, **result})

    assert result["error_action"] == "abort"
    assert routed == "abort"
