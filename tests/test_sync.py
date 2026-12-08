"""4F: idempotent CRM sandbox sync, retry after simulated failure, read-back verification."""

import sqlite3

import pytest

from src import commercial_engine as ce
from src.commercial_engine import DealServiceError
from src.crm_sync import external_id_for


def _approved_auto(svc):
    svc.intake("DEAL-2026-002")  # auto-approved, no human step
    assert svc.view("DEAL-2026-002").status == "APPROVED"


def _crm_rows(svc, deal_id):
    return svc.conn.execute(
        "SELECT * FROM crm_sandbox_opportunities WHERE external_id=?", (external_id_for(deal_id),)
    ).fetchall()


def test_sync_creates_exactly_one_verified_record(service_factory):
    svc = service_factory()
    _approved_auto(svc)
    result = svc.sync("DEAL-2026-002")
    assert result.attempts == 1 and not result.retried
    assert result.write_outcome == "inserted"
    assert result.record_count == 1 and result.read_back_ok


def test_lost_response_is_retried_without_duplicate(service_factory):
    svc = service_factory()
    _approved_auto(svc)
    result = svc.sync("DEAL-2026-002", simulate_timeouts=2, max_attempts=3)
    assert result.attempts == 3 and result.retried
    assert result.write_outcome == "replayed"
    assert len(_crm_rows(svc, "DEAL-2026-002")) == 1
    events = [r["event_type"] for r in svc.conn.execute("SELECT event_type FROM audit_events")]
    assert events.count("CRM_SYNC_RETRY") == 2
    assert "CRM_SYNC_VERIFIED" in events


def test_repeat_sync_of_same_version_is_idempotent(service_factory):
    svc = service_factory()
    _approved_auto(svc)
    svc.sync("DEAL-2026-002")
    again = svc.sync("DEAL-2026-002")
    assert again.write_outcome == "replayed"
    assert again.record_count == 1


def test_exhausted_retries_fail_loudly_and_are_audited(service_factory):
    svc = service_factory()
    _approved_auto(svc)
    with pytest.raises(DealServiceError, match="read-back verification failed"):
        svc.sync("DEAL-2026-002", simulate_timeouts=3, max_attempts=3)
    events = [r["event_type"] for r in svc.conn.execute("SELECT event_type FROM audit_events")]
    assert "CRM_SYNC_FAILED" in events
    assert svc.conn.execute("SELECT COUNT(*) AS n FROM audit_events").fetchone()["n"] > 0


def test_read_back_mismatch_is_reported_not_trusted(service_factory, monkeypatch):
    svc = service_factory()
    _approved_auto(svc)

    def tampered(external_id):
        return [{"idempotency_key": "wrong", "payload_hash": "0" * 64}]

    monkeypatch.setattr(svc.crm, "read_back", tampered)
    with pytest.raises(DealServiceError, match="read-back"):
        svc.sync("DEAL-2026-002")
    events = [r["event_type"] for r in svc.conn.execute("SELECT event_type FROM audit_events")]
    assert "CRM_SYNC_VERIFICATION_FAILED" in events


def test_out_of_band_change_is_caught_by_read_back(service_factory, monkeypatch):
    svc = service_factory()
    _approved_auto(svc)
    original = svc.crm.write

    def write_then_corrupt(key, external_id, deal_id, payload_json, digest):
        outcome = original(key, external_id, deal_id, payload_json, digest)
        svc.conn.execute("UPDATE crm_sandbox_opportunities SET payload_hash='tampered' WHERE external_id=?",
                         (external_id,))
        return outcome

    monkeypatch.setattr(svc.crm, "write", write_then_corrupt)
    with pytest.raises(DealServiceError, match="read-back"):
        svc.sync("DEAL-2026-002")


def test_database_forbids_duplicate_external_ids(service_factory):
    svc = service_factory()
    _approved_auto(svc)
    svc.sync("DEAL-2026-002")
    with pytest.raises(sqlite3.IntegrityError):
        svc.conn.execute(
            "INSERT INTO crm_sandbox_opportunities (external_id, deal_id, idempotency_key, payload_json, payload_hash, updated_at) "
            "VALUES (?, 'DEAL-2026-002', 'other-key', '{}', 'x', 'now')", (external_id_for("DEAL-2026-002"),))


def test_sync_refused_when_not_approved(service_factory):
    svc = service_factory()
    svc.intake("DEAL-2026-001")  # PENDING_APPROVAL
    with pytest.raises(DealServiceError, match="not APPROVED"):
        svc.sync("DEAL-2026-001")
    assert _crm_rows(svc, "DEAL-2026-001") == []
    events = [r["event_type"] for r in svc.conn.execute("SELECT event_type FROM audit_events")]
    assert "SYNC_REFUSED" in events


def test_sync_payload_carries_version_and_layers(service_factory):
    svc = service_factory()
    _approved_auto(svc)
    svc.sync("DEAL-2026-002")
    row = _crm_rows(svc, "DEAL-2026-002")[0]
    assert svc.view("DEAL-2026-002").version_hash in row["payload_json"]
    assert ce.SYNC_ACTOR == "system"


def test_payload_tamper_with_matching_hash_is_caught(service_factory, monkeypatch):
    # The attacker rewrites payload_json but keeps payload_hash. Read-back must recompute and fail.
    svc = service_factory()
    _approved_auto(svc)
    original = svc.crm.write

    def write_then_tamper_json(key, external_id, deal_id, payload_json, digest):
        outcome = original(key, external_id, deal_id, payload_json, digest)
        svc.conn.execute("UPDATE crm_sandbox_opportunities SET payload_json='{\"status\":\"FORGED\"}' "
                         "WHERE external_id=?", (external_id,))
        return outcome

    monkeypatch.setattr(svc.crm, "write", write_then_tamper_json)
    with pytest.raises(DealServiceError, match="read-back"):
        svc.sync("DEAL-2026-002")
    events = [r["event_type"] for r in svc.conn.execute("SELECT event_type FROM audit_events")]
    assert "CRM_SYNC_VERIFICATION_FAILED" in events
