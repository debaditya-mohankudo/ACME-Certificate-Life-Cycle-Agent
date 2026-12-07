"""
Failure boundary for the renewal graph (task:2f27cd6c).

Before this module, only a challenge failure reached error_handler. Any other
per-domain exception (a network error in order_initializer, a DNS provider
error in challenge_setup, a failed key write in csr_generator) escaped
graph.invoke and ended the run, so every later domain went unattempted.

The contract:

  * A per-domain node never lets an exception out. FailureBoundary catches
    Exception and turns it into a domain failure: an error_log entry plus
    state["failure_kind"]. step_router (agent/nodes/router.py) sends any
    failure to error_handler, which owns the retry bound.

  * failure_kind says whether a retry can help. "retryable" covers
    transport and protocol errors (AcmeError, requests.RequestException,
    OSError). Anything else is "non_retryable": a KeyError or TypeError is a
    bug, and retrying it only re-orders. A node registered post_issuance=True
    is non_retryable whatever the exception, because a certificate may already
    exist and a retry re-orders and re-issues it.

  * Nodes that detect a failure without raising (no usable challenge, no CSR,
    no certificate URL) return the same shape through domain_failure(), so the
    two failure sources are indistinguishable downstream.

  * Every error_log entry written here has PEM blocks redacted. Exception text
    is not under our control, and a key must never reach the log.

  * acme_account_setup runs once, before the loop, so it has no domain to
    retry. AccountFailureBoundary records every pending domain failed and
    empties the queue, and account_router sends the run to summary_reporter.
    It never puts None in failed_renewals.
"""
from __future__ import annotations

import re
from typing import Callable

import requests

from acme.client import AcmeError
from agent.state import AgentState
from logger import logger

RETRYABLE = "retryable"
NON_RETRYABLE = "non_retryable"

RETRYABLE_EXCEPTIONS: tuple[type[BaseException], ...] = (
    AcmeError,
    requests.RequestException,
    OSError,
)

_PEM_BLOCK = re.compile(r"-----BEGIN[^-]*-----.*?(?:-----END[^-]*-----|\Z)", re.S)
_MAX_MESSAGE = 500


def redact(text: str) -> str:
    """Replace any PEM block (complete or truncated) and cap the length."""
    cleaned = _PEM_BLOCK.sub("[redacted PEM]", text)
    if len(cleaned) > _MAX_MESSAGE:
        cleaned = cleaned[:_MAX_MESSAGE] + "…"
    return cleaned


def _record(state: AgentState, message: str) -> dict:
    """Redact, log and append one failure; clear the spent nonce.

    current_nonce is cleared: a nonce spent on a failed request is not reusable,
    and every node fetches a fresh one when the field is empty.
    """
    entry = redact(message)
    logger.error(entry)
    return {
        "error_log": list(state.get("error_log") or []) + [entry],
        "current_nonce": None,
    }


def domain_failure(state: AgentState, message: str, *, retryable: bool) -> dict:
    """The single shape of a per-domain failure."""
    return {
        **_record(state, message),
        "failure_kind": RETRYABLE if retryable else NON_RETRYABLE,
    }


def _describe(name: str, state: AgentState, exc: Exception) -> str:
    domain = state.get("current_domain") or "<no domain>"
    return f"{name} failed for {domain}: {type(exc).__name__}: {exc}"


class FailureBoundary:
    """Wrap a per-domain node so an exception becomes a domain failure."""

    def __init__(self, name: str, node: Callable[[AgentState], dict], *, post_issuance: bool = False) -> None:
        self.name = name
        self.node = node
        self.post_issuance = post_issuance

    def __call__(self, state: AgentState) -> dict:
        try:
            return self.node(state)
        except Exception as exc:  # noqa: BLE001 — the boundary is the point
            retryable = not self.post_issuance and isinstance(exc, RETRYABLE_EXCEPTIONS)
            return domain_failure(state, _describe(self.name, state, exc), retryable=retryable)


class AccountFailureBoundary:
    """
    Wrap acme_account_setup. Failure (an exception, or a result with no
    account URL) fails every pending domain at once.
    """

    def __init__(self, node: Callable[[AgentState], dict]) -> None:
        self.node = node

    def __call__(self, state: AgentState) -> dict:
        try:
            result = self.node(state)
        except Exception as exc:  # noqa: BLE001
            message = f"acme_account_setup failed: {type(exc).__name__}: {exc}"
        else:
            if result.get("acme_account_url"):
                return result
            message = "acme_account_setup failed: no account URL returned"

        pending = list(state.get("pending_renewals") or [])
        logger.error("acme_account_setup failed — recording %d pending domain(s) failed", len(pending))
        return {
            **_record(state, message),
            "failed_renewals": list(state.get("failed_renewals") or []) + pending,
            "pending_renewals": [],
        }
