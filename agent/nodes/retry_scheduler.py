"""
retry_scheduler node — apply scheduled backoff before retrying.

This node checks if enough time has passed since error_handler scheduled a retry.
If the scheduled time hasn't arrived yet, it waits (synchronously: the graph is sequential on purpose).

Flow (renewal graph):
  error_handler (deterministic: retry/skip/abort)
    → retry_scheduler (applies backoff)
      → order_initializer (loop for retry, same domain)

Flow (revocation graph, agent/revocation_graph.py):
  cert_revoker (deterministic: retry/fail, classifies transient vs. fatal)
    → retry_scheduler (applies backoff)
      → cert_revoker (loop for retry, same domain)

This node is generic — a pure function of retry_not_before/retry_delay —
and is registered in both graphs rather than duplicated.

Design rationale:
  - Separates concerns: error decision (error_handler/cert_revoker) vs. timing (retry_scheduler)
  - Visible in graph traces (not hidden in the decision node)
  - Testable in isolation
"""
from __future__ import annotations

import time as time_module

from agent.state import AgentState

from logger import logger


class RetrySchedulerNode:
    """Callable retry scheduler implementation."""

    def __call__(self, state: AgentState) -> dict:
        return self.run(state)

    def run(self, state: AgentState) -> dict:
        retry_not_before = state.get("retry_not_before")

        if retry_not_before is None:
            logger.debug("No scheduled retry. Passing through.")
            return {}

        now = time_module.time()
        wait_time = retry_not_before - now

        if wait_time > 0:
            logger.info(
                "Retry backoff: waiting %.1f seconds (retry_not_before=%d, now=%d)",
                wait_time,
                int(retry_not_before),
                int(now),
            )
            time_module.sleep(wait_time)

        logger.debug("Retry backoff complete. Proceeding with retry.")

        return {
            "retry_not_before": None,
        }
