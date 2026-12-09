"""Policy binding: an approval is bound to the policy it was routed under.

A changed approval matrix or commercial rule set must (a) change the version hash, (b) invalidate
existing approvals, and (c) block approve and sync until the deal is re-routed and re-approved.
"""

import copy
import dataclasses

import pytest

from src import commercial_engine as ce
from src.commercial_engine import DealServiceError
from src.rbac import AuthorizationError
from src.term_reconciliation import MockExtractor, load_crm_rows

DEAL = "DEAL-2026-001"
CFO_TIER = "CFO / Executive Approver"


def _tightened(config):
    """Same rules, but VP Finance now stops at 30 % effective discount instead of 40 %."""
    matrix = copy.deepcopy(config.matrix)
    matrix["triggers"]["effective_discount_pct"]["bands"][3]["max_inclusive"] = "30.00"
    return dataclasses.replace(config, matrix=matrix)


def _service_with(svc, config, workspace, directory):
    crm = load_crm_rows(workspace / "data" / "crm_accounts.csv")
    return ce.DealService(svc.conn, config, directory, MockExtractor(), workspace / "data", crm)


def _approved(svc):
    svc.intake(DEAL)
    svc.approve(DEAL, "vpf.demo.01", ce.TRACK_FIN)
    assert svc.view(DEAL).status == "APPROVED"


def test_policy_fingerprint_is_part_of_the_version_hash(config, make_terms):
    terms = make_terms(list_value="100000", headline="10", commission="10", delivery="5000")
    before = ce.evaluate(terms, [], [], config)
    after = ce.evaluate(terms, [], [], _tightened(config))
    assert before.version_hash != after.version_hash
    assert before.material["policy_fingerprint"] != after.material["policy_fingerprint"]


def test_policy_change_blocks_sync_and_invalidates_approval(service_factory, config, directory, workspace):
    svc = service_factory()
    _approved(svc)
    old_hash = svc.view(DEAL).version_hash

    tightened = _service_with(svc, _tightened(config), workspace, directory)
    with pytest.raises(DealServiceError, match="policy changed"):
        tightened.sync(DEAL)

    view = tightened.view(DEAL)
    assert view.status == "PENDING_REAPPROVAL"
    assert view.version_hash != old_hash
    assert view.financial_tier == CFO_TIER
    assert svc.conn.execute("SELECT COUNT(*) FROM crm_sandbox_opportunities").fetchone()[0] == 0, "no CRM write"
    assert svc.conn.execute(
        "SELECT COUNT(*) FROM approvals WHERE deal_id=? AND version_hash=? AND active=1", (DEAL, old_hash)
    ).fetchone()[0] == 0
    events = [r["event_type"] for r in svc.conn.execute("SELECT event_type FROM audit_events ORDER BY seq").fetchall()]
    assert "POLICY_CHANGED" in events


def test_approval_under_old_tier_is_refused_after_policy_change(service_factory, config, directory, workspace):
    svc = service_factory()
    _approved(svc)
    tightened = _service_with(svc, _tightened(config), workspace, directory)

    with pytest.raises(DealServiceError, match="policy changed"):
        tightened.approve(DEAL, "vpf.demo.01", ce.TRACK_FIN)
    # The re-routed deal needs the CFO; the former VP Finance approval grants nothing.
    with pytest.raises(AuthorizationError):
        tightened.approve(DEAL, "vpf.demo.01", ce.TRACK_FIN)


def test_sync_succeeds_after_reapproval_under_new_policy(service_factory, config, directory, workspace):
    svc = service_factory()
    _approved(svc)
    tightened = _service_with(svc, _tightened(config), workspace, directory)
    with pytest.raises(DealServiceError):
        tightened.sync(DEAL)

    tightened.approve(DEAL, "cfo.demo.01", ce.TRACK_FIN)
    assert tightened.view(DEAL).status == "APPROVED"
    result = tightened.sync(DEAL)
    assert result.read_back_ok
