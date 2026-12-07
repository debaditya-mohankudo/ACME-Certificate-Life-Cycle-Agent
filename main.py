"""
ACME Certificate Lifecycle Agent — CLI entry point.

Usage:
  python main.py --once                 # Run one renewal cycle immediately
  python main.py --schedule             # Run on the configured schedule (default 06:00 UTC)
  python main.py --once --checkpoint    # Run with MemorySaver checkpointing
  python main.py --domains a.com b.com  # Override managed domains for this run
  python main.py --expiring  # Query-only: list domains within RENEWAL_THRESHOLD_DAYS of expiry (no renewals)
  python main.py --expiring-within 14 --json  # Query-only: explicit window, machine-readable output
  python main.py --domain-status my.local  # Query-only: print status for one or more domains (no renewals)
  python main.py --generate-test-cert example.com --days 90  # Generate self-signed test cert for 90 days

These CLI commands are read-only unless explicitly documented otherwise; in particular,
the --expiring and --domain-status options never perform certificate issuance,
renewal, revocation, or other state-changing operations.

The --generate-test-cert option generates a self-signed certificate (does not contact ACME servers).

Exit codes for --once and --revoke-cert (what cron, systemd timers and Kubernetes Jobs alert on):
  0  every due certificate renewed, or nothing was due
  1  the run could not start or crashed: invalid configuration, a bad
     command-line flag, no managed domains, a missing LLM key, or an
     unhandled exception
  2  the run finished but one or more domains failed to renew
     (failed_renewals is non-empty)
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Callable, NoReturn

from logger import logger as log

# Exit codes. Each has exactly one meaning, so a supervisor can tell "fix the
# config" (1) from "a renewal failed, look at the run" (2). argparse's own
# usage-error code is 2; _CliArgumentParser folds it into 1 so that 2 means
# only failed domains.
EXIT_OK = 0
EXIT_STARTUP_ERROR = 1
EXIT_DOMAINS_FAILED = 2


class _CliArgumentParser(argparse.ArgumentParser):
    """ArgumentParser whose usage errors exit EXIT_STARTUP_ERROR, not argparse's 2."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(EXIT_STARTUP_ERROR, f"{self.prog}: error: {message}\n")

CA_PROVIDER_CHOICES = [
    "digicert",
    "letsencrypt",
    "letsencrypt_staging",
    "zerossl",
    "sectigo",
    "custom",
]


def suppress_core_dumps() -> None:
    """Disable core dumps for this process.

    Domain private keys are generated and held in memory for the life of the
    process. A crash without this would let the OS write a core dump to disk
    containing that key material — a separate exposure path from a read bug
    like Heartbleed, and one fully within this codebase's control to close.
    Not available on Windows (no `resource` module); a no-op there is
    preferable to failing the whole process over a defense-in-depth measure.
    """
    try:
        import resource
    except ImportError:
        return

    try:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ValueError, OSError) as exc:
        log.warning("Could not disable core dumps: %s", exc)


# ── Agent runner ──────────────────────────────────────────────────────────────


