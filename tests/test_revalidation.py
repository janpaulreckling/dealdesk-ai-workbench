"""Revalidation of an approved deal against its authoritative documents and the active policy.

approve() and sync() re-check the current version before acting. If the documents or the policy
no longer yield a valid intake, the blocked status is persisted, active approvals are deactivated
(audit kept), and nothing is synced. A correction needs a fresh evaluation and fresh approvals.
A rejected amendment proposal must leave the approved version untouched.
"""

import copy
import dataclasses
import json

import pytest

from src import commercial_engine as ce
from src.commercial_engine import DealServiceError
from src.term_reconciliation import MockExtractor, load_crm_rows

DEAL = "DEAL-2026-001"
ORDER_FORM = "DEAL-2026-001_order_form.txt"
ACTOR_AE = "ae.demo.01"
ACTOR_VPF = "vpf.demo.01"


def _approve(svc):
    svc.intake(DEAL)
    svc.approve(DEAL, ACTOR_VPF, ce.TRACK_FIN)
    view = svc.view(DEAL)
    assert view.status == "APPROVED"
    return view.version_hash


def _active_approvals(svc):
    return svc.conn.execute(
        "SELECT COUNT(*) FROM approvals WHERE deal_id=? AND active=1", (DEAL,)
    ).fetchone()[0]


def _approval_rows(svc):
    rows = svc.conn.execute("SELECT version_hash, active FROM approvals WHERE deal_id=? ORDER BY id", (DEAL,))
    return [(r[0], r[1]) for r in rows.fetchall()]


def _crm_writes(svc):
    return svc.conn.execute("SELECT COUNT(*) FROM crm_sandbox_opportunities").fetchone()[0]


def _audit(svc, event_type):
    rows = svc.conn.execute(
        "SELECT payload_json FROM audit_events WHERE deal_id=? AND event_type=? ORDER BY seq", (DEAL, event_type)
    ).fetchall()
    return [json.loads(r["payload_json"]) for r in rows]


def _without_payment_terms(text):
    return "\n".join(line for line in text.splitlines() if "Payment Terms" not in line) + "\n"


def _with_unsupported_terms(text):
    return text.replace("Payment Terms: Net-30", "Payment Terms: Net-15")


def _tightened(config):
    """Same rules, but VP Finance now stops at 30 % effective discount instead of 40 %."""
    matrix = copy.deepcopy(config.matrix)
    matrix["triggers"]["effective_discount_pct"]["bands"][3]["max_inclusive"] = "30.00"
    return dataclasses.replace(config, matrix=matrix)


def _service_with_config(svc, config, workspace, directory):
    crm = load_crm_rows(workspace / "data" / "crm_accounts.csv")
    return ce.DealService(svc.conn, config, directory, MockExtractor(), workspace / "data", crm)


# 1) Current authoritative inputs become invalid -> revalidation blocks -> sync refused.
@pytest.mark.parametrize("corrupt, expected_status", [
    (_without_payment_terms, "NEEDS_CLARIFICATION"),
    (_with_unsupported_terms, "NEEDS_CLARIFICATION"),
])
def test_invalid_current_inputs_block_sync_and_invalidate_approvals(
        service_factory, workspace, corrupt, expected_status):
    svc = service_factory()
    old_hash = _approve(svc)
    path = workspace / "data" / "deal_documents" / ORDER_FORM
    path.write_text(corrupt(path.read_text(encoding="utf-8")), encoding="utf-8")

    with pytest.raises(DealServiceError, match=expected_status):
        svc.sync(DEAL)

    view = svc.view(DEAL)
    assert view.status == expected_status
    assert view.version_hash is None
    assert view.blocking, "the blocking reasons are visible on the deal"
    assert _active_approvals(svc) == 0
    assert _approval_rows(svc) == [(old_hash, 0)], "approval history is kept, but inactive"
    assert _crm_writes(svc) == 0, "no CRM write"

    invalidated = _audit(svc, "REVALIDATION_BLOCKED")
    assert len(invalidated) == 1
    assert invalidated[0]["affected_version_hash"] == old_hash
    assert invalidated[0]["status"] == expected_status
    assert invalidated[0]["trigger"] == "INPUTS_CHANGED"
    assert _audit(svc, "APPROVAL_INVALIDATED")[0]["old_version_hash"] == old_hash

    with pytest.raises(DealServiceError, match="nothing to approve"):
        svc.approve(DEAL, ACTOR_VPF, ce.TRACK_FIN)


