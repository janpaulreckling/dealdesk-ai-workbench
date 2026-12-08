"""4F: SHA-256 audit chain, transactional atomicity, JSONL and checkpoint export."""

import json
import sqlite3

import pytest

from src import commercial_engine as ce
from src import state_store
from src.audit_log import GENESIS, AuditLog
from src.rbac import AuthorizationError


def _populate(svc):
    svc.intake("DEAL-2026-001")
    svc.approve("DEAL-2026-001", "vpf.demo.01", ce.TRACK_FIN)
    svc.intake("DEAL-2026-002")


def test_chain_is_valid_after_normal_operations(service_factory):
    svc = service_factory()
    _populate(svc)
    result = AuditLog(svc.conn).verify()
    assert result.ok and result.count > 0
    first = svc.conn.execute("SELECT prev_hash FROM audit_events ORDER BY seq LIMIT 1").fetchone()
    assert first["prev_hash"] == GENESIS


def test_payload_tampering_is_detected(service_factory):
    svc = service_factory()
    _populate(svc)
    svc.conn.execute("UPDATE audit_events SET payload_json = '{\"forged\":true}' WHERE seq = 3")
    result = AuditLog(svc.conn).verify()
    assert not result.ok
    assert result.first_bad_seq == 3
    assert "modified" in result.reason


def test_deleted_event_is_detected(service_factory):
    svc = service_factory()
    _populate(svc)
    svc.conn.execute("DELETE FROM audit_events WHERE seq = 2")
    result = AuditLog(svc.conn).verify()
    assert not result.ok
    assert "gap" in result.reason


def test_rewritten_hash_without_chain_is_detected(service_factory):
    svc = service_factory()
    _populate(svc)
    svc.conn.execute("UPDATE audit_events SET event_hash = '" + "f" * 64 + "' WHERE seq = 1")
    assert not AuditLog(svc.conn).verify().ok


def test_failed_transaction_leaves_no_audit_or_state_trace(service_factory):
    svc = service_factory()
    svc.intake("DEAL-2026-001")
    before = svc.conn.execute("SELECT COUNT(*) AS n FROM audit_events").fetchone()["n"]
    with pytest.raises(RuntimeError):
        with state_store.transaction(svc.conn):
            svc.audit.append("SHOULD_ROLL_BACK", "x", "DEAL-2026-001", {})
            svc.conn.execute("UPDATE deals SET status='APPROVED' WHERE deal_id='DEAL-2026-001'")
            raise RuntimeError("boom")
    after = svc.conn.execute("SELECT COUNT(*) AS n FROM audit_events").fetchone()["n"]
    assert after == before
    assert svc.view("DEAL-2026-001").status == "PENDING_APPROVAL"
    assert AuditLog(svc.conn).verify().ok


def test_rejected_approval_audit_survives_while_grant_does_not(service_factory):
    svc = service_factory()
    svc.intake("DEAL-2026-001")
    with pytest.raises(AuthorizationError):
        svc.approve("DEAL-2026-001", "ae.demo.01", ce.TRACK_FIN)
    grants = svc.conn.execute("SELECT COUNT(*) AS n FROM approvals WHERE deal_id='DEAL-2026-001'").fetchone()["n"]
    rejects = svc.conn.execute(
        "SELECT COUNT(*) AS n FROM audit_events WHERE event_type='APPROVAL_REJECTED'").fetchone()["n"]
    assert grants == 0 and rejects == 1


def test_jsonl_export_is_one_valid_event_per_line(service_factory, tmp_path):
    svc = service_factory()
    _populate(svc)
    out = tmp_path / "audit.jsonl"
    count = AuditLog(svc.conn).export_jsonl(out)
    lines = out.read_text(encoding="utf-8").splitlines()
    assert count == len(lines) == AuditLog(svc.conn).verify().count
    parsed = [json.loads(line) for line in lines]
    assert [p["seq"] for p in parsed] == list(range(1, count + 1))
    assert all(len(p["event_hash"]) == 64 for p in parsed)


def test_checkpoint_records_last_hash_and_limitations(service_factory, tmp_path):
    svc = service_factory()
    _populate(svc)
    cp_path = tmp_path / "cp.json"
    data = AuditLog(svc.conn).checkpoint(cp_path)
    on_disk = json.loads(cp_path.read_text(encoding="utf-8"))
    assert on_disk["last_hash"] == AuditLog(svc.conn).verify().last_hash == data["last_hash"]
    assert on_disk["event_count"] == AuditLog(svc.conn).verify().count
    assert on_disk["limitations"], "checkpoint must document its limits"


def test_checkpoint_refused_when_chain_is_broken(service_factory, tmp_path):
    svc = service_factory()
    _populate(svc)
    svc.conn.execute("UPDATE audit_events SET payload_json='{}' WHERE seq=1")
    with pytest.raises(RuntimeError, match="refusing checkpoint"):
        AuditLog(svc.conn).checkpoint(tmp_path / "cp.json")


def test_db_rejects_invalid_approval_track(service_factory):
    svc = service_factory()
    svc.intake("DEAL-2026-001")
    with pytest.raises(sqlite3.IntegrityError):
        svc.conn.execute(
            "INSERT INTO approvals (deal_id, track, version_hash, tier_or_role, approver_id, approved_at) "
            "VALUES ('DEAL-2026-001', 'BOGUS', 'x', 'x', 'x', 'now')")