def run_once(
    domains: list[str] | None = None,
    use_checkpoint: bool = False,
    settings: Any | None = None,
) -> dict:
    """Execute one full certificate lifecycle cycle and return final state."""
    from agent.graph import build_graph, initial_state
    import config

    effective_settings = settings or config.settings

    effective_domains = domains or effective_settings.MANAGED_DOMAINS
    if not effective_domains:
        log.error("No managed domains configured. Set MANAGED_DOMAINS in .env or pass --domains.")
        sys.exit(EXIT_STARTUP_ERROR)

    if not effective_settings.LLM_DISABLED:
        _required_keys = {"anthropic": effective_settings.ANTHROPIC_API_KEY, "openai": effective_settings.OPENAI_API_KEY}
        if effective_settings.LLM_PROVIDER in _required_keys and not _required_keys[effective_settings.LLM_PROVIDER]:
            log.error(
                "%s_API_KEY is not set for LLM_PROVIDER=%r. Add it to .env.",
                effective_settings.LLM_PROVIDER.upper(),
                effective_settings.LLM_PROVIDER,
            )
            sys.exit(EXIT_STARTUP_ERROR)

    log.info("Starting certificate lifecycle agent for %d domain(s): %s",
             len(effective_domains), ", ".join(effective_domains))

    graph = build_graph(use_checkpointing=use_checkpoint)
    state = initial_state(
        managed_domains=effective_domains,
        cert_store_path=effective_settings.CERT_STORE_PATH,
        account_key_path=effective_settings.ACCOUNT_KEY_PATH,
        renewal_threshold_days=effective_settings.RENEWAL_THRESHOLD_DAYS,
        max_retries=effective_settings.MAX_RETRIES,
        webroot_path=effective_settings.WEBROOT_PATH,
    )

    config = {"configurable": {"thread_id": "main"}} if use_checkpoint else None

    final_state = graph.invoke(state, config=config)

    completed = final_state.get("completed_renewals", [])
    failed = final_state.get("failed_renewals", [])
    log.info("Run complete — renewed: %s | failed: %s", completed or "none", failed or "none")

    return final_state


def run_revocation(
    domains: list[str],
    reason: int = 0,
    use_checkpoint: bool = False,
    settings: Any | None = None,
) -> dict:
    """Execute a certificate revocation run and return final state."""
    from agent.revocation_graph import build_revocation_graph, revocation_initial_state
    import config

    effective_settings = settings or config.settings

    # Validate reason code
    if reason not in {0, 1, 4, 5}:
        log.error("Invalid revocation reason %d. Must be one of: 0, 1, 4, 5", reason)
        sys.exit(1)

    if not domains:
        log.error("No domains specified for revocation.")
        sys.exit(1)

    # Warn about unmanaged domains (informational only)
    managed = set(effective_settings.MANAGED_DOMAINS)
    unmanaged = [d for d in domains if d not in managed]
    if unmanaged:
        log.warning("Revoking unmanaged domains: %s", ", ".join(unmanaged))

    log.info("Starting revocation run for %d domain(s): %s (reason=%d)",
             len(domains), ", ".join(domains), reason)

    graph = build_revocation_graph(use_checkpointing=use_checkpoint)
    state = revocation_initial_state(
        domains=domains,
        reason=reason,
        cert_store_path=effective_settings.CERT_STORE_PATH,
        account_key_path=effective_settings.ACCOUNT_KEY_PATH,
        max_retries=effective_settings.MAX_RETRIES,
    )

    config = {"configurable": {"thread_id": "revocation"}} if use_checkpoint else None

    final_state = graph.invoke(state, config=config)

    revoked = final_state.get("revoked_domains", [])
    failed = final_state.get("failed_revocations", [])
    log.info("Revocation run complete — revoked: %s | failed: %s", revoked or "none", failed or "none")

    return final_state


def plan_revocation(
    domains: list[str],
    reason: int,
    not_before: str | None,
    settings: Any | None = None,
) -> dict:
    """Write a pending revocation manifest and print its preview. Contacts no CA."""
    import config
    from datetime import datetime, timezone
    from storage import revocation_manifest as rm

    s = settings or config.settings
    now = datetime.now(timezone.utc)
    try:
        nb = rm.parse_not_before(not_before) if not_before else now
        manifest = rm.plan(s.REVOCATION_MANIFEST_PATH, s.CERT_STORE_PATH, domains, reason, nb, now)
    except rm.ManifestError as exc:
        log.error("Cannot plan revocation: %s", exc)
        sys.exit(EXIT_STARTUP_ERROR)

    print(f"Revocation manifest {manifest['id']} ({manifest['status']})")
    print(f"  reason:     {manifest['reason']}")
    print(f"  not before: {manifest['not_before']}")
    for d in manifest["domains"]:
        print(f"  - {d}  serial={manifest['serials'][d]}  expires={manifest['not_after'][d]}")
    print(f"  digest:     {manifest['digest']}")
    if manifest["status"] == rm.PENDING:
        print(
            f"Nothing will be revoked until approved:\n"
            f"  python main.py --approve-revocation {manifest['id']} --digest {manifest['digest']}"
        )
    return manifest