# 2) Inputs are corrected -> old approvals remain invalid.
def test_corrected_inputs_need_fresh_evaluation_and_fresh_approval(service_factory, workspace):
    svc = service_factory()
    old_hash = _approve(svc)
    path = workspace / "data" / "deal_documents" / ORDER_FORM
    original = path.read_text(encoding="utf-8")
    path.write_text(_without_payment_terms(original), encoding="utf-8")
    with pytest.raises(DealServiceError):
        svc.sync(DEAL)

    path.write_text(original, encoding="utf-8")  # the correction
    view = svc.reevaluate(DEAL, ACTOR_AE)

    # The corrected version hashes to the same value as before, yet the old approval is not reused.
    assert view.version_hash == old_hash
    assert view.status == "PENDING_APPROVAL"
    assert _active_approvals(svc) == 0
    with pytest.raises(DealServiceError, match="sync refused"):
        svc.sync(DEAL)
    assert _crm_writes(svc) == 0

    svc.approve(DEAL, ACTOR_VPF, ce.TRACK_FIN)
    assert svc.view(DEAL).status == "APPROVED"
    assert [active for _, active in _approval_rows(svc)] == [0, 1], "only the fresh approval is active"
    svc.sync(DEAL)
    assert _crm_writes(svc) == 1


def test_reevaluate_refuses_deals_that_are_not_blocked(service_factory):
    svc = service_factory()
    _approve(svc)
    with pytest.raises(DealServiceError, match="blocked deals only"):
        svc.reevaluate(DEAL, ACTOR_AE)


# 3) A rejected proposed amendment does not corrupt the still-valid approved version.
def test_rejected_amendment_keeps_the_approved_version(service_factory, workspace):
    svc = service_factory()
    old_hash = _approve(svc)
    (workspace / "data" / "deal_documents" / "DEAL-2026-001_amendment_bad.txt").write_text(
        "Order Form Reference: DEAL-2026-001\nAmendment Reference: DEAL-2026-001-BAD\nPayment Terms: Net-15\n",
        encoding="utf-8",
    )

    with pytest.raises(DealServiceError, match="cannot be applied"):
        svc.change_terms(DEAL, "DEAL-2026-001_amendment_bad.txt", ACTOR_AE)

    view = svc.view(DEAL)
    assert view.status == "APPROVED"
    assert view.version_hash == old_hash
    assert _active_approvals(svc) == 1
    assert svc.conn.execute("SELECT amendments_json FROM deals WHERE deal_id=?", (DEAL,)).fetchone()[0] == "[]"
    assert _audit(svc, "REVALIDATION_BLOCKED") == []
    svc.sync(DEAL)
    assert _crm_writes(svc) == 1


# Policy drift and invalid inputs together: the block still persists and the policy change is audited.
def test_policy_change_with_invalid_inputs_persists_the_block(service_factory, config, workspace, directory):
    svc = service_factory()
    old_hash = _approve(svc)
    path = workspace / "data" / "deal_documents" / ORDER_FORM
    path.write_text(_without_payment_terms(path.read_text(encoding="utf-8")), encoding="utf-8")
    tightened = _service_with_config(svc, _tightened(config), workspace, directory)

    with pytest.raises(DealServiceError, match="NEEDS_CLARIFICATION"):
        tightened.sync(DEAL)

    assert tightened.view(DEAL).status == "NEEDS_CLARIFICATION"
    assert _active_approvals(tightened) == 0
    blocked = _audit(svc, "REVALIDATION_BLOCKED")
    assert blocked[0]["trigger"] == "POLICY_CHANGED"
    assert blocked[0]["affected_version_hash"] == old_hash
    assert _audit(svc, "POLICY_CHANGED"), "the policy change itself is audited"
    assert _crm_writes(svc) == 0


# Approval invalidation must not wait for someone to call approve() or sync(): a revalidation
# run on demand invalidates the approval as soon as the authoritative inputs stop supporting it.
def test_revalidate_on_demand_invalidates_approval_when_inputs_become_invalid(service_factory, workspace):
    svc = service_factory()
    old_hash = _approve(svc)
    path = workspace / "data" / "deal_documents" / ORDER_FORM
    path.write_text(_without_payment_terms(path.read_text(encoding="utf-8")), encoding="utf-8")

    # Nothing has touched the deal yet, so it still reads as approved with an active approval.
    assert svc.view(DEAL).status == "APPROVED"
    assert _active_approvals(svc) == 1

    view = svc.revalidate(DEAL, ACTOR_AE)

    assert view.status == "NEEDS_CLARIFICATION"
    assert _active_approvals(svc) == 0
    assert _approval_rows(svc) == [(old_hash, 0)]
    assert _audit(svc, "REVALIDATION_BLOCKED")[0]["affected_version_hash"] == old_hash
    assert _crm_writes(svc) == 0


def test_revalidate_on_unchanged_inputs_keeps_approval(service_factory):
    svc = service_factory()
    old_hash = _approve(svc)
    view = svc.revalidate(DEAL, ACTOR_AE)
    assert view.status == "APPROVED"
    assert view.version_hash == old_hash
    assert _active_approvals(svc) == 1
    svc.sync(DEAL)
    assert _crm_writes(svc) == 1
