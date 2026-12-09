"""Onboarding fee, waiver, SLA tier and payment terms: waterfall, validation, hash, defaults, optimizer."""

import dataclasses
from decimal import Decimal as D
from pathlib import Path

import pytest

from src import offer_optimizer as oo
from src.commercial_engine import deal_version_hash, load_config, material_payload
from src.concession_engine import DealTerms, InvalidTermsError, compute_waterfall, q_money
from src.term_reconciliation import MockExtractor, load_crm_rows, load_intake

REPO = Path(__file__).resolve().parent.parent
CFG = load_config(REPO / "config")
POLICY = CFG.policy
DOCS = [{"name": "d.txt", "sha256": "a" * 64}]


def sig(**over):
    base = dict(deal_id="DEAL-2026-001", term_months=12, list_value=D("240000"),
                headline_discount_pct=D("15"), paid_month_fractions=tuple([D(1)] * 9 + [D(0)] * 3),
                partner_commission_pct=D("10"), direct_delivery_cost=D("42000"), payment_terms="Net-30")
    base.update(over)
    return DealTerms(**base)


def test_policy_is_labelled_prototype_default():
    assert POLICY["status"] == "prototype_default_policy"
    assert CFG.levers["policy_status"] == "prototype_default_policy"
    assert CFG.levers["offer_constraints"]["status"] == "prototype_default_policy"


def test_defaults_leave_signature_numbers_unchanged():
    w = compute_waterfall(sig(), POLICY)
    assert (w.list_value, w.contract_value, w.realized_revenue) == (D("240000.00"), D("204000.00"), D("153000.00"))
    assert (w.effective_discount_pct, w.partner_commission, w.contribution, w.dcm_pct) == (
        D("36.25"), D("15300.00"), D("95700.00"), D("62.55"))
    assert w.financing_cost == D("0.00") and w.incremental_sla_delivery_cost == D("0.00")


def test_net60_financing_hand_check():
    w = compute_waterfall(sig(payment_terms="Net-60"), POLICY)
    expected = q_money(D("153000") * D(POLICY["cost_of_capital_pct_annual"]) / 100 * 30 / 365)
    assert expected == D("1257.53")
    assert w.financing_cost == D("1257.53")
    # Financing is kept out of gross contribution and DCM; it only shows in the separately labeled metric.
    assert w.contribution == D("95700.00") and w.dcm_pct == D("62.55")
    assert w.contribution_after_financing == D("95700.00") - D("1257.53")
    assert w.realized_revenue == D("153000.00")  # financing is a cost, not a discount


@pytest.mark.parametrize("terms, days", [("Net-30", 0), ("Net-45", 15), ("Net-90", 60)])
def test_financing_scales_with_days_beyond_baseline(terms, days):
    w = compute_waterfall(sig(payment_terms=terms), POLICY)
    assert w.financing_cost == q_money(D("153000") * D("0.10") * days / 365)


def test_custom_incremental_sla_delivery_cost_comes_from_policy_and_lowers_contribution():
    base = compute_waterfall(sig(), POLICY)
    w = compute_waterfall(sig(sla_tier="custom_sla"), POLICY)
    assert w.incremental_sla_delivery_cost == D(POLICY["incremental_sla_delivery_cost_usd"]["custom_sla"]) == D("6000.00")
    assert w.contribution == base.contribution - D("6000.00")
    changed = dict(POLICY, incremental_sla_delivery_cost_usd={"standard": "0.00", "custom_sla": "1000.00"})
    assert compute_waterfall(sig(sla_tier="custom_sla"), changed).contribution == base.contribution - D("1000.00")


def test_onboarding_fee_and_waiver_layers():
    charged = compute_waterfall(sig(onboarding_fee_list=D("10000")), POLICY)
    assert charged.list_value == D("250000.00")  # A
    assert charged.contract_value == D("214000.00")  # B
    assert charged.realized_revenue == D("163000.00")  # C = 153000 + 10000
    assert charged.onboarding_charged == D("10000.00")
    waived = compute_waterfall(sig(onboarding_fee_list=D("10000"), waived_implementation_fee=True), POLICY)
    assert waived.list_value == D("250000.00") and waived.contract_value == D("214000.00")
    assert waived.realized_revenue == D("153000.00") and waived.onboarding_charged == D("0.00")
    assert waived.effective_discount_pct == D("38.80")  # (1 - 153000/250000) * 100
    assert waived.effective_discount_pct > charged.effective_discount_pct


def test_new_layer_keys_are_present_and_stable():
    layers = compute_waterfall(sig(), POLICY).as_layers()
    for key in ("A_onboarding_fee", "C_onboarding_charged", "F_incremental_sla_delivery_cost", "F_financing_cost"):
        assert key in layers
    assert layers["C_realized_revenue"] == "153000.00"


@pytest.mark.parametrize("over", [
    {"onboarding_fee_list": D("-1")}, {"sla_tier": "gold"}, {"payment_terms": "Net-15"},
    {"waived_implementation_fee": "yes"},
])
def test_validate_rejects_bad_new_fields(over):
    with pytest.raises(InvalidTermsError):
        compute_waterfall(sig(**over), POLICY)


def test_policy_is_required():
    with pytest.raises(TypeError):
        compute_waterfall(sig())


# ---- hash changes with every new material field

def _hash(terms):
    return deal_version_hash(material_payload(terms, [], DOCS))