def approve_revocation(manifest_id: str, digest: str | None, settings: Any | None = None) -> dict:
    """Approve a pending manifest by echoing back the digest shown in its preview."""
    import config
    from datetime import datetime, timezone
    from storage import revocation_manifest as rm

    s = settings or config.settings
    try:
        if not digest:
            raise rm.ManifestError("--digest is required: copy it from the --plan-revocation preview")
        full_id = rm.find_unambiguous(s.REVOCATION_MANIFEST_PATH, manifest_id)
        manifest = rm.approve(s.REVOCATION_MANIFEST_PATH, full_id, digest, datetime.now(timezone.utc))
    except rm.ManifestError as exc:
        log.error("Cannot approve revocation: %s", exc)
        sys.exit(EXIT_STARTUP_ERROR)
    log.info("Approved revocation manifest %s (%d domain(s), not before %s)",
             manifest["id"], len(manifest["domains"]), manifest["not_before"])
    return manifest


def run_due_revocations(settings: Any | None = None, now: Any | None = None) -> list[dict]:
    """Execute approved manifests that are due, one at a time, in a fixed order.

    The scheduler never selects targets: it only carries out manifests an
    operator approved. Each manifest is run at most once, ever — "executing"
    is persisted before the first request, and a manifest left in any
    non-approved status is never retried here. Returns the manifests it
    touched; a manifest that did not fully succeed has status != "executed".
    """
    import config
    from datetime import datetime, timezone
    from storage import revocation_manifest as rm

    s = settings or config.settings
    now = now or datetime.now(timezone.utc)
    root = s.REVOCATION_MANIFEST_PATH
    touched: list[dict] = []

    for manifest in rm.list_manifests(root):
        if manifest.get("status") != rm.APPROVED:
            continue
        mid = manifest.get("id", "?")
        try:
            if not rm.integrity_ok(manifest):
                log.error("Revocation manifest %s does not match its digest; not executing", mid)
                manifest["status"] = rm.INVALID
            elif not rm.is_due(manifest, now):
                continue
            elif rm.is_expired(manifest, now):
                log.error("Revocation manifest %s expired (not before %s); not executing",
                          mid, manifest["not_before"])
                manifest["status"] = rm.EXPIRED
            else:
                stale = rm.serial_mismatches(manifest, s.CERT_STORE_PATH)
                if stale:
                    log.error("Revocation manifest %s is stale: certificate changed for %s; not executing",
                              mid, ", ".join(stale))
                    manifest["status"] = rm.STALE
                    manifest["outcome"] = {"stale_domains": stale}
                else:
                    _execute_manifest(manifest, s, root, now)
        except Exception as exc:  # one bad manifest must not stop the rest
            log.exception("Revocation manifest %s failed unexpectedly: %s", mid, exc)
            manifest["status"] = rm.FAILED
            manifest["outcome"] = {"error": str(exc)}
        rm.save(root, manifest)
        touched.append(manifest)
    return touched


def _execute_manifest(manifest: dict, s: Any, root: str, now: Any) -> None:
    from storage import revocation_manifest as rm

    manifest["status"] = rm.EXECUTING
    rm.save(root, manifest)  # persisted before any request reaches the CA
    log.info("Executing revocation manifest %s: %d domain(s), reason=%d",
             manifest["id"], len(manifest["domains"]), manifest["reason"])
    try:
        final_state = run_revocation(
            domains=manifest["domains"], reason=manifest["reason"], settings=s
        )
    except SystemExit:
        manifest["status"] = rm.FAILED
        manifest["outcome"] = {"error": "run_revocation refused to start"}
        return
    revoked = list(final_state.get("revoked_domains", []))
    failed = list(final_state.get("failed_revocations", []))
    manifest["outcome"] = {"revoked": revoked, "failed": failed}
    if failed and revoked:
        manifest["status"] = rm.PARTIAL
    elif failed or not revoked:
        manifest["status"] = rm.FAILED
    else:
        manifest["status"] = rm.EXECUTED


