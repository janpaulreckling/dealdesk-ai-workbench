"""Payment terms as an independent approval trigger (approval_matrix 1.1.0).

Net-30: no escalation. Net-45: at least Deal Desk Analyst. Net-60 / Net-90: at least VP Finance.
Missing or unsupported terms: NEEDS_CLARIFICATION, never a silent Net-30.
"""

import copy
import dataclasses
from decimal import Decimal as D

import pytest

from src import commercial_engine as ce
from src.commercial_engine import DealServiceError
from src.term_reconciliation import MockExtractor, load_crm_rows

DEAL = "DEAL-2026-001"
CFO = "CFO / Executive Approver"
VP = "VP Finance"
DDA = "Deal Desk Analyst"
AUTO = "SYSTEM_AUTO_APPROVE"


def _order_form(workspace):
    return workspace / "data" / "deal_documents" / f"{DEAL}_order_form.txt"


def _crm_count(svc):
    return svc.conn.execute("SELECT COUNT(*) FROM crm_sandbox_opportunities").fetchone()[0]


# 1. Otherwise auto-eligible deals, one per supported term.
#    List 100k, no headline discount, fully paid, no commission, no delivery cost: every other trigger is AUTO.

@pytest.mark.parametrize("term,tier", [("Net-30", AUTO), ("Net-45", DDA), ("Net-60", VP), ("Net-90", VP)])
def test_auto_eligible_deal_is_escalated_only_by_payment_terms(config, make_terms, term, tier):
    terms = make_terms(list_value="100000", headline="0", delivery="0", commission="0", payment_terms=term)
    ev = ce.evaluate(terms, [], [], config)
    assert ev.routing.triggers["payment_terms"] == tier
    assert ev.routing.tier == tier
    others = {k: v for k, v in ev.routing.triggers.items() if k != "payment_terms"}
    assert set(others.values()) == {AUTO}


# 2. Net-90 combined with a CFO-level trigger: payment terms must not downgrade the CFO requirement.

def test_net90_with_cfo_trigger_stays_cfo(config, make_terms):
    terms = make_terms(list_value="100000", headline="45", delivery="0", commission="0", payment_terms="Net-90")
    ev = ce.evaluate(terms, [], [], config)
    assert ev.routing.triggers["effective_discount_pct"] == CFO
    assert ev.routing.triggers["payment_terms"] == VP
    assert ev.routing.tier == CFO


def test_payment_trigger_is_independent_of_profitability(config, make_terms):
    # DCM is 100 % here (no delivery cost): the most profitable deal still needs VP Finance on Net-60.
    terms = make_terms(list_value="100000", headline="0", delivery="0", commission="0", payment_terms="Net-60")
    ev = ce.evaluate(terms, [], [], config)
    assert ev.waterfall.dcm_pct == D("100.00")
    assert ev.routing.tier == VP


def test_financing_is_kept_out_of_dcm_and_shown_separately(config, make_terms):
    net30 = ce.evaluate(make_terms(list_value="240000", headline="15", commission="10", delivery="42000",
                                   fractions=["1"] * 9 + ["0"] * 3, payment_terms="Net-30"), [], [], config)
    net90 = ce.evaluate(make_terms(list_value="240000", headline="15", commission="10", delivery="42000",
                                   fractions=["1"] * 9 + ["0"] * 3, payment_terms="Net-90"), [], [], config)
    assert net90.waterfall.financing_cost > 0
    assert net90.waterfall.dcm_pct == net30.waterfall.dcm_pct == D("62.55")
    assert net90.waterfall.contribution == net30.waterfall.contribution
    assert net90.waterfall.contribution_after_financing < net30.waterfall.contribution_after_financing


# 3. Missing and unsupported payment terms at intake.

@pytest.mark.parametrize("replacement", [None, "Payment Terms: Net-120", "Payment Terms: Net 30 days"])
def test_missing_or_unsupported_payment_terms_need_clarification(service_factory, workspace, replacement):
    f = _order_form(workspace)
    text = f.read_text(encoding="utf-8").replace("Payment Terms: Net-30\n", "" if replacement is None else replacement + "\n")
    f.write_text(text, encoding="utf-8")

    svc = service_factory()
    view = svc.intake(DEAL)

    assert view.status == "NEEDS_CLARIFICATION"
    assert view.version_hash is None and view.financial_tier is None
    assert any(b.startswith("payment_terms") for b in view.blocking)
    with pytest.raises(DealServiceError):
        svc.approve(DEAL, "vpf.demo.01", ce.TRACK_FIN)
    with pytest.raises(DealServiceError):
        svc.sync(DEAL)
    assert _crm_count(svc) == 0