@pytest.mark.parametrize("over", [
    {"onboarding_fee_list": D("5000")},
    {"waived_implementation_fee": True},
    {"sla_tier": "custom_sla"},
    {"payment_terms": "Net-60"},
])
def test_each_new_field_changes_the_hash(over):
    assert _hash(sig(**over)) != _hash(sig())


def test_hash_is_stable_for_equivalent_decimal_spellings():
    assert _hash(sig(onboarding_fee_list=D("5000.00"))) == _hash(sig(onboarding_fee_list=D("5000")))


def test_payload_contains_new_fields():
    p = material_payload(sig(payment_terms="Net-45"), [], DOCS)
    assert p["payment_terms"] == "Net-45" and p["sla_tier"] == "standard"
    assert p["onboarding_fee_list"] == "0" and p["waived_implementation_fee"] is False


# ---- intake defaults and notes

def test_intake_applies_defaults_and_records_notes():
    crm = load_crm_rows(REPO / "data" / "crm_accounts.csv")
    intake = load_intake("DEAL-2026-001", REPO / "data", crm["DEAL-2026-001"], MockExtractor())
    t = intake.terms
    assert (t.payment_terms, t.sla_tier, t.onboarding_fee_list, t.waived_implementation_fee) == (
        "Net-30", "standard", D("0"), False)
    # Payment terms come from the order form (no default); only sla_tier and fees still use prototype defaults.
    assert not any(n.startswith("payment_terms") for n in intake.notes)
    assert any(n.startswith("sla_tier not stated") for n in intake.notes)
    assert any(n.startswith("implementation_fee_list not stated") for n in intake.notes)


def test_crm_csv_has_no_new_columns():
    header = (REPO / "data" / "crm_accounts.csv").read_text(encoding="utf-8").splitlines()[0]
    for col in ("payment", "sla", "onboarding", "implementation"):
        assert col not in header.lower()


# ---- optimizer levers

def _fee_deal(**over):
    base = dict(onboarding_fee_list=D("30000"), waived_implementation_fee=True, list_value=D("100000"),
                partner_commission_pct=D("0"), direct_delivery_cost=D("20000"),
                paid_month_fractions=tuple([D(1)] * 12), headline_discount_pct=D("10"))
    base.update(over)
    return sig(**base)


def test_restore_fee_lever_only_when_waived_and_list_positive():
    res = oo.optimize(_fee_deal(), [], DOCS, CFG)
    assert res.current.waterfall.effective_discount_pct > D("10")
    restoring = [o for o in res.offers if not o.implementation_fee_waived]
    assert res.status == oo.STATUS_OK and restoring
    assert all(o.snapshot.waterfall.effective_discount_pct < res.current.waterfall.effective_discount_pct
               for o in res.offers)
    assert res.current.tier == "VP Finance" and CFG.rank(res.offers[0].snapshot.tier) <= CFG.rank("Deal Desk Analyst")
    # not waived: no restore option is ever offered
    not_waived = oo.optimize(_fee_deal(waived_implementation_fee=False, headline_discount_pct=D("20")),
                             [], DOCS, CFG)
    assert all(not o.implementation_fee_waived for o in not_waived.offers)
    # waived but list fee 0: nothing to restore, the flag stays as it is
    zero_fee = oo.optimize(_fee_deal(onboarding_fee_list=D("0"), headline_discount_pct=D("20")), [], DOCS, CFG)
    assert all(o.implementation_fee_waived is True for o in zero_fee.offers)


def test_payment_terms_only_shorten_and_sla_only_to_standard():
    deal = _fee_deal(payment_terms="Net-90", sla_tier="custom_sla")
    res = oo.optimize(deal, [], DOCS, CFG)
    days = lambda t: int(t.split("-")[1])
    assert all(days(o.payment_terms) <= 90 for o in res.offers)
    assert all(o.sla_tier in ("custom_sla", "standard") for o in res.offers)
    short = oo.optimize(_fee_deal(payment_terms="Net-30"), [], DOCS, CFG)
    assert all(o.payment_terms == "Net-30" for o in short.offers)
    std = oo.optimize(_fee_deal(sla_tier="standard"), [], DOCS, CFG)
    assert all(o.sla_tier == "standard" for o in std.offers)


def test_payment_and_sla_alone_are_infeasible_because_discount_does_not_drop():
    deal = sig(paid_month_fractions=tuple([D(1)] * 12), headline_discount_pct=D("10"),
               payment_terms="Net-90", sla_tier="custom_sla")
    res = oo.optimize(deal, [], DOCS, CFG)
    assert all(o.snapshot.waterfall.effective_discount_pct < res.current.waterfall.effective_discount_pct
               for o in res.offers)


def test_distinct_offers_include_new_lever_values():
    res = oo.optimize(_fee_deal(payment_terms="Net-90", sla_tier="custom_sla"), [], DOCS, CFG)
    keys = [(o.snapshot.tier, o.free_months, o.implementation_fee_waived, o.payment_terms, o.sla_tier)
            for o in res.offers]
    assert len(keys) == len(set(keys))


def test_not_modeled_keeps_only_partner_commission():
    assert len(CFG.levers["offer_constraints"]["not_modeled"]) == 1
    assert CFG.levers["offer_constraints"]["not_modeled"][0].startswith("partner_commission")