def run_scheduled(domains: list[str] | None = None, use_checkpoint: bool = False) -> None:
    """Run the agent on a recurring schedule."""
    import schedule
    import time
    from config import settings

    schedule_time = settings.SCHEDULE_TIME
    log.info("Scheduling daily certificate check at %s UTC", schedule_time)

    def job() -> None:
        log.info("Scheduled run triggered")
        try:
            run_once(domains=domains, use_checkpoint=use_checkpoint)
        except Exception as exc:
            log.exception("Scheduled run failed: %s", exc)
        # After renewal, in its own guard: a failed renewal must not skip
        # approved revocations, and vice versa. Executes only operator-approved
        # manifests (see storage/revocation_manifest.py).
        try:
            run_due_revocations()
        except (Exception, SystemExit) as exc:
            log.exception("Scheduled revocation run failed: %r", exc)

    schedule.every().day.at(schedule_time).do(job)

    log.info("Running initial check immediately...")
    job()

    log.info("Entering schedule loop — press Ctrl+C to stop")
    while True:
        schedule.run_pending()
        time.sleep(60)


def list_domains_expiring_within(
    days: int,
    domains: list[str] | None = None,
    settings: Any | None = None,
) -> list[str]:
    """Return domains whose current cert expires within `days` days."""
    import config
    from storage import filesystem as fs

    effective_settings = settings or config.settings

    effective_domains = domains or effective_settings.MANAGED_DOMAINS
    if not effective_domains:
        log.error("No managed domains configured. Set MANAGED_DOMAINS in .env or pass --domains.")
        sys.exit(1)

    expiring: list[tuple[str, int]] = []
    for domain in effective_domains:
        pem = fs.read_cert_pem(effective_settings.CERT_STORE_PATH, domain)
        if pem is None:
            continue
        try:
            expiry = fs.parse_expiry(pem)
            days_until_expiry = fs.days_until_expiry(expiry)
            if days_until_expiry <= days:
                expiring.append((domain, days_until_expiry))
        except Exception as exc:
            log.warning("Skipping %s: failed to parse cert expiry: %s", domain, exc)

    expiring.sort(key=lambda item: item[1])
    return [domain for domain, _ in expiring]


def generate_test_cert(
    domain: str,
    days: int = 30,
) -> None:
    """Generate a self-signed test certificate for a domain."""
    import config
    from pathlib import Path
    from scripts.generate_test_cert import generate_self_signed_cert
    from storage.filesystem import sanitize_domain_for_path
    
    if not domain:
        log.error("Domain is required for test certificate generation.")
        sys.exit(1)
    
    if days < 1 or days > 3650:
        log.error("Days must be between 1 and 3650.")
        sys.exit(1)
    
    try:
        safe_domain = sanitize_domain_for_path(domain)
        cert_path = Path(config.settings.CERT_STORE_PATH) / safe_domain / "cert.pem"
        key_path = Path(config.settings.CERT_STORE_PATH) / safe_domain / "privkey.pem"
        generate_self_signed_cert(
            domain=domain,
            validity_days=days,
        )
        log.info(
            "Test certificate generated successfully.\n"
            "  Domain: %s\n"
            "  Validity: %d days\n"
            "  Cert: %s\n"
            "  Key: %s",
            domain,
            days,
            cert_path,
            key_path,
        )
    except Exception as exc:
        log.error("Failed to generate test certificate: %s", exc)
        sys.exit(1)