def test_missing_terms_are_never_defaulted_to_net30(workspace):
    from src.term_reconciliation import load_intake
    f = _order_form(workspace)
    f.write_text(f.read_text(encoding="utf-8").replace("Payment Terms: Net-30\n", ""), encoding="utf-8")
    crm = load_crm_rows(workspace / "data" / "crm_accounts.csv")[DEAL]
    intake = load_intake(DEAL, workspace / "data", crm, MockExtractor())
    assert intake.status == "NEEDS_CLARIFICATION"
    assert intake.terms is None
    assert not any("Net-30" in n for n in intake.notes)


# 4. Approved Net-30 deal amended to Net-90: approval invalidated, no sync, fresh approval required.

def test_net30_approval_amended_to_net90_needs_fresh_approval(service_factory, workspace):
    svc = service_factory()
    svc.intake(DEAL)
    svc.approve(DEAL, "vpf.demo.01", ce.TRACK_FIN)
    assert svc.view(DEAL).status == "APPROVED"
    old_hash = svc.view(DEAL).version_hash

    amendment = "DEAL-2026-001_amendment_payment_net90.txt"
    (workspace / "data" / "deal_documents" / amendment).write_text(
        "ORDER FORM AMENDMENT - payment terms (SYNTHETIC TEST)\n"
        "Order Form Reference: DEAL-2026-001\n"
        "Amendment Reference: DEAL-2026-001-PT90\n"
        "Payment Terms: Net-90\n",
        encoding="utf-8",
    )
    view = svc.change_terms(DEAL, amendment, "ae.demo.01")

    assert view.status == "PENDING_REAPPROVAL"
    assert view.version_hash != old_hash
    assert view.triggers["payment_terms"] == VP
    assert view.financial_tier == VP
    with pytest.raises(DealServiceError):
        svc.sync(DEAL)
    assert _crm_count(svc) == 0
    active_old = svc.conn.execute(
        "SELECT COUNT(*) FROM approvals WHERE deal_id=? AND version_hash=? AND active=1", (DEAL, old_hash)
    ).fetchone()[0]
    assert active_old == 0

    svc.approve(DEAL, "vpf.demo.01", ce.TRACK_FIN)  # fresh approval of the new version
    assert svc.view(DEAL).status == "APPROVED"
    assert svc.sync(DEAL).read_back_ok
    assert _crm_count(svc) == 1


# 5. A change of the payment-term policy invalidates existing approvals through policy binding.

def test_payment_term_policy_change_invalidates_existing_approval(service_factory, config, directory, workspace):
    svc = service_factory()
    svc.intake(DEAL)
    svc.approve(DEAL, "vpf.demo.01", ce.TRACK_FIN)
    old_hash = svc.view(DEAL).version_hash
    tier_before = svc.view(DEAL).financial_tier

    matrix = copy.deepcopy(config.matrix)
    matrix["triggers"]["payment_terms"]["minimum_tier_by_term"]["Net-30"] = VP  # tighter, same final tier
    crm = load_crm_rows(workspace / "data" / "crm_accounts.csv")
    tightened = ce.DealService(svc.conn, dataclasses.replace(config, matrix=matrix), directory,
                               MockExtractor(), workspace / "data", crm)
    with pytest.raises(DealServiceError, match="policy changed"):
        tightened.sync(DEAL)

    view = tightened.view(DEAL)
    assert view.financial_tier == tier_before
    assert view.version_hash != old_hash
    assert view.status == "PENDING_REAPPROVAL"
    assert _crm_count(svc) == 0
    tightened.approve(DEAL, "vpf.demo.01", ce.TRACK_FIN)
    assert tightened.view(DEAL).status == "APPROVED"


# 6. The partner payout clause is never the customer's payment term.

@pytest.mark.parametrize("extra", [None, "Invoices are payable within 60 days of receipt."])
def test_partner_clause_alone_does_not_state_customer_terms(service_factory, workspace, extra):
    f = _order_form(workspace)
    f.write_text(f.read_text(encoding="utf-8").replace("Payment Terms: Net-30\n", ""), encoding="utf-8")
    partner = workspace / "data" / "deal_documents" / f"{DEAL}_partner_agreement.txt"
    if extra:
        partner.write_text(partner.read_text(encoding="utf-8") + extra + "\n", encoding="utf-8")

    svc = service_factory()
    view = svc.intake(DEAL)

    assert "Payment Terms: Net 30 after customer cash receipt" in partner.read_text(encoding="utf-8")
    assert view.status == "NEEDS_CLARIFICATION"
    assert view.financial_tier is None
    assert any(b.startswith("payment_terms") for b in view.blocking)
