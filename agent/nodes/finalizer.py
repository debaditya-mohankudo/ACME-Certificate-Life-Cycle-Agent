"""
order_finalizer + cert_downloader nodes.

order_finalizer  — POST CSR to /finalize, poll until certificate URL is ready.
                   RFC 8555 §7.4: payload is {"csr": base64url(DER-CSR)};
                   CA transitions order to "valid" when certificate is issued.
cert_downloader  — POST-as-GET the certificate URL, return full PEM chain.
                   RFC 8555 §7.4.2: certificate URL is stable; re-downloading
                   returns the same certificate (replay-safe).
"""
from __future__ import annotations

from acme import jws as jwslib
from acme.client import AcmeError, make_client
from agent.nodes.failure_boundary import domain_failure
from agent.state import AgentState
from logger import logger


class OrderFinalizerNode:
    """Callable order finalizer implementation."""

    def __call__(self, state: AgentState) -> dict:
        return self.run(state)

    def run(self, state: AgentState) -> dict:
        domain = state["current_domain"]
        order = state.get("current_order") or {}
        account_key = jwslib.load_account_key(state["account_key_path"])
        account_url = state["acme_account_url"]
        nonce = state.get("current_nonce", "")

        csr_hex = order.get("csr_der_hex", "")
        if not csr_hex:
            return domain_failure(state, f"order_finalizer: no CSR found in state for {domain}", retryable=False)

        csr_der = bytes.fromhex(csr_hex)
        finalize_url = order["finalize_url"]
        order_url = order["order_url"]

        client = make_client()
        directory = client.get_directory()
        if not nonce:
            nonce = client.get_nonce(directory)

        logger.info("Finalizing order for %s — submitting CSR", domain)
        try:
            _, nonce = client.finalize_order(finalize_url, csr_der, account_key, account_url, nonce)
            cert_url = client.poll_order_for_certificate(order_url, account_key, account_url)
        except Exception as exc:  # noqa: BLE001
            # Once the finalize POST is sent the CA may issue even though we
            # saw an error, and a retry would re-order and issue a duplicate,
            # so any failure here is non-retryable (task:2f27cd6c).
            return {
                **domain_failure(
                    state, f"Finalization failed for {domain}: {type(exc).__name__}: {exc}", retryable=False,
                ),
                "current_order": {**order, "status": "invalid"},
            }

        logger.info("Certificate URL ready for %s: %s", domain, cert_url)
        updated_order = {**order, "status": "valid", "certificate_url": cert_url}
        return {
            "current_order": updated_order,
            "current_nonce": nonce,
        }


class CertDownloaderNode:
    """Callable certificate downloader implementation."""

    def __call__(self, state: AgentState) -> dict:
        return self.run(state)

    def run(self, state: AgentState) -> dict:
        domain = state["current_domain"]
        order = state.get("current_order") or {}
        cert_url = order.get("certificate_url", "")

        if not cert_url:
            return domain_failure(
                state, f"cert_downloader: no certificate_url in state for {domain}", retryable=False,
            )

        account_key = jwslib.load_account_key(state["account_key_path"])
        account_url = state["acme_account_url"]
        nonce = state.get("current_nonce", "")

        client = make_client()
        directory = client.get_directory()
        if not nonce:
            nonce = client.get_nonce(directory)

        logger.info("Downloading certificate for %s", domain)
        try:
            full_chain_pem, nonce = client.download_certificate(cert_url, account_key, account_url, nonce)
        except AcmeError as exc:
            # Post-issuance: never retried (a retry re-orders). Re-downloading
            # from the stable certificate URL would be the only safe retry.
            return domain_failure(state, f"Certificate download failed for {domain}: {exc}", retryable=False)

        logger.info("Downloaded %d bytes of PEM for %s", len(full_chain_pem), domain)
        updated_order = {**order, "full_chain_pem": full_chain_pem}
        return {
            "current_order": updated_order,
            "current_nonce": nonce,
        }


def order_finalizer(state: AgentState) -> dict:
    """Compatibility wrapper delegating to `OrderFinalizerNode`."""
    return OrderFinalizerNode().run(state)


def cert_downloader(state: AgentState) -> dict:
    """Compatibility wrapper delegating to `CertDownloaderNode`."""
    return CertDownloaderNode().run(state)