def get_domain_statuses(
    domains: list[str],
    settings: Any | None = None,
) -> list[dict[str, str | int | bool | None]]:
    """Return certificate status details for one or more domains."""
    import config
    from storage import filesystem as fs

    effective_settings = settings or config.settings

    if not domains:
        log.error("No domains provided for status lookup.")
        sys.exit(1)

    statuses: list[dict[str, str | int | bool | None]] = []
    for domain in domains:
        pem = fs.read_cert_pem(effective_settings.CERT_STORE_PATH, domain)
        if pem is None:
            statuses.append(
                {
                    "domain": domain,
                    "cert_found": False,
                    "status": "missing",
                    "expires_at": None,
                    "days_until_expiry": None,
                    "expired": None,
                    "issuer": None,
                }
            )
            continue

        try:
            expiry = fs.parse_expiry(pem)
            days_until_expiry = fs.days_until_expiry(expiry)
            if days_until_expiry < 0:
                status = "expired"
            elif days_until_expiry < effective_settings.RENEWAL_THRESHOLD_DAYS:
                status = "expiring_soon"
            else:
                status = "valid"

            try:
                issuer = fs.parse_issuer(pem)
            except Exception:
                # Issuer is display-only — an unparseable issuer field must
                # not fail a status lookup that otherwise succeeded.
                issuer = None

            statuses.append(
                {
                    "domain": domain,
                    "cert_found": True,
                    "status": status,
                    "expires_at": expiry.isoformat(),
                    "days_until_expiry": days_until_expiry,
                    "expired": days_until_expiry < 0,
                    "issuer": issuer,
                }
            )
        except Exception as exc:
            statuses.append(
                {
                    "domain": domain,
                    "cert_found": True,
                    "status": "parse_error",
                    "expires_at": None,
                    "days_until_expiry": None,
                    "expired": None,
                    "issuer": None,
                }
            )
            log.warning("Failed to parse cert expiry for %s: %s", domain, exc)

    return statuses


def parse_optional_keys(tokens: list[str]) -> dict[str, str]:
    """Parse ``KEY:VALUE`` CLI tokens into a dict.

    Splits each token on the first ``:``; rejects tokens with no colon or an
    empty key as a parse error (fail fast, before any settings/network work).
    Whitelist/`"csr"` validation happens later, in config.Settings.
    """
    parsed: dict[str, str] = {}
    for token in tokens:
        if ":" not in token:
            raise ValueError(f"--optional-keys token {token!r} is missing ':' (expected KEY:VALUE)")
        key, _, value = token.partition(":")
        if not key:
            raise ValueError(f"--optional-keys token {token!r} has an empty key")
        parsed[key] = value
    return parsed


def build_settings_from_override(
    ca_provider: str | None = None,
    acme_directory_url: str | None = None,
    optional_finalize_params: dict[str, str] | None = None,
    base_settings: Any | None = None,
) -> Any:
    """Build an explicit Settings object from base settings plus optional overrides."""
    import config

    effective_base = base_settings or config.settings
    if not ca_provider and not acme_directory_url and not optional_finalize_params:
        return effective_base

    data = effective_base.model_dump()
    if ca_provider is not None:
        data["CA_PROVIDER"] = ca_provider
    if acme_directory_url is not None:
        data["ACME_DIRECTORY_URL"] = acme_directory_url
    if optional_finalize_params:
        data["OPTIONAL_FINALIZE_PARAMS"] = optional_finalize_params

    return config.Settings(**data)


def apply_runtime_settings_overrides(
    ca_provider: str | None = None,
    acme_directory_url: str | None = None,
    optional_finalize_params: dict[str, str] | None = None,
) -> None:
    """Apply one-shot CLI settings overrides by replacing the settings singleton."""
    if not ca_provider and not acme_directory_url and not optional_finalize_params:
        return

    import config

    config.settings = build_settings_from_override(
        ca_provider=ca_provider,
        acme_directory_url=acme_directory_url,
        optional_finalize_params=optional_finalize_params,
        base_settings=config.settings,
    )

    log.info(
        "Applied runtime config override: CA_PROVIDER=%s ACME_DIRECTORY_URL=%s OPTIONAL_FINALIZE_PARAMS=%s",
        config.settings.CA_PROVIDER,
        config.settings.ACME_DIRECTORY_URL,
        sorted(config.settings.OPTIONAL_FINALIZE_PARAMS) if optional_finalize_params else "{}",
    )


