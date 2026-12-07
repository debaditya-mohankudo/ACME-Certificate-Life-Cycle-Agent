"""
renewal_planner node — turns scan results into pending_renewals.

Deterministic: no-cert domains first, then domains at or under the threshold by
days ascending, then any ARI-selected domains. No model output takes part
(task:9d115f85, doc/design/DESIGN_RENEWAL_PLANNER_DETERMINISTIC.md).
"""
from __future__ import annotations

from agent.state import AgentState

from logger import logger


class RenewalPlannerNode:
    """Callable renewal planner implementation."""

    def __call__(self, state: AgentState) -> dict:
        return self.run(state)

    def run(self, state: AgentState) -> dict:
        """
        Renews ALL domains expiring within threshold + domains with no certificate.
        Returns: renewal_plan (str), pending_renewals (list[str]), messages update.
        """
        cert_records = state["cert_records"]
        managed_domains = set(state["managed_domains"])
        threshold = state["renewal_threshold_days"]

        pending_renewals = _renewal_planner_deterministic(cert_records, managed_domains, threshold)
        ari_selected = _ari_selected(cert_records, managed_domains)
        # ARI only adds: domains the threshold rule already selected stay as they are.
        ari_only = [d for d in ari_selected if d not in pending_renewals]
        threshold_selected = list(pending_renewals)
        pending_renewals = threshold_selected + ari_only

        renewed_count = len(pending_renewals)
        skipped_count = len(managed_domains) - renewed_count

        plan_summary = (
            f"Deterministic renewal plan:\n"
            f"- Threshold: {threshold} days\n"
            f"- Renewing: {renewed_count} domains\n"
            f"- Skipping: {skipped_count} domains\n"
            f"- Selected by threshold: {', '.join(threshold_selected) or '(none)'}\n"
            f"- Selected by ARI (RFC 9773): {', '.join(ari_only) or '(none)'}\n"
            f"- Order: no-cert domains first, then by expiry date, then ARI-selected"
        )

        logger.info("Renewal planner: %s", plan_summary)

        return {
            "renewal_plan": plan_summary,
            "pending_renewals": pending_renewals,
            "messages": [],
        }


def renewal_planner(state: AgentState) -> dict:
    """Compatibility wrapper delegating to `RenewalPlannerNode`."""
    return RenewalPlannerNode().run(state)


def _renewal_planner_deterministic(cert_records, managed_domains, threshold_days):
    """
    Threshold rule of the planner.

    Args:
        cert_records: List of certificate records from scanner
        managed_domains: Set of domains under management
        threshold_days: Renewal threshold

    Returns:
        pending_renewals: list[str] in deterministic order.
        Order: [no_cert_domains, expiring_soon_domains_by_date]
    """
    no_cert = []
    expiring_soon = []

    for rec in cert_records:
        domain = rec["domain"]
        days = rec["days_until_expiry"]

        if days is None:
            # No certificate found - always renew
            no_cert.append(domain)
        elif days <= threshold_days:
            # Certificate expiring within threshold - renew
            expiring_soon.append((domain, days, rec["expiry_date"]))

    # Sort expiring_soon by days ascending (closest expiry first)
    expiring_soon.sort(key=lambda x: (x[1], x[2]))
    expiring_soon_domains = [d for d, _, _ in expiring_soon]

    # Return order: no_cert_domains first, then expiring_soon
    return no_cert + expiring_soon_domains


def _ari_selected(cert_records, managed_domains) -> list[str]:
    """Domains whose CA-suggested renewal point has passed, in record order,
    restricted to managed_domains."""
    return [
        rec["domain"]
        for rec in cert_records
        if rec.get("ari_selected") and rec["domain"] in managed_domains
    ]
