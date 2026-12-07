"""
renewal_info_fetcher node — RFC 9773 ACME Renewal Information as an advisory,
advance-only input to renewal selection.

For each scanned certificate it computes the ARI certificate ID offline and,
unless the threshold rule already selects the domain, asks the CA for the
suggested renewal window. The result travels in CertRecord (ari_* fields); the
planner decides. ARI can only *add* a domain to the renewal set: a window
later than the threshold never defers anything.

Fail toward doing nothing: this node never raises. One bounded GET per
certificate, no retries; a missing directory key, 404, transport error or
malformed body leaves the record exactly as the threshold rule sees it.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable, Optional

from acme import ari
from acme.client import make_client
from agent.state import AgentState, CertRecord
from storage import filesystem as fs

from logger import logger


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class RenewalInfoFetcherNode:
    """Callable ARI fetcher; the clock is injectable so tests are reproducible."""

    def __init__(self, now: Optional[Callable[[], datetime]] = None) -> None:
        self._now = now or _utc_now

    def __call__(self, state: AgentState) -> dict:
        return self.run(state)

    def run(self, state: AgentState) -> dict:
        records = state["cert_records"]
        threshold = state["renewal_threshold_days"]
        now = self._now()

        try:
            return {"cert_records": self._annotate(state, records, threshold, now)}
        except Exception as exc:  # advisory input: never break the run
            logger.warning("ARI skipped — unexpected error: %s", exc)
            return {"cert_records": records}

    def _annotate(
        self, state: AgentState, records: list[CertRecord], threshold: int, now: datetime
    ) -> list[CertRecord]:
        client = None
        directory: Optional[dict] = None
        directory_failed = False
        out: list[CertRecord] = []

        for rec in records:
            new: CertRecord = dict(rec)  # type: ignore[assignment]
            out.append(new)

            pem = fs.read_cert_pem(state["cert_store_path"], rec["domain"]) if rec["cert_path"] else None
            if pem is None:
                continue
            try:
                cert_id = ari.certificate_id(pem)
            except ari.AriError as exc:
                logger.info("  %s → no ARI certificate ID: %s", rec["domain"], exc)
                continue
            new["ari_cert_id"] = cert_id

            days = rec["days_until_expiry"]
            if days is None or days <= threshold:
                continue  # the threshold rule already selects it; ARI could add nothing

            if directory_failed:
                continue
            try:
                if client is None:
                    client = make_client()
                    directory = client.get_directory()
                if "renewalInfo" not in directory:  # type: ignore[operator]
                    logger.info("CA directory has no renewalInfo — ARI not available")
                    directory_failed = True
                    continue
            except Exception as exc:
                logger.warning("ARI skipped — cannot read CA directory: %s", exc)
                directory_failed = True
                continue

            try:
                body = client.get_renewal_info(cert_id, directory)  # type: ignore[arg-type]
                start, end = ari.parse_suggested_window(body)
            except Exception as exc:
                logger.warning("  %s → ARI unavailable (%s) — threshold rule applies", rec["domain"], exc)
                continue

            point = ari.selection_point(start, end, cert_id)
            new["ari_window_start"] = start.isoformat()
            new["ari_window_end"] = end.isoformat()
            new["ari_selected"] = ari.is_selected(now, point)
            logger.info(
                "  %s → ARI window %s .. %s, selection point %s — %s",
                rec["domain"], start.isoformat(), end.isoformat(), point.isoformat(),
                "SELECTED" if new["ari_selected"] else "not yet",
            )

        return out


def renewal_info_fetcher(state: AgentState) -> dict:
    """Compatibility wrapper delegating to `RenewalInfoFetcherNode`."""
    return RenewalInfoFetcherNode().run(state)