# ── CLI ───────────────────────────────────────────────────────────────────────


def _positive_int(value: str) -> int:
    """argparse type for day windows: an integer >= 1 (0 or negative is a usage error)."""
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid int value: {value!r}") from None
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {number}")
    return number


def main() -> None:
    suppress_core_dumps()

    parser = _CliArgumentParser(
        description="ACME Certificate Lifecycle Agent",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python main.py --once
  python main.py --schedule
  python main.py --once --domains api.example.com shop.example.com
  python main.py --once --ca-provider custom --acme-directory-url https://localhost:14000/dir
  python main.py --once --checkpoint
  python main.py --expiring
  python main.py --expiring-within 14 --json
  python main.py --domain-status my.local api.example.com
  python main.py --revoke-cert example.com api.example.com
  python main.py --revoke-cert example.com --reason 4
  python main.py --plan-revocation a.example.com b.example.com --reason 4 --not-before 2026-12-09T02:00:00Z
  python main.py --approve-revocation <id> --digest <sha256 from the plan>
  python main.py --run-revocations

Exit codes (--once and --revoke-cert):
  0  all due certificates renewed (or revoked), or nothing was due
  1  configuration, command-line or startup error, or an unhandled crash
  2  one or more domains failed to renew (or to revoke)
        """,
    )
    # One primary action per invocation. Before this group, `--once
    # --domain-status x` ran only the query (registry order) and exited 0,
    # silently skipping the renewal the operator asked for.
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        "--once",
        action="store_true",
        help="Run one renewal cycle immediately and exit",
    )
    actions.add_argument(
        "--schedule",
        action="store_true",
        help="Run on the configured daily schedule (SCHEDULE_TIME in .env)",
    )
    actions.add_argument(
        "--tui",
        action="store_true",
        help="Launch the interactive terminal UI (requires: uv sync --extra tui)",
    )
    actions.add_argument(
        "--revoke-cert",
        nargs="+",
        metavar="DOMAIN",
        help="Revoke certificates for one or more domains",
    )
    actions.add_argument(
        "--plan-revocation",
        nargs="+",
        metavar="DOMAIN",
        help="Preview and store a PENDING revocation manifest for later scheduled "
             "execution (contacts no CA). Use --reason and --not-before",
    )
    actions.add_argument(
        "--approve-revocation",
        metavar="ID",
        help="Approve a pending manifest; requires --digest from its preview",
    )
    actions.add_argument(
        "--run-revocations",
        action="store_true",
        help="Execute approved manifests that are due, then exit (--schedule does this daily)",
    )
    parser.add_argument(
        "--digest",
        metavar="SHA256",
        help="Manifest digest shown by --plan-revocation (with --approve-revocation)",
    )
    parser.add_argument(
        "--not-before",
        dest="not_before",
        metavar="ISO8601",
        help="Earliest time a planned revocation may run, with timezone, e.g. 2026-12-09T02:00:00Z (default: now)",
    )
    parser.add_argument(
        "--reason",
        type=int,
        default=0,
        metavar="CODE",
        help="RFC 5280 revocation reason code (default: 0=unspecified; also: 1=keyCompromise, 4=superseded, 5=cessationOfOperation)",
    )
    parser.add_argument(
        "--domains",
        nargs="+",
        metavar="DOMAIN",
        help="Override managed domains for renewal run",
    )
    parser.add_argument(
        "--checkpoint",
        action="store_true",
        help="Enable MemorySaver checkpointing for resumable runs",
    )
    actions.add_argument(
        "--expiring",
        action="store_true",
        help="Print domains whose certificates are within the renewal threshold "
             "(RENEWAL_THRESHOLD_DAYS) of expiry; query-only",
    )
    actions.add_argument(
        "--expiring-within",
        dest="expiring_within",
        type=_positive_int,
        metavar="N",
        help="Print domains whose certificates expire within N days (N >= 1); "
             "query-only. Unlike --expiring, the window is explicit, not "
             "RENEWAL_THRESHOLD_DAYS",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="With --expiring, --expiring-in-30-days or --expiring-within: print one "
             "JSON object {\"domains\": [...], \"within_days\": N} instead of "
             "plain lines",
    )
    actions.add_argument(
        "--expiring-in-30-days",
        dest="expiring_in_30_days",
        action="store_true",
        help="Deprecated alias for --expiring (uses RENEWAL_THRESHOLD_DAYS, not a fixed 30)",
    )
    actions.add_argument(
        "--domain-status",
        nargs="+",
        metavar="DOMAIN",
        help="Print certificate status details for one or more domains",
    )
    parser.add_argument(
        "--ca-provider",
        choices=CA_PROVIDER_CHOICES,
        help="Override CA provider for this process only",
    )
    parser.add_argument(
        "--acme-directory-url",
        metavar="URL",
        help="Override ACME directory URL for this process only (typically with --ca-provider custom)",
    )
    parser.add_argument(
        "--optional-keys",
        nargs="+",
        metavar="KEY:VALUE",
        help="Extra CA-specific finalize params as key:value pairs, "
             "validated against the current CA's whitelist",
    )
    actions.add_argument(
        "--generate-test-cert",
        metavar="DOMAIN",
        help="Generate a self-signed test certificate for the specified domain",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=30,
        metavar="N",
        help="Validity period in days for generated test certificate (default: 30; range: 1-3650)",
    )

    args = parser.parse_args()

    def _has_selected_action(parsed_args: argparse.Namespace) -> bool:
        """Return True if at least one primary CLI action flag was provided."""
        return (
            parsed_args.once
            or parsed_args.schedule
            or parsed_args.tui
            or parsed_args.revoke_cert
            or bool(parsed_args.plan_revocation)
            or bool(parsed_args.approve_revocation)
            or parsed_args.run_revocations
            or parsed_args.expiring
            or parsed_args.expiring_within is not None
            or parsed_args.expiring_in_30_days
            or bool(parsed_args.domain_status)
            or bool(parsed_args.generate_test_cert)
        )

    if not _has_selected_action(args):
        parser.print_help()
        sys.exit(EXIT_STARTUP_ERROR)

    # --json only shapes the expiring queries; accepting it elsewhere would be
    # a silently ignored flag.
    if args.json and not (
        args.expiring or args.expiring_within is not None or args.expiring_in_30_days
    ):
        parser.error("--json applies only to --expiring and --expiring-within")

    optional_finalize_params = None
    if args.optional_keys:
        try:
            optional_finalize_params = parse_optional_keys(args.optional_keys)
        except ValueError as exc:
            parser.error(str(exc))

    try:
        apply_runtime_settings_overrides(
            ca_provider=args.ca_provider,
            acme_directory_url=args.acme_directory_url,
            optional_finalize_params=optional_finalize_params,
        )
    except ValueError as exc:
        parser.error(str(exc))

    # ── Command registry for CLI dispatch ────────────────────────────────────
    
    def cmd_domain_status() -> None:
        """Handler: print certificate status for specified domains."""
        statuses = get_domain_statuses(args.domain_status)
        for item in statuses:
            print(json.dumps(item, sort_keys=True))

    def cmd_expiring() -> None:
        """Handler: list domains within the renewal threshold of expiry."""
        import config

        if args.expiring_in_30_days:
            log.warning("--expiring-in-30-days is deprecated; use --expiring")
        if args.expiring_within is not None:
            days = args.expiring_within
        else:
            # The scanner renews when days < RENEWAL_THRESHOLD_DAYS while the
            # query window is inclusive (days <= N), so the threshold form
            # queries threshold - 1 to list exactly what the planner renews.
            days = config.settings.RENEWAL_THRESHOLD_DAYS - 1
        expiring_domains = list_domains_expiring_within(days=days, domains=args.domains)
        if args.json:
            print(json.dumps({"domains": expiring_domains, "within_days": days}, sort_keys=True))
        elif expiring_domains:
            print("\n".join(expiring_domains))
        else:
            print(f"No domains expiring within {days} days.")
    
    def cmd_generate_test_cert() -> None:
        """Handler: generate a self-signed test certificate."""
        generate_test_cert(domain=args.generate_test_cert, days=args.days)
    
    def cmd_revoke_cert() -> None:
        """Handler: revoke one or more certificates.

        Like cmd_once, the exit code is decided here and nowhere else:
        run_revocation also serves the MCP server, which needs the final
        state back. A leaked key that is still trusted must not look like
        success, so any failed_revocations exits EXIT_DOMAINS_FAILED.
        """
        final_state = run_revocation(
            domains=args.revoke_cert, reason=args.reason, use_checkpoint=args.checkpoint
        )
        if final_state.get("failed_revocations"):
            sys.exit(EXIT_DOMAINS_FAILED)
    
    def cmd_plan_revocation() -> None:
        """Handler: store a pending revocation manifest and print its preview."""
        plan_revocation(args.plan_revocation, args.reason, args.not_before)

    def cmd_approve_revocation() -> None:
        """Handler: approve a pending revocation manifest."""
        approve_revocation(args.approve_revocation, args.digest)

    def cmd_run_revocations() -> None:
        """Handler: run due approved manifests; exit 2 unless all fully succeeded."""
        touched = run_due_revocations()
        if any(m["status"] != "executed" for m in touched):
            sys.exit(EXIT_DOMAINS_FAILED)

    def cmd_once() -> None:
        """Handler: run one renewal cycle immediately.

        The exit code is decided here and nowhere else. run_once is also
        called by the scheduler and the MCP server, which need the final state
        back rather than a SystemExit, so it never exits on a failed domain.
        A clean run returns normally (exit 0).
        """
        final_state = run_once(domains=args.domains, use_checkpoint=args.checkpoint)
        if final_state.get("failed_renewals"):
            sys.exit(EXIT_DOMAINS_FAILED)
    
    def cmd_schedule() -> None:
        """Handler: run on a recurring daily schedule."""
        run_scheduled(domains=args.domains, use_checkpoint=args.checkpoint)

    def cmd_tui() -> None:
        """Handler: launch the interactive terminal UI."""
        try:
            from tui.app import AcmeTuiApp
        except ImportError as exc:
            log.error(
                "The TUI requires the 'tui' extra. Install it with: "
                "uv sync --extra tui (%s)",
                exc,
            )
            sys.exit(1)
        AcmeTuiApp().run()

    # ── Registry: maps CLI action to handler function ────────────────────────
    command_registry: dict[str, tuple[bool, Callable[[], None]]] = {
        "domain_status": (bool(args.domain_status), cmd_domain_status),
        "expiring": (
            args.expiring
            or args.expiring_within is not None
            or args.expiring_in_30_days,
            cmd_expiring,
        ),
        "generate_test_cert": (bool(args.generate_test_cert), cmd_generate_test_cert),
        "revoke_cert": (bool(args.revoke_cert), cmd_revoke_cert),
        "plan_revocation": (bool(args.plan_revocation), cmd_plan_revocation),
        "approve_revocation": (bool(args.approve_revocation), cmd_approve_revocation),
        "run_revocations": (args.run_revocations, cmd_run_revocations),
        "once": (args.once, cmd_once),
        "schedule": (args.schedule, cmd_schedule),
        "tui": (args.tui, cmd_tui),
    }
    
    # ── Execute first matching command ────────────────────────────────────────
    for _, (is_selected, handler) in command_registry.items():
        if is_selected:
            handler()
            break


if __name__ == "__main__":
    main()
