"""
Regression tests for task:2f27cd6c: a failure in one domain fails that domain
only. It never aborts the run, and it never routes to the success path.

Before the fix (reproduced at 8e8b76b):
  - order_initializer raising ConnectionError for a.test made graph.invoke
    raise; b.test was never ordered.
  - order_initializer returning "no challenge found" for a.test sent it down
    the success path: csr_generator wrote certs/a.test/privkey.pem, then
    order_finalizer raised KeyError 'finalize_url'; b.test was never ordered.

The real build_graph, routers, failure boundary, error_handler,
pick_next_domain and retry_scheduler run. Only I/O is faked.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import requests

import agent.graph as graph_module
import agent.nodes.retry_scheduler as retry_scheduler_module
import config
from agent.nodes import challenge as challenge_module
from agent.nodes import order as order_module
from agent.nodes import registry
from agent.nodes.csr import CsrGeneratorNode
from agent.nodes.error_handler import ErrorHandlerNode
from agent.nodes.failure_boundary import (
    NON_RETRYABLE,
    RETRYABLE,
    FailureBoundary,
    redact,
)
from agent.nodes.order import OrderInitializerNode

FAILING = "a.test"
OTHER = "b.test"
DOMAINS = [FAILING, OTHER]
MAX_RETRIES = 2

PEM = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASC\n-----END PRIVATE KEY-----"


def _fake(fn):
    class _Node:
        def __call__(self, state):
            return fn(state)

    return _Node


@pytest.fixture
def harness(monkeypatch, tmp_path):
    """
    Wire a graph whose nodes all succeed unless a test overrides them.

    Returns (install, run, attempts): install(name, node_cls) overrides one
    node, run() -> (final_state, attempts, reporter_calls), and attempts is
    the list every order_initializer fake appends the domain it ordered to.
    """
    attempts: list[str] = []
    reported: list[dict] = []

    def scanner(s):
        return {"cert_records": [
            {"domain": d, "days_until_expiry": None, "expiry_date": None}
            for d in s["managed_domains"]
        ]}

    def order(s):
        attempts.append(s["current_domain"])
        return {"current_order": {"status": "pending", "order_url": "o", "finalize_url": "f"}}

    def store(s):
        return {"completed_renewals": s["completed_renewals"] + [s["current_domain"]]}

    def reporter(s):
        reported.append(dict(s))
        return {}

    nodes = {
        "certificate_scanner": _fake(scanner),
        "acme_account_setup": _fake(lambda s: {"acme_account_url": "https://ca/acct/1"}),
        "order_initializer": _fake(order),
        "challenge_setup": _fake(lambda s: {}),
        "challenge_verifier": _fake(lambda s: {"current_order": {**s["current_order"], "status": "ready"}}),
        "csr_generator": _fake(lambda s: {}),
        "order_finalizer": _fake(lambda s: {}),
        "cert_downloader": _fake(lambda s: {}),
        "storage_manager": _fake(store),
        "summary_reporter": _fake(reporter),
    }

    def install(name, node):
        nodes[name] = node

    monkeypatch.setattr(retry_scheduler_module.time_module, "sleep", lambda _s: None)

    def run():
        for name, node in nodes.items():
            monkeypatch.setitem(registry.NODE_REGISTRY, name, node)
        graph = graph_module.build_graph()
        state = graph_module.initial_state(
            managed_domains=DOMAINS, max_retries=MAX_RETRIES, cert_store_path=str(tmp_path / "certs"),
        )
        final = graph.invoke(state, config={"recursion_limit": 100})
        return final, attempts, reported

    return install, run, attempts


PRE_ISSUANCE = ["order_initializer", "challenge_setup", "challenge_verifier", "csr_generator"]
POST_ISSUANCE = ["order_finalizer", "cert_downloader"]


# ─── Every per-domain node: a failure fails that domain only ────────────────


def _ready(s):
    return {"current_order": {**s["current_order"], "status": "ready"}}


def _failing_node(node_name, attempts, exc_factory):
    """`node_name` raises for a.test and behaves like the harness default otherwise."""
    def node(s):
        if node_name == "order_initializer":
            attempts.append(s["current_domain"])
        if s["current_domain"] == FAILING:
            raise exc_factory()
        if node_name == "order_initializer":
            return {"current_order": {"status": "pending", "order_url": "o", "finalize_url": "f"}}
        if node_name == "challenge_verifier":
            return _ready(s)
        return {}

    return _fake(node)


@pytest.mark.parametrize("node_name", PRE_ISSUANCE + POST_ISSUANCE)
def test_transport_failure_in_any_node_fails_only_that_domain(harness, node_name):
    install, run, attempts = harness
    install(node_name, _failing_node(node_name, attempts, lambda: requests.ConnectionError("refused")))

    final, attempts, _ = run()

    assert final["failed_renewals"] == [FAILING]
    assert final["completed_renewals"] == [OTHER]
    assert attempts.count(OTHER) == 1
    # Before the finalize POST a transport error is retried within the bound;
    # from the POST onwards a retry would re-issue, so it is never retried.
    expected = MAX_RETRIES + 1 if node_name in PRE_ISSUANCE else 1
    assert attempts.count(FAILING) == expected
    assert final["failure_kind"] is None


@pytest.mark.parametrize("node_name", PRE_ISSUANCE)
def test_bug_class_exception_is_skipped_not_retried(harness, node_name):
    install, run, attempts = harness
    install(node_name, _failing_node(node_name, attempts, lambda: KeyError("finalize_url")))

    final, attempts, _ = run()

    assert attempts.count(FAILING) == 1
    assert final["failed_renewals"] == [FAILING]
    assert final["completed_renewals"] == [OTHER]


def test_storage_manager_exception_is_recorded_and_loop_continues(harness):
    """storage_manager records its own failures; nothing escapes it."""
    from agent.nodes.storage import StorageManagerNode

    install, run, attempts = harness

    def broken_store(self, s):
        if s["current_domain"] == FAILING:
            raise OSError("disk full")
        return {"completed_renewals": s["completed_renewals"] + [s["current_domain"]]}

    class _Store(StorageManagerNode):
        _store = broken_store

    install("storage_manager", _Store)
    final, attempts, _ = run()
    assert final["failed_renewals"] == [FAILING]
    assert final["completed_renewals"] == [OTHER]
    assert attempts.count(FAILING) == 1


# ─── The grooming probe's two scenarios, with the real order/csr nodes ──────


class _FakeClient:
    """Stands in for acme.client: a.test misbehaves per `mode`."""

    def __init__(self, mode: str, calls: list[str]):
        self.mode = mode
        self.calls = calls

    def get_directory(self):
        return {}

    def get_nonce(self, _directory):
        return "nonce"

    def create_order(self, domains, **_kw):
        domain = domains[0]
        self.calls.append(domain)
        if self.mode == "raise" and domain == FAILING:
            raise requests.ConnectionError("connection reset by peer")
        body = {"authorizations": [f"https://ca/authz/{domain}"], "status": "pending", "finalize": "https://ca/fin"}
        return body, f"https://ca/order/{domain}", "nonce2"

    def get_authorization(self, auth_url, *_a):
        domain = auth_url.rsplit("/", 1)[1]
        challenges = [{"type": "http-01", "token": f"tok-{domain}", "url": f"https://ca/chall/{domain}"}]
        if self.mode == "nochallenge" and domain == FAILING:
            challenges = [{"type": "tls-alpn-01", "token": "x", "url": "y"}]
        return {"identifier": {"value": domain}, "challenges": challenges}


@pytest.mark.parametrize("mode", ["raise", "nochallenge"])
def test_grooming_probe_scenarios(harness, monkeypatch, tmp_path, mode):
    install, run, attempts = harness
    calls: list[str] = []
    monkeypatch.setattr(config.settings, "HTTP_CHALLENGE_MODE", "standalone")
    monkeypatch.setattr(config.settings, "KEY_TYPE", "ecc")
    monkeypatch.setattr(order_module, "make_client", lambda: _FakeClient(mode, calls))
    monkeypatch.setattr(order_module.jwslib, "load_account_key", lambda _p: object())
    monkeypatch.setattr(order_module.jwslib, "compute_jwk_thumbprint", lambda _k: "thumb")
    install("order_initializer", OrderInitializerNode)
    install("csr_generator", CsrGeneratorNode)

    final, _, reported = run()  # no exception escapes graph.invoke

    assert calls.count(OTHER) == 1, "b.test must still be attempted"
    assert FAILING in final["failed_renewals"]
    assert final["completed_renewals"] == [OTHER]
    assert reported, "the run must reach summary_reporter"
    certs = Path(tmp_path / "certs")
    assert not (certs / FAILING / "privkey.pem").exists(), "no key for an unvalidated domain"
    assert not (certs / ".staging" / FAILING / "privkey.pem").exists(), "no key for an unvalidated domain"
    # storage_manager is faked here, so b.test's key stays staged (task:fc923093).
    assert (certs / ".staging" / OTHER / "privkey.pem").exists()
    # A ConnectionError is retried; a missing challenge is the CA's fixed answer.
    assert calls.count(FAILING) == (MAX_RETRIES + 1 if mode == "raise" else 1)


# ─── acme_account_setup ─────────────────────────────────────────────────────


@pytest.mark.parametrize("failure", ["raises", "no_url"])
def test_account_failure_records_every_pending_domain_and_reports(harness, failure):
    install, run, attempts = harness

    def account(_s):
        if failure == "raises":
            raise requests.ConnectionError("directory unreachable")
        return {"current_nonce": "n"}

    install("acme_account_setup", _fake(account))
    final, attempts, reported = run()

    assert attempts == [], "no domain may be ordered without an account"
    assert final["failed_renewals"] == DOMAINS
    assert None not in final["failed_renewals"]
    assert final["pending_renewals"] == []
    assert len(reported) == 1


# ─── Challenge teardown on failure ──────────────────────────────────────────


def _order(tokens, domains):
    return {
        "order_url": "o", "status": "pending", "finalize_url": "f", "certificate_url": None,
        "auth_urls": [f"https://ca/authz/{d}" for d in domains],
        "challenge_urls": [f"https://ca/chall/{d}" for d in domains],
        "challenge_tokens": tokens,
        "key_authorizations": [f"{t}.thumb" for t in tokens],
        "auth_domains": domains,
        "dns_txt_values": [f"txt-{d}" for d in domains],
    }


def _state(order):
    return {
        "current_domain": FAILING, "current_order": order, "error_log": [],
        "account_key_path": "unused", "acme_account_url": "acct", "current_nonce": "n",
    }


def _boom():
    raise requests.ConnectionError("CA unreachable")


def test_webroot_tokens_removed_when_verifier_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(config.settings, "HTTP_CHALLENGE_MODE", "webroot")
    monkeypatch.setattr(config.settings, "WEBROOT_PATH", str(tmp_path))
    state = _state(_order(["t1", "t2"], [FAILING, FAILING]))
    challenge_dir = tmp_path / ".well-known" / "acme-challenge"

    challenge_module.ChallengeSetupNode().run(state)
    assert sorted(p.name for p in challenge_dir.iterdir()) == ["t1", "t2"]

    monkeypatch.setattr(challenge_module.jwslib, "load_account_key", lambda _p: object())
    monkeypatch.setattr(challenge_module, "make_client", _boom)
    result = FailureBoundary("challenge_verifier", challenge_module.ChallengeVerifierNode())(state)

    assert result["failure_kind"] == RETRYABLE
    assert list(challenge_dir.iterdir()) == []


def test_dns_records_deleted_when_setup_fails_partway(monkeypatch):
    created: list[str] = []
    deleted: list[str] = []

    class _Provider:
        def create_txt_record(self, domain, value):
            if len(created) == 1:
                raise OSError("provider API down")
            created.append(domain)

        def delete_txt_record(self, domain, value):
            deleted.append(domain)

    monkeypatch.setattr(config.settings, "HTTP_CHALLENGE_MODE", "dns")
    monkeypatch.setattr(challenge_module, "make_dns_provider", _Provider)
    state = _state(_order(["t1", "t2"], ["one.a.test", "two.a.test"]))

    result = FailureBoundary("challenge_setup", challenge_module.ChallengeSetupNode())(state)

    assert result["failure_kind"] == RETRYABLE
    assert created == ["one.a.test"]
    assert "one.a.test" in deleted
    assert challenge_module._dns_provider is None


def test_standalone_server_stopped_when_verifier_raises(monkeypatch):
    stopped: list[bool] = []

    class _Server:
        def stop(self):
            stopped.append(True)

    monkeypatch.setattr(config.settings, "HTTP_CHALLENGE_MODE", "standalone")
    monkeypatch.setattr(challenge_module, "_standalone_server", _Server())
    monkeypatch.setattr(challenge_module.jwslib, "load_account_key", lambda _p: object())
    monkeypatch.setattr(challenge_module, "make_client", _boom)

    result = FailureBoundary("challenge_verifier", challenge_module.ChallengeVerifierNode())(
        _state(_order(["t1"], [FAILING]))
    )

    assert result["failure_kind"] == RETRYABLE
    assert stopped == [True]
    assert challenge_module._standalone_server is None


# ─── Boundary contract ──────────────────────────────────────────────────────


def test_boundary_error_log_never_contains_pem():
    def leaky(_s):
        raise ValueError(f"could not load key:\n{PEM}\ntrailing context")

    def truncated(_s):
        raise ValueError(f"bad input {PEM[:60]}")

    state = {"current_domain": FAILING, "error_log": ["earlier"]}
    for node in (leaky, truncated):
        result = FailureBoundary("csr_generator", node)(state)
        assert result["error_log"][0] == "earlier"
        assert all("-----BEGIN" not in entry for entry in result["error_log"])
        assert "[redacted PEM]" in result["error_log"][-1]
        assert result["failure_kind"] == NON_RETRYABLE


def test_redact_caps_length():
    assert len(redact("x" * 5000)) <= 501


@pytest.mark.parametrize(
    "exc, post_issuance, expected",
    [
        (requests.ConnectionError("x"), False, RETRYABLE),
        (OSError("x"), False, RETRYABLE),
        (KeyError("x"), False, NON_RETRYABLE),
        (requests.ConnectionError("x"), True, NON_RETRYABLE),
    ],
)
def test_boundary_classification(exc, post_issuance, expected):
    def node(_s):
        raise exc

    result = FailureBoundary("n", node, post_issuance=post_issuance)({"current_domain": FAILING, "error_log": []})
    assert result["failure_kind"] == expected
    assert result["current_nonce"] is None


def test_error_handler_skips_non_retryable_and_clears_failure_kind():
    state = {
        "current_domain": FAILING, "error_log": ["KeyError"], "retry_count": 0, "max_retries": 3,
        "retry_delay_seconds": 5, "pending_renewals": [OTHER], "failed_renewals": [],
        "failure_kind": NON_RETRYABLE,
    }
    result = ErrorHandlerNode().run(state)
    assert result["error_action"] == "skip"
    assert result["failed_renewals"] == [FAILING]
    assert result["failure_kind"] is None

    result = ErrorHandlerNode().run({**state, "failure_kind": RETRYABLE})
    assert result["error_action"] == "retry"
    assert result["failure_kind"] is None


# ─── task:fc923093: a failure after csr_generator leaves the live pair ─────


@pytest.mark.parametrize("failing_node", POST_ISSUANCE)
def test_failure_after_csr_leaves_live_key_and_cert_unchanged(
    harness, monkeypatch, tmp_path, caplog, capsys, failing_node
):
    """
    Real csr_generator and storage_manager run. a.test already has a live
    key+cert (pre-fc923093 layout) and fails after its CSR; its live files
    must be byte-identical afterwards. b.test renews, and what it publishes
    is a key the certificate actually certifies. No PEM key reaches a log.
    """
    from agent.nodes.storage import StorageManagerNode
    from storage import filesystem as fs
    from tests.test_cert_publish import _cert_for, _seed_legacy_pair

    install, run, _attempts = harness
    certs = tmp_path / "certs"
    old_key, old_cert = _seed_legacy_pair(certs, FAILING)
    monkeypatch.setattr(config.settings, "KEY_TYPE", "ecc")

    def download(s):
        key_pem = fs.staged_key_path(s["cert_store_path"], s["current_domain"]).read_text()
        return {"current_order": {**s["current_order"], "full_chain_pem": _cert_for(key_pem, s["current_domain"])}}

    def failing(behaviour):
        def node(s):
            if s["current_domain"] == FAILING:
                raise RuntimeError("CA said no")
            return behaviour(s)
        return _fake(node)

    install("csr_generator", CsrGeneratorNode)
    install("order_finalizer", _fake(lambda s: {}))
    install("cert_downloader", _fake(download))
    install(failing_node, failing(download if failing_node == "cert_downloader" else (lambda s: {})))
    install("storage_manager", StorageManagerNode)

    final, _, _ = run()

    assert FAILING in final["failed_renewals"]
    assert final["completed_renewals"] == [OTHER]
    live = certs / FAILING
    assert (live / "privkey.pem").read_text() == old_key
    assert (live / "cert.pem").read_text() == old_cert

    other_key = (certs / OTHER / "privkey.pem").read_text()
    other_cert = (certs / OTHER / "cert.pem").read_text()
    assert (certs / OTHER).is_symlink()
    assert fs._cert_matches_key(other_cert, other_key.encode())

    logged = caplog.text + "".join(capsys.readouterr())
    assert "PRIVATE KEY" not in logged
    assert "PRIVATE KEY" not in repr(final)
