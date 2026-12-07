"""
order_initializer node — POST /newOrder for the current domain, then fetch
all authorizations to collect challenge tokens (HTTP-01 or DNS-01).

RFC 8555 §7.4: POST /newOrder returns an order object with authorization URLs.
RFC 8555 §7.5: each authorization URL is fetched (POST-as-GET) to retrieve the
challenge objects for the configured challenge type (http-01 per §8.3, dns-01
per §8.4).
"""
from __future__ import annotations

import config


from acme import jws as jwslib
from acme.client import make_client
from acme.dns_challenge import compute_dns_txt_value
from agent.nodes.failure_boundary import domain_failure
from agent.state import AgentState, AcmeOrder

from logger import logger


class OrderInitializerNode:
    """Callable order initializer implementation."""

    def __call__(self, state: AgentState) -> dict:
        return self.run(state)

    def run(self, state: AgentState) -> dict:
        """
        Creates an ACME order for state["current_domain"] and populates
        state["current_order"] with authorization and challenge details.

        Returns updates to: current_order, current_nonce. On a failure it can
        see without raising (no authorizations, no usable challenge) it returns
        domain_failure(); exceptions are turned into one by FailureBoundary.
        """
        domain = state["current_domain"]
        account_url = state["acme_account_url"]
        account_key_path = state["account_key_path"]
        nonce = state["current_nonce"]

        logger.info("Creating ACME order for %s", domain)

        account_key = jwslib.load_account_key(account_key_path)
        client = make_client()
        directory = client.get_directory()

        if not nonce:
            nonce = client.get_nonce(directory)

        # RFC 9773 §5: name the certificate being replaced, only when there is one.
        replaces = next(
            (r.get("ari_cert_id") for r in state.get("cert_records", []) if r["domain"] == domain),
            None,
        )

        order_body, order_url, nonce = client.create_order(
            domains=[domain],
            account_key=account_key,
            account_url=account_url,
            nonce=nonce,
            directory=directory,
            replaces=replaces,
        )

        auth_urls: list[str] = order_body.get("authorizations", [])
        if not auth_urls:
            # RFC 8555 §7.1.3: an order carries one authorization per
            # identifier. None means nothing could be validated, and the
            # verifier's loop would vacuously mark the order "ready".
            return domain_failure(
                state, f"Order for {domain} has no authorizations ({order_url})", retryable=False,
            )
        challenge_urls: list[str] = []
        challenge_tokens: list[str] = []
        key_authorizations: list[str] = []
        auth_domains: list[str] = []
        dns_txt_values: list[str] = []
        thumbprint = jwslib.compute_jwk_thumbprint(account_key)

        challenge_type = "dns-01" if config.settings.HTTP_CHALLENGE_MODE == "dns" else "http-01"

        for auth_url in auth_urls:
            authz = client.get_authorization(auth_url, account_key, account_url)
            auth_domain = authz.get("identifier", {}).get("value", "")
            auth_domains.append(auth_domain)

            challenge_obj = next(
                (c for c in authz.get("challenges", []) if c.get("type") == challenge_type),
                None,
            )
            if challenge_obj is None:
                # A domain failure, never a silent return: the CA's offer is
                # deterministic, so retrying only re-orders (task:2f27cd6c).
                return domain_failure(
                    state,
                    f"No {challenge_type} challenge found for {domain} in authorization {auth_url}",
                    retryable=False,
                )

            token = challenge_obj["token"]
            key_auth = f"{token}.{thumbprint}"
            challenge_urls.append(challenge_obj["url"])
            challenge_tokens.append(token)
            key_authorizations.append(key_auth)

            if config.settings.HTTP_CHALLENGE_MODE == "dns":
                dns_txt_values.append(compute_dns_txt_value(key_auth))

        current_order: AcmeOrder = {
            "order_url": order_url,
            "status": order_body.get("status", "pending"),
            "auth_urls": auth_urls,
            "challenge_urls": challenge_urls,
            "challenge_tokens": challenge_tokens,
            "key_authorizations": key_authorizations,
            "finalize_url": order_body.get("finalize", ""),
            "certificate_url": None,
            "auth_domains": auth_domains,
            "dns_txt_values": dns_txt_values,
        }

        logger.info("Order created for %s — %d authorization(s)", domain, len(auth_urls))
        return {
            "current_order": current_order,
            "current_nonce": nonce,
        }


def order_initializer(state: AgentState) -> dict:
    """Compatibility wrapper delegating to `OrderInitializerNode`."""
    return OrderInitializerNode().run(state)
