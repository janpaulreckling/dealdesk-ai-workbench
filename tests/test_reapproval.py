"""4F: deal_version_hash completeness and re-approval invalidation (service level, SQLite-backed)."""

import re
from decimal import Decimal

import pytest

from src import commercial_engine as ce
from src.commercial_engine import DealServiceError, deal_version_hash, material_payload
from src.concession_engine import DealTerms
from src.rbac import AuthorizationError

HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _terms(**over):
    base = dict(
        deal_id="DEAL-X", term_months=12, list_value=Decimal("240000"),
        headline_discount_pct=Decimal("15"),
        paid_month_fractions=tuple([Decimal(1)] * 9 + [Decimal(0)] * 3),
        partner_commission_pct=Decimal("10"), direct_delivery_cost=Decimal("42000"),
        payment_terms="Net-30",
    )
    base.update(over)
    return DealTerms(**base)


DOCS = [{"name": "DEAL-X_order_form.txt", "sha256": "a" * 64}]


def _hash(terms=None, legal=(), docs=None):
    return deal_version_hash(material_payload(terms or _terms(), list(legal), docs or DOCS))


# ---- hash properties

def test_hash_is_full_sha256_hex():
    assert HEX64.match(_hash())


def test_hash_is_deterministic_and_order_independent():
    a = material_payload(_terms(), ["b", "a"], DOCS)
    b = material_payload(_terms(), ["a", "b"], list(reversed(DOCS)))
    assert deal_version_hash(a) == deal_version_hash(b)


def test_hash_ignores_decimal_scale():
    assert _hash(_terms(list_value=Decimal("240000.00"))) == _hash(_terms(list_value=Decimal("240000")))


@pytest.mark.parametrize("change", [
    dict(paid_month_fractions=tuple([Decimal(1)] * 8 + [Decimal(0)] * 4)),  # one more free month
    dict(headline_discount_pct=Decimal("15.01")),
    dict(partner_commission_pct=Decimal("10.5")),
    dict(direct_delivery_cost=Decimal("42001")),
    dict(list_value=Decimal("240001")),
    dict(term_months=13, paid_month_fractions=tuple([Decimal(1)] * 9 + [Decimal(0)] * 4)),
])
def test_hash_changes_on_every_material_term(change):
    assert _hash(_terms(**change)) != _hash()


def test_hash_changes_when_legal_clause_added():
    assert _hash(legal=["Unlimited liability"]) != _hash()


def test_hash_changes_when_source_document_changes():
    changed = [{"name": "DEAL-X_order_form.txt", "sha256": "b" * 64}]
    assert _hash(docs=changed) != _hash()


def test_hash_changes_when_amendment_document_added():
    extra = DOCS + [{"name": "DEAL-X_amendment_01.txt", "sha256": "c" * 64}]
    assert _hash(docs=extra) != _hash()


# ---- service-level re-approval

def _approved_signature(svc):
    svc.intake("DEAL-2026-001")
    svc.approve("DEAL-2026-001", "vpf.demo.01", ce.TRACK_FIN)
    assert svc.view("DEAL-2026-001").status == "APPROVED"


def test_amendment_after_approval_invalidates_and_requires_reapproval(service_factory):
    svc = service_factory()
    _approved_signature(svc)
    old_hash = svc.view("DEAL-2026-001").version_hash

    view = svc.change_terms("DEAL-2026-001", "DEAL-2026-001_amendment_01.txt", "ae.demo.01")

    assert view.status == "PENDING_REAPPROVAL"
    assert view.reapproval_required is True
    assert view.version_hash != old_hash
    assert view.financial_tier == "CFO / Executive Approver"
    old_rows = svc.conn.execute(
        "SELECT active FROM approvals WHERE deal_id=? AND version_hash=?", ("DEAL-2026-001", old_hash)
    ).fetchall()
    assert old_rows and all(r["active"] == 0 for r in old_rows), "old approvals kept for audit, deactivated"


def test_sync_refused_during_reapproval(service_factory):
    svc = service_factory()
    _approved_signature(svc)
    svc.change_terms("DEAL-2026-001", "DEAL-2026-001_amendment_01.txt", "ae.demo.01")
    with pytest.raises(DealServiceError, match="PENDING_REAPPROVAL"):
        svc.sync("DEAL-2026-001")


def test_old_tier_cannot_reapprove_new_version(service_factory):
    svc = service_factory()
    _approved_signature(svc)
    svc.change_terms("DEAL-2026-001", "DEAL-2026-001_amendment_01.txt", "ae.demo.01")
    with pytest.raises(AuthorizationError, match="insufficient authority"):
        svc.approve("DEAL-2026-001", "vpf.demo.01", ce.TRACK_FIN)


