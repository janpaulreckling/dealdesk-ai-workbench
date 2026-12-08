"""4F: approval matrix. Boundaries, highest-tier-wins, ramp minimum, independent legal track."""

import pytest

from src import commercial_engine as ce
from src.term_reconciliation import MockExtractor, load_intake, load_crm_rows
from src.commercial_engine import evaluate

AUTO, AE, DDA, VP, CFO = (
    "SYSTEM_AUTO_APPROVE", "AE", "Deal Desk Analyst", "VP Finance", "CFO / Executive Approver",
)


# ---- effective discount band (inclusive upper bounds)

@pytest.mark.parametrize("headline, expected", [
    ("10.00", AUTO), ("10.01", AE),
    ("15.00", AE), ("15.01", DDA),
    ("25.00", DDA), ("25.01", VP),
    ("40.00", VP), ("40.01", CFO),
])
def test_effective_discount_boundaries(make_terms, routing_of, headline, expected):
    # Equal list/realized and delivery small so only the discount trigger matters.
    routing = routing_of(make_terms(list_value="100000", headline=headline, delivery="0"))
    assert routing.triggers["effective_discount_pct"] == expected


# ---- DCM band (inclusive lower bounds)

@pytest.mark.parametrize("delivery, dcm, expected", [
    ("35000", "65.00", AUTO), ("35010", "64.99", AE),
    ("45000", "55.00", AE), ("45010", "54.99", DDA),
])
def test_dcm_boundaries(make_terms, routing_of, delivery, dcm, expected):
    routing = routing_of(make_terms(list_value="100000", headline="0", delivery=delivery))
    assert routing.triggers["deal_contribution_margin_pct"] == expected


# ---- realized revenue band

@pytest.mark.parametrize("list_value, expected", [
    ("100000.00", AUTO), ("100000.01", AE),
    ("250000.00", AE), ("250000.01", VP),
    ("500000.00", VP), ("500000.01", CFO),
])
def test_realized_revenue_boundaries(make_terms, routing_of, list_value, expected):
    routing = routing_of(make_terms(list_value=list_value, headline="0", delivery="0"))
    assert routing.triggers["realized_revenue"] == expected


# ---- partner commission band

@pytest.mark.parametrize("commission, expected", [
    ("10.00", AUTO), ("10.01", AE), ("15.01", DDA), ("20.01", VP),
])
def test_partner_commission_boundaries(make_terms, routing_of, commission, expected):
    routing = routing_of(make_terms(list_value="100000", headline="0", delivery="10000", commission=commission))
    assert routing.triggers["partner_commission_pct"] == expected


# ---- highest tier wins across independent triggers

def test_highest_financial_tier_wins(make_terms, routing_of):
    # Discount 0% -> AUTO; realized 400,000 -> VP Finance: VP must win.
    routing = routing_of(make_terms(list_value="400000", headline="0", delivery="0"))
    assert routing.triggers["effective_discount_pct"] == AUTO
    assert routing.triggers["realized_revenue"] == VP
    assert routing.tier == VP


def test_headline_would_misroute_signature_deal(make_terms, routing_of, config):
    # Headline 15% alone -> AE; effective 36.25% -> VP Finance (the Signature point).
    headline_only = ce._band_by_max(
        ce.Decimal("15"), config.matrix["triggers"]["effective_discount_pct"]["bands"])
    assert headline_only == AE
    sig = routing_of(make_terms(list_value="240000", headline="15", delivery="42000", commission="10",
                                fractions=["1"] * 9 + ["0"] * 3))
    assert sig.triggers["effective_discount_pct"] == VP
    assert sig.tier == VP


# ---- ramp minimum tier

def test_ramp_forces_minimum_tier_even_when_other_triggers_are_auto(make_terms, routing_of):
    fractions = ["0.8"] * 3 + ["1"] * 9
    terms = make_terms(list_value="100000", headline="0", delivery="0", fractions=fractions)
    routing = routing_of(terms)
    assert routing.triggers["effective_discount_pct"] == AUTO
    assert routing.triggers["ramp"] == DDA
    assert routing.tier == DDA


# ---- legal track is independent and never auto-approved

def test_legal_clause_opens_legal_track_without_changing_financial_tier(make_terms, routing_of):
    terms = make_terms(list_value="60000", headline="10", delivery="15000")
    without = routing_of(terms, legal_clauses=())
    with_clause = routing_of(terms, legal_clauses=("Unlimited liability",))
    assert without.legal_status == "NOT_REQUIRED"
    assert with_clause.legal_status == "LEGAL_REVIEW_REQUIRED"
    assert with_clause.tier == without.tier == AUTO


# ---- the CRM extract, routed through the real document pipeline

EXPECTED_CRM_TIERS = {
    "DEAL-2026-001": ("VP Finance", "NOT_REQUIRED"),
    "DEAL-2026-002": (AUTO, "NOT_REQUIRED"),
    "DEAL-2026-003": (AE, "NOT_REQUIRED"),
    "DEAL-2026-004": (DDA, "NOT_REQUIRED"),
    "DEAL-2026-005": (VP, "NOT_REQUIRED"),
    "DEAL-2026-006": (VP, "NOT_REQUIRED"),
    "DEAL-2026-007": (CFO, "NOT_REQUIRED"),
    "DEAL-2026-008": (AUTO, "LEGAL_REVIEW_REQUIRED"),
    "DEAL-2026-009": (DDA, "NOT_REQUIRED"),
}


@pytest.mark.parametrize("deal_id", sorted(EXPECTED_CRM_TIERS))
def test_crm_deals_route_as_expected(workspace, config, deal_id):
    crm = load_crm_rows(workspace / "data" / "crm_accounts.csv")
    intake = load_intake(deal_id, workspace / "data", crm[deal_id], MockExtractor())
    assert intake.status == "OK", (intake.missing, intake.mismatches)
    ev = evaluate(intake.terms, intake.legal_clauses, intake.documents, config)
    tier, legal = EXPECTED_CRM_TIERS[deal_id]
    assert ev.routing.tier == tier
    assert ev.routing.legal_status == legal


def test_missing_mandatory_data_blocks_routing(workspace):
    crm = load_crm_rows(workspace / "data" / "crm_accounts.csv")
    intake = load_intake("DEAL-2026-010", workspace / "data", crm["DEAL-2026-010"], MockExtractor())
    assert intake.status == "BLOCKED_MISSING_DATA"
    assert intake.terms is None
    assert any("list_value" in m for m in intake.missing)
