"""
csr_generator node — generate a private key (RSA or ECC, per settings) and CSR
for the current domain, staging the key PEM under certs/.staging/<domain>/
with atomic writes. The live certs/<domain>/privkey.pem is never touched here:
storage_manager publishes the staged key together with the new certificate
(task:fc923093).

The CSR is DER-encoded (RFC 8555 §7.4 requires DER for POST /finalize) and
stored as a hex string in AgentState so it can be serialised safely through
LangGraph checkpoints.  The private key never enters state.
"""
from __future__ import annotations

import config
from acme.crypto import create_csr, generate_ec_key, generate_rsa_key, private_key_to_pem
from agent.nodes.failure_boundary import domain_failure
from agent.state import AgentState
from storage.filesystem import write_staged_key

from logger import logger


class CsrGeneratorNode:
    """Callable CSR generator implementation."""

    def __call__(self, state: AgentState) -> dict:
        return self.run(state)

    def run(self, state: AgentState) -> dict:
        """
        Generate a domain private key and CSR.

        Stages privkey.pem (mode 0o600) under certs/.staging/<domain>/ so
        storage_manager can publish it with the certificate after
        finalization. A failure anywhere after this leaves the live key and
        certificate untouched.

        Returns updates to: current_order (csr_der stored as hex in state),
                            error_log on failure.
        """
        domain = state["current_domain"]
        if not domain:
            return domain_failure(state, "csr_generator called with no current_domain", retryable=False)
        cert_store_path = state["cert_store_path"]

        key_type = config.settings.KEY_TYPE
        if key_type == "ecc":
            curve_name = config.settings.ECC_CURVE
            logger.info("Generating ECC (%s) key and CSR for %s", curve_name, domain)
            domain_key = generate_ec_key(curve_name=curve_name)
        else:
            key_size = config.settings.DOMAIN_KEY_SIZE
            logger.info("Generating RSA-%d key and CSR for %s", key_size, domain)
            domain_key = generate_rsa_key(key_size=key_size)
        csr_der = create_csr(domain_key, domain)

        # Staged only once the CSR exists, so a create_csr failure writes nothing.
        key_path = write_staged_key(cert_store_path, domain, private_key_to_pem(domain_key))
        logger.info("Private key staged at %s", key_path)

        order = state.get("current_order") or {}
        updated_order = {**order, "csr_der_hex": csr_der.hex()}

        return {"current_order": updated_order}


def csr_generator(state: AgentState) -> dict:
    """Compatibility wrapper delegating to `CsrGeneratorNode`."""
    return CsrGeneratorNode().run(state)