def test_cfo_reapproval_restores_approved(service_factory):
    svc = service_factory()
    _approved_signature(svc)
    svc.change_terms("DEAL-2026-001", "DEAL-2026-001_amendment_01.txt", "ae.demo.01")
    view = svc.approve("DEAL-2026-001", "cfo.demo.01", ce.TRACK_FIN)
    assert view.status == "APPROVED"
    assert view.reapproval_required is False


def test_edited_source_document_yields_new_version_hash(service_factory, workspace):
    # Any byte change in a source document changes the hash, so a fresh intake is a new version.
    svc = service_factory(db_name="doc_edit.db")
    svc.intake("DEAL-2026-001")
    old = svc.view("DEAL-2026-001").version_hash
    order_form = workspace / "data" / "deal_documents" / "DEAL-2026-001_order_form.txt"
    order_form.write_text(order_form.read_text(encoding="utf-8") + "Note: edited\n", encoding="utf-8")
    fresh = service_factory(db_name="doc_edit_fresh.db")
    view = fresh.intake("DEAL-2026-001")
    assert view.version_hash != old
    assert view.status == "PENDING_APPROVAL"


def test_rejected_approval_is_audited_and_grants_nothing(service_factory):
    svc = service_factory()
    svc.intake("DEAL-2026-001")
    with pytest.raises(AuthorizationError):
        svc.approve("DEAL-2026-001", "ae.demo.01", ce.TRACK_FIN)
    assert svc.view("DEAL-2026-001").status == "PENDING_APPROVAL"
    events = [r["event_type"] for r in svc.conn.execute("SELECT event_type FROM audit_events")]
    assert "APPROVAL_REJECTED" in events


def test_missing_amendment_blocks_and_is_audited(service_factory):
    svc = service_factory()
    _approved_signature(svc)
    with pytest.raises(DealServiceError, match="cannot be applied"):
        svc.change_terms("DEAL-2026-001", "missing_amendment.txt", "ae.demo.01")
    events = [r["event_type"] for r in svc.conn.execute("SELECT event_type FROM audit_events")]
    assert "AMENDMENT_BLOCKED" in events
    assert svc.view("DEAL-2026-001").status == "APPROVED", "a blocked amendment must not change the approval"


def test_auto_approved_deal_is_approved_without_human(service_factory):
    svc = service_factory()
    view = svc.intake("DEAL-2026-002")
    assert view.status == "APPROVED"
    approver = svc.conn.execute(
        "SELECT approver_id FROM approvals WHERE deal_id='DEAL-2026-002' AND active=1").fetchone()
    assert approver["approver_id"] == "system"


def test_legal_deal_stays_pending_until_legal_approves(service_factory):
    svc = service_factory()
    assert svc.intake("DEAL-2026-008").status == "PENDING_LEGAL_REVIEW"
    with pytest.raises(AuthorizationError):
        svc.approve("DEAL-2026-008", "vpf.demo.01", ce.TRACK_LEGAL)
    assert svc.approve("DEAL-2026-008", "legal.demo.01", ce.TRACK_LEGAL).status == "APPROVED"


def test_amender_cannot_approve_the_version_they_amended(service_factory, workspace):
    # DEAL-2026-009 is a Deal Desk Analyst tier deal. The analyst has the authority to approve it,
    # but must not approve a version they produced themselves. Another approver may.
    (workspace / "data" / "deal_documents" / "DEAL-2026-009_amendment_01.txt").write_text(
        "ORDER FORM AMENDMENT 01 (SYNTHETIC DEMO DOCUMENT)\n"
        "Order Form Reference: DEAL-2026-009\n"
        "Amendment Reference: DEAL-2026-009-A01\n"
        "Paid Schedule:\n"
        "Months 1-3: 90% of monthly fee (ramp period)\n"
        "Months 4-12: 100% of monthly fee\n",
        encoding="utf-8",
    )
    svc = service_factory()
    svc.intake("DEAL-2026-009")
    view = svc.change_terms("DEAL-2026-009", "DEAL-2026-009_amendment_01.txt", "dda.demo.01")
    assert view.financial_tier == "Deal Desk Analyst"

    with pytest.raises(AuthorizationError, match="amended this version"):
        svc.approve("DEAL-2026-009", "dda.demo.01", ce.TRACK_FIN)
    assert svc.view("DEAL-2026-009").status == "PENDING_APPROVAL"

    assert svc.approve("DEAL-2026-009", "vpf.demo.01", ce.TRACK_FIN).status == "APPROVED"
