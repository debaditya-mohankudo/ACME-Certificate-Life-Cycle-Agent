"""
RFC 9773 ACME Renewal Information (ARI) — the contract.

ARI is an advisory, advance-only input: it may add a domain to the renewal set,
never remove or defer one, never raise, and never make the run
non-deterministic. First issuance sends no `replaces`.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from acme import ari
from acme.client import AcmeClient
from agent.nodes.ari import RenewalInfoFetcherNode
from agent.nodes.planner import RenewalPlannerNode
from agent.nodes.reporter import _summary_reporter_deterministic

NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
DIRECTORY = {"newOrder": "https://acme.test/newOrder", "renewalInfo": "https://acme.test/renewalInfo"}

# RFC 9773 Appendix A vector: AKI 69:88:5B:6B:87:46:40:41:E1:B3:7B:84:7B:A0:AE:2C:DE:01:C8:D4,
# serial 0x87654321 (top bit set -> DER content carries a leading 0x00).
RFC_AKI = bytes.fromhex("69885B6B87464041E1B37B847BA0AE2CDE01C8D4")
RFC_SERIAL = 0x87654321
RFC_CERT_ID = "aYhba4dGQEHhs3uEe6CuLN4ByNQ.AIdlQyE"


def make_pem(serial: int = RFC_SERIAL, aki: bytes | None = RFC_AKI) -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "example.com")])
    builder = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(serial)
        .not_valid_before(NOW - timedelta(days=1))
        .not_valid_after(NOW + timedelta(days=60))
    )
    if aki is not None:
        builder = builder.add_extension(x509.AuthorityKeyIdentifier(aki, None, None), critical=False)
    return builder.sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM).decode()


# ─── Certificate ID ───────────────────────────────────────────────────────────


def test_certificate_id_matches_rfc_9773_vector():
    assert ari.certificate_id(make_pem()) == RFC_CERT_ID


def test_certificate_id_serial_without_high_bit_has_no_leading_zero():
    # 0x7f -> single content byte 0x7f -> "fw"
    assert ari.certificate_id(make_pem(serial=0x7F)).endswith(".fw")


def test_certificate_id_without_aki_is_an_error_not_a_guess():
    with pytest.raises(ari.AriError):
        ari.certificate_id(make_pem(aki=None))


def test_certificate_id_garbage_pem_is_an_ari_error():
    with pytest.raises(ari.AriError):
        ari.certificate_id("not a pem")


# ─── Window parsing and the deterministic selection point ─────────────────────


def test_selection_point_is_deterministic_and_inside_the_window():
    start, end = NOW, NOW + timedelta(days=2)
    first = ari.selection_point(start, end, RFC_CERT_ID)
    assert first == ari.selection_point(start, end, RFC_CERT_ID)
    assert start <= first <= end


def test_selection_point_spreads_different_certs():
    start, end = NOW, NOW + timedelta(days=2)
    points = {ari.selection_point(start, end, f"id{i}.AQ") for i in range(20)}
    assert len(points) > 1


@pytest.mark.parametrize(
    "body",
    [
        None,
        {},
        {"suggestedWindow": "soon"},
        {"suggestedWindow": {"start": "2026-12-08T00:00:00Z"}},
        {"suggestedWindow": {"start": "garbage", "end": "2026-12-09T00:00:00Z"}},
        {"suggestedWindow": {"start": "2026-12-08T00:00:00", "end": "2026-12-09T00:00:00"}},  # no offset
        {"suggestedWindow": {"start": "2026-12-09T00:00:00Z", "end": "2026-12-08T00:00:00Z"}},  # inverted
    ],
)
def test_malformed_window_is_rejected(body):
    with pytest.raises(ari.AriError):
        ari.parse_suggested_window(body)


def test_window_with_fractional_seconds_and_offset_parses_to_utc():
    start, end = ari.parse_suggested_window(
        {"suggestedWindow": {"start": "2026-12-08T01:00:00.5+01:00", "end": "2026-12-09T00:00:00Z"}}
    )
    assert start == datetime(2026, 12, 8, 0, 0, 0, 500000, tzinfo=timezone.utc)
    assert end == datetime(2026, 12, 9, tzinfo=timezone.utc)


# ─── Client ───────────────────────────────────────────────────────────────────


def test_get_renewal_info_gets_directory_url_plus_cert_id_once_with_timeout():
    client = AcmeClient("https://acme.test/directory", timeout=7)
    client._session = MagicMock()
    client._session.get.return_value.json.return_value = {"suggestedWindow": {}}
    client.get_renewal_info("abc.def", DIRECTORY)
    client._session.get.assert_called_once_with("https://acme.test/renewalInfo/abc.def", timeout=7)


def test_get_renewal_info_http_error_propagates_for_the_caller_to_absorb():
    client = AcmeClient("https://acme.test/directory")
    client._session = MagicMock()
    client._session.get.return_value.raise_for_status.side_effect = RuntimeError("404")
    with pytest.raises(RuntimeError):
        client.get_renewal_info("abc.def", DIRECTORY)


def test_create_order_payload_has_replaces_only_when_given():
    client = AcmeClient("https://acme.test/directory")
    with patch.object(client, "_post_signed") as post:
        post.return_value.json.return_value = {}
        post.return_value.headers = {}
        client.create_order(["a.com"], MagicMock(), "acct", "n", DIRECTORY)
        client.create_order(["a.com"], MagicMock(), "acct", "n", DIRECTORY, replaces="x.y")
    without, with_ = (c.args[0] for c in post.call_args_list)
    assert "replaces" not in without
    assert with_["replaces"] == "x.y"


# ─── Fetcher node ─────────────────────────────────────────────────────────────


def _state(tmp_path, days=60, threshold=30, domain="example.com", write_cert=True):
    if write_cert:
        d = tmp_path / domain
        d.mkdir(exist_ok=True)
        (d / "cert.pem").write_text(make_pem())
    return {
        "cert_store_path": str(tmp_path),
        "renewal_threshold_days": threshold,
        "managed_domains": [domain],
        "cert_records": [
            {
                "domain": domain,
                "cert_path": str(tmp_path / domain / "cert.pem") if write_cert else None,
                "key_path": None,
                "expiry_date": "2027-02-05T00:00:00+00:00" if write_cert else None,
                "days_until_expiry": days if write_cert else None,
                "needs_renewal": False,
                "detected_ca_provider": None,
            }
        ],
    }


def _fetch(state, client):
    node = RenewalInfoFetcherNode(now=lambda: NOW)
    with patch("agent.nodes.ari.make_client", return_value=client):
        return node.run(state)["cert_records"][0]


def _client(window=None, directory=DIRECTORY, error=None):
    c = MagicMock()
    c.get_directory.return_value = directory
    if error is not None:
        c.get_renewal_info.side_effect = error
    else:
        c.get_renewal_info.return_value = {"suggestedWindow": window}
    return c


def _window(start_offset, end_offset):
    return {
        "start": (NOW + start_offset).isoformat().replace("+00:00", "Z"),
        "end": (NOW + end_offset).isoformat().replace("+00:00", "Z"),
    }


def test_ari_early_window_in_the_past_selects(tmp_path):
    rec = _fetch(_state(tmp_path), _client(_window(timedelta(days=-2), timedelta(days=-1))))
    assert rec["ari_selected"] is True
    assert rec["ari_cert_id"] == RFC_CERT_ID


def test_ari_window_in_the_future_does_not_select_and_never_defers(tmp_path):
    state = _state(tmp_path, days=60)
    rec = _fetch(state, _client(_window(timedelta(days=10), timedelta(days=11))))
    assert rec["ari_selected"] is False

    # A window later than the threshold must not remove a threshold selection.
    state = _state(tmp_path, days=10)  # inside the 30-day threshold
    state["cert_records"][0]["ari_selected"] = False
    result = RenewalPlannerNode().run({**state, "cert_records": [_fetch(state, _client(None))]})
    assert result["pending_renewals"] == ["example.com"]


def test_ari_absent_directory_key_leaves_threshold_view_untouched(tmp_path):
    rec = _fetch(_state(tmp_path), _client(directory={"newOrder": "x"}))
    assert "ari_selected" not in rec and "ari_window_start" not in rec
    assert rec["ari_cert_id"] == RFC_CERT_ID  # offline ID is still known


@pytest.mark.parametrize("error", [RuntimeError("404"), ValueError("not json"), TimeoutError()])
def test_ari_error_leaves_threshold_view_untouched(tmp_path, error):
    rec = _fetch(_state(tmp_path), _client(error=error))
    assert "ari_selected" not in rec


def test_ari_malformed_body_leaves_threshold_view_untouched(tmp_path):
    rec = _fetch(_state(tmp_path), _client(window="nonsense"))
    assert "ari_selected" not in rec


def test_directory_failure_never_raises_and_stops_asking(tmp_path):
    client = MagicMock()
    client.get_directory.side_effect = RuntimeError("down")
    rec = _fetch(_state(tmp_path), client)
    assert "ari_selected" not in rec
    client.get_renewal_info.assert_not_called()


def test_threshold_selected_and_no_cert_records_are_not_sent_to_the_ca(tmp_path):
    client = _client(_window(timedelta(days=-2), timedelta(days=-1)))
    _fetch(_state(tmp_path, days=10), client)
    _fetch(_state(tmp_path, write_cert=False, domain="new.example.com"), client)
    client.get_renewal_info.assert_not_called()


def test_fetcher_is_deterministic_for_a_fixed_clock(tmp_path):
    window = _window(timedelta(hours=-1), timedelta(hours=1))
    a = _fetch(_state(tmp_path), _client(window))
    b = _fetch(_state(tmp_path), _client(window))
    assert a == b


# ─── Planner and reporter ─────────────────────────────────────────────────────


def _planner_state(records, managed):
    return {
        "cert_records": records,
        "managed_domains": managed,
        "renewal_threshold_days": 30,
        "messages": [],
    }


def test_planner_adds_ari_selected_domain_and_names_it_separately():
    records = [
        {"domain": "late.example.com", "days_until_expiry": 10, "expiry_date": "2027-01-01"},
        {"domain": "ari.example.com", "days_until_expiry": 60, "expiry_date": "2027-02-01", "ari_selected": True},
        {"domain": "ok.example.com", "days_until_expiry": 60, "expiry_date": "2027-02-01", "ari_selected": False},
    ]
    managed = [r["domain"] for r in records]
    result = RenewalPlannerNode().run(_planner_state(records, managed))
    assert result["pending_renewals"] == ["late.example.com", "ari.example.com"]
    plan = result["renewal_plan"]
    assert "Selected by threshold: late.example.com" in plan
    assert "Selected by ARI (RFC 9773): ari.example.com" in plan


def test_planner_ignores_ari_for_unmanaged_domain():
    records = [{"domain": "stray.example.com", "days_until_expiry": 60, "expiry_date": "x", "ari_selected": True}]
    result = RenewalPlannerNode().run(_planner_state(records, []))
    assert result["pending_renewals"] == []


def test_reporter_names_ari_selected_domains_only_when_present():
    with_ari = _summary_reporter_deterministic(["a.com"], [], ["a.com"], [], ["a.com"])
    without = _summary_reporter_deterministic(["a.com"], [], ["a.com"], [])
    assert "ARI-selected: 1: a.com" in with_ari
    assert "ARI" not in without


# ─── order_initializer: replaces ──────────────────────────────────────────────


def _run_order(records):
    from agent.nodes.order import order_initializer

    client = MagicMock()
    client.get_directory.return_value = DIRECTORY
    client.create_order.return_value = (
        {"status": "pending", "authorizations": ["https://acme.test/authz/1"], "finalize": "f"},
        "https://acme.test/order/1",
        "n2",
    )
    client.get_authorization.return_value = {
        "identifier": {"value": "example.com"},
        "challenges": [{"type": "http-01", "url": "u", "token": "t"}],
    }
    state = {
        "current_domain": "example.com",
        "acme_account_url": "acct",
        "account_key_path": "k",
        "current_nonce": "n1",
        "cert_records": records,
    }
    with patch("agent.nodes.order.make_client", return_value=client), \
         patch("agent.nodes.order.jwslib.load_account_key", return_value=MagicMock()), \
         patch("agent.nodes.order.jwslib.compute_jwk_thumbprint", return_value="tp"), \
         patch("config.settings") as settings:
        settings.HTTP_CHALLENGE_MODE = "http"
        order_initializer(state)
    return client.create_order.call_args.kwargs


def test_renewal_order_sends_replaces_for_the_existing_cert():
    records = [{"domain": "example.com", "ari_cert_id": RFC_CERT_ID}]
    assert _run_order(records)["replaces"] == RFC_CERT_ID


def test_first_issuance_sends_no_replaces():
    assert _run_order([{"domain": "example.com", "cert_path": None}])["replaces"] is None
    assert _run_order([])["replaces"] is None
