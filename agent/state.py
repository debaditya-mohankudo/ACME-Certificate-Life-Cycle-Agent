"""
Agent state definition for the ACME certificate lifecycle agent.

Key design decisions vs. the original plan:
  - AcmeOrder uses List fields (auth_urls, challenge_urls, etc.) to support
    multi-domain SAN certificates where each domain gets its own authorization.
  - acme_account_key is NOT stored in state (security: would leak into
    LangSmith traces).  The account key is loaded from disk by the account
    node and passed through a secure side-channel (the key path is in state).
  - retry_delay_seconds is included for exponential-backoff logic.
  - cert_metadata stores per-domain metadata dicts populated by storage_manager.
"""
from __future__ import annotations

from typing import Annotated, Dict, List, Optional

from langgraph.graph.message import add_messages
from typing_extensions import NotRequired, TypedDict

try:
    from langchain_core.messages import BaseMessage as _BaseMessage
except ImportError:
    _BaseMessage = dict  # type: ignore[assignment,misc]


class CertRecord(TypedDict):
    domain: str
    cert_path: Optional[str]             # Path to existing cert.pem (None if not found)
    key_path: Optional[str]              # Path to privkey.pem
    expiry_date: Optional[str]           # ISO-8601 UTC string parsed from cert
    days_until_expiry: Optional[int]     # Computed at scan time
    needs_renewal: bool                  # True when <= renewal_threshold_days remain
    detected_ca_provider: Optional[str]  # CA that issued the existing cert (advisory)
    # ── ARI (RFC 9773), written only by renewal_info_fetcher; absent = no ARI signal ──
    ari_cert_id: NotRequired[Optional[str]]       # RFC 9773 §4.1 ID, computed offline from cert.pem
    ari_window_start: NotRequired[Optional[str]]  # CA's suggestedWindow start, ISO-8601 UTC
    ari_window_end: NotRequired[Optional[str]]    # CA's suggestedWindow end, ISO-8601 UTC
    ari_selected: NotRequired[bool]               # True when now >= the deterministic point in the window


class AcmeOrder(TypedDict):
    """
    Represents one ACME order, potentially covering multiple domains (SANs).

    For a single-domain order:
      auth_urls       = [one auth url]
      challenge_urls  = [one challenge url]
      challenge_tokens = [one token]
      key_authorizations = [one key auth string]

    For a multi-domain SAN order, all lists are parallel (same length).

    DNS-01 fields (populated when HTTP_CHALLENGE_MODE="dns", else empty lists):
      auth_domains    = domain string per authorization (e.g. "api.example.com")
      dns_txt_values  = base64url(SHA-256(key_auth)) per domain
    """
    order_url: str
    status: str                       # pending | ready | processing | valid | invalid
    auth_urls: List[str]              # One per identifier (domain)
    challenge_urls: List[str]         # Challenge URL per authorization
    challenge_tokens: List[str]       # Token per authorization
    key_authorizations: List[str]     # token + "." + thumbprint per authorization
    finalize_url: str
    certificate_url: Optional[str]    # Set after order is valid
    auth_domains: List[str]           # Domain string per authorization (for DNS-01)
    dns_txt_values: List[str]         # base64url(SHA-256(key_auth)) per domain; [] for HTTP-01


class AgentState(TypedDict):
    # ── Configuration ──────────────────────────────────────────────────────
    managed_domains: List[str]
    renewal_threshold_days: int
    cert_store_path: str
    account_key_path: str             # Path to account private key on disk
    webroot_path: Optional[str]

    # ── Scan results ───────────────────────────────────────────────────────
    cert_records: List[CertRecord]
    pending_renewals: List[str]       # Domains needing renewal, ordered by urgency

    # ── Active ACME flow ───────────────────────────────────────────────────
    current_domain: Optional[str]
    current_order: Optional[AcmeOrder]
    acme_account_url: Optional[str]   # Cached after first registration
    current_nonce: Optional[str]      # Last-used ACME nonce (refreshed each request)

    # ── Planning and error handling ────────────────────────────────────────
    messages: Annotated[List[_BaseMessage], add_messages]
    renewal_plan: Optional[str]       # Human-readable summary of the renewal plan
    error_analysis: Optional[str]     # Human-readable failure summary (prose, not JSON — read error_action for routing)
    error_action: Optional[str]       # "retry" | "skip" | "abort" — set by error_handler, read directly by error_action_router
    failure_kind: Optional[str]       # None | "retryable" | "non_retryable" — set by agent/nodes/failure_boundary.py on a per-domain failure, cleared by error_handler

    # ── Progress tracking ──────────────────────────────────────────────────
    completed_renewals: List[str]
    failed_renewals: List[str]
    error_log: List[str]
    retry_count: int
    retry_delay_seconds: int          # Current delay; doubles on each retry
    retry_not_before: Optional[float] # Unix timestamp set by error_handler; retry_scheduler waits until this
    max_retries: int

    # ── Per-domain metadata ────────────────────────────────────────────────
    cert_metadata: Dict[str, dict]    # domain → metadata dict from storage_manager

    # ── Revocation flow ────────────────────────────────────────────────────
    revocation_targets: List[str]            # domains queued for revocation
    current_revocation_domain: Optional[str] # domain being revoked right now
    revocation_reason: int                   # RFC 5280: 0=unspecified,1=keyCompromise,4=superseded,5=cessation
    revoked_domains: List[str]               # successfully revoked
    failed_revocations: List[str]            # domains that failed revocation
