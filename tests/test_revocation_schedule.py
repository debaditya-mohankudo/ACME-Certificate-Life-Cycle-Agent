"""
Scheduled bulk revocation: manifests are planned, approved by an operator, and
only then executed by the scheduler. No CA is contacted (run_revocation mocked).
"""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

import main
from storage import filesystem as fs
from storage import revocation_manifest as rm

NOW = dt.datetime(2026, 12, 9, 6, 0, tzinfo=dt.timezone.utc)


def _write_cert(store, domain: str) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domain)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOW - dt.timedelta(days=1))
        .not_valid_after(NOW + dt.timedelta(days=60))
        .sign(key, hashes.SHA256())
    )
    d = fs.cert_dir(str(store), domain)
    d.mkdir(parents=True, exist_ok=True)
    (d / "cert.pem").write_text(cert.public_bytes(serialization.Encoding.PEM).decode())


@pytest.fixture
def env(tmp_path):
    store, root = tmp_path / "certs", tmp_path / "revocations"
    for d in ("a.example.com", "b.example.com"):
        _write_cert(store, d)
    s = SimpleNamespace(CERT_STORE_PATH=str(store), REVOCATION_MANIFEST_PATH=str(root))
    return s, store, root


def _approved(s, domains=("b.example.com", "a.example.com", "a.example.com"), nb=NOW, reason=4):
    m = rm.plan(s.REVOCATION_MANIFEST_PATH, s.CERT_STORE_PATH, list(domains), reason, nb, NOW)
    return rm.approve(s.REVOCATION_MANIFEST_PATH, m["id"], m["digest"], NOW)


def test_plan_sorts_dedupes_and_is_idempotent(env):
    s, _, root = env
    m1 = rm.plan(str(root), s.CERT_STORE_PATH, ["b.example.com", "a.example.com", "a.example.com"], 4, NOW, NOW)
    m2 = rm.plan(str(root), s.CERT_STORE_PATH, ["a.example.com", "b.example.com"], 4, NOW, NOW)
    assert m1["domains"] == ["a.example.com", "b.example.com"]
    assert m1["id"] == m2["id"] and m1["status"] == rm.PENDING
    assert len(list(root.glob("*.json"))) == 1


def test_plan_refuses_missing_cert_and_bad_reason(env):
    s, _, root = env
    with pytest.raises(rm.ManifestError, match="missing.example.com"):
        rm.plan(str(root), s.CERT_STORE_PATH, ["a.example.com", "missing.example.com"], 0, NOW, NOW)
    with pytest.raises(rm.ManifestError, match="invalid reason"):
        rm.plan(str(root), s.CERT_STORE_PATH, ["a.example.com"], 3, NOW, NOW)
    assert not root.exists() or not list(root.glob("*.json"))


def test_not_before_requires_timezone():
    with pytest.raises(rm.ManifestError, match="timezone"):
        rm.parse_not_before("2026-12-09T02:00:00")


def test_approve_requires_exact_digest(env):
    s, _, root = env
    m = rm.plan(str(root), s.CERT_STORE_PATH, ["a.example.com"], 0, NOW, NOW)
    with pytest.raises(rm.ManifestError, match="digest"):
        rm.approve(str(root), m["id"], m["id"], NOW)  # the short id is not the digest
    assert rm.load(str(root), m["id"])["status"] == rm.PENDING


def test_pending_manifest_is_never_executed(env):
    s, _, root = env
    rm.plan(str(root), s.CERT_STORE_PATH, ["a.example.com"], 0, NOW, NOW)
    with patch.object(main, "run_revocation") as run:
        assert main.run_due_revocations(s, now=NOW) == []
    run.assert_not_called()


def test_approved_due_manifest_executes_once(env):
    s, _, root = env
    m = _approved(s)
    result = {"revoked_domains": ["a.example.com", "b.example.com"], "failed_revocations": []}
    with patch.object(main, "run_revocation", return_value=result) as run:
        done = main.run_due_revocations(s, now=NOW)
        again = main.run_due_revocations(s, now=NOW)
    run.assert_called_once()
    assert run.call_args.kwargs["domains"] == ["a.example.com", "b.example.com"]
    assert run.call_args.kwargs["reason"] == 4
    assert done[0]["status"] == rm.EXECUTED and again == []
    assert rm.load(str(root), m["id"])["outcome"]["revoked"] == ["a.example.com", "b.example.com"]


def test_not_yet_due_is_left_approved(env):
    s, _, root = env
    m = _approved(s, nb=NOW + dt.timedelta(hours=2))
    with patch.object(main, "run_revocation") as run:
        assert main.run_due_revocations(s, now=NOW) == []
    run.assert_not_called()
    assert rm.load(str(root), m["id"])["status"] == rm.APPROVED


def test_expired_manifest_is_not_executed(env):
    s, _, root = env
    m = _approved(s)
    with patch.object(main, "run_revocation") as run:
        main.run_due_revocations(s, now=NOW + rm.MAX_AGE + dt.timedelta(minutes=1))
    run.assert_not_called()
    assert rm.load(str(root), m["id"])["status"] == rm.EXPIRED


def test_renewed_cert_makes_manifest_stale(env):
    s, store, root = env
    m = _approved(s)
    _write_cert(store, "a.example.com")  # a different serial, e.g. renewed since approval
    with patch.object(main, "run_revocation") as run:
        main.run_due_revocations(s, now=NOW)
    run.assert_not_called()
    got = rm.load(str(root), m["id"])
    assert got["status"] == rm.STALE and got["outcome"]["stale_domains"] == ["a.example.com"]


def test_tampered_manifest_is_invalid(env):
    s, _, root = env
    m = _approved(s)
    m["domains"] = ["a.example.com", "b.example.com", "c.example.com"]
    rm.save(str(root), m)
    with patch.object(main, "run_revocation") as run:
        main.run_due_revocations(s, now=NOW)
    run.assert_not_called()
    assert rm.load(str(root), m["id"])["status"] == rm.INVALID


def test_partial_and_failed_outcomes(env):
    s, _, root = env
    m = _approved(s)
    result = {"revoked_domains": ["a.example.com"], "failed_revocations": ["b.example.com"]}
    with patch.object(main, "run_revocation", return_value=result):
        done = main.run_due_revocations(s, now=NOW)
    assert done[0]["status"] == rm.PARTIAL
    # A partial run is terminal for the scheduler: no automatic retry.
    with patch.object(main, "run_revocation") as run:
        main.run_due_revocations(s, now=NOW)
    run.assert_not_called()


def test_crash_mid_run_leaves_executing_and_is_not_rerun(env):
    s, _, root = env
    m = _approved(s)
    with patch.object(main, "run_revocation", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            main.run_due_revocations(s, now=NOW)
    assert rm.load(str(root), m["id"])["status"] == rm.EXECUTING
    with patch.object(main, "run_revocation") as run:
        main.run_due_revocations(s, now=NOW)
    run.assert_not_called()


def test_manifests_run_in_not_before_then_id_order(env):
    s, _, root = env
    later = _approved(s, domains=("a.example.com",), nb=NOW - dt.timedelta(hours=1))
    earlier = _approved(s, domains=("b.example.com",), nb=NOW - dt.timedelta(hours=3))
    seen = []

    def fake(domains, reason, settings=None, **_):
        seen.append(domains)
        return {"revoked_domains": domains, "failed_revocations": []}

    with patch.object(main, "run_revocation", side_effect=fake):
        main.run_due_revocations(s, now=NOW)
    assert seen == [["b.example.com"], ["a.example.com"]]
    assert earlier["id"] != later["id"]
