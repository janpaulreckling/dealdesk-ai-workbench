"""Meilenstein 2: policy-constrained counter-offer search."""

from decimal import Decimal as D
from pathlib import Path

import pytest

from src import offer_optimizer as oo
from src.commercial_engine import load_config
from src.concession_engine import DealTerms

REPO = Path(__file__).resolve().parent.parent
CFG = load_config(REPO / "config")
TARGET_RANK = CFG.rank(CFG.levers["offer_constraints"]["target_tier"])


def signature(headline="15", fractions=None, legal=()):
    return DealTerms(
        deal_id="DEAL-2026-001", term_months=12, list_value=D("240000"),
        headline_discount_pct=D(headline),
        paid_month_fractions=fractions or tuple([D(1)] * 9 + [D(0)] * 3),
        partner_commission_pct=D("10"), direct_delivery_cost=D("42000"), payment_terms="Net-30",
    )


def run(terms, legal=()):
    return oo.optimize(terms, list(legal), [], CFG)


def test_signature_current_state_is_the_documented_one():
    res = run(signature())
    assert res.status == oo.STATUS_OK
    assert res.current.tier == "VP Finance"
    assert res.current.waterfall.effective_discount_pct == D("36.25")
    assert res.current.waterfall.contribution == D("95700.00")


def test_signature_offers_are_policy_conform_and_distinct():
    res = run(signature())
    assert 1 <= len(res.offers) <= 3
    keys = {(o.snapshot.tier, o.free_months) for o in res.offers}
    assert len(keys) == len(res.offers), "offers must be distinct alternatives"
    for o in res.offers:
        wf = o.snapshot.waterfall
        assert wf.effective_discount_pct < res.current.waterfall.effective_discount_pct
        assert CFG.rank(o.snapshot.tier) <= TARGET_RANK
        assert o.headline_pct >= D(CFG.levers["offer_constraints"]["headline_floor_pct"])
        assert o.snapshot.legal_status == res.current.legal_status


def test_offer_one_numbers_are_recomputed_by_hand():
    # 15% headline, months 10-12 turned into paid months: C = 204,000, E = 20,400, F = 141,600.
    res = run(signature())
    first = next(o for o in res.offers if o.free_months == 0)
    wf = first.snapshot.waterfall
    assert wf.realized_revenue == D("204000.00")
    assert wf.partner_commission == D("20400.00")
    assert wf.contribution == D("141600.00")
    assert wf.dcm_pct == D("69.41")
    assert first.deltas["cash_delta_over_term_usd"] == "51000.00"
    assert first.approval_roles == ("AE",)


def test_partner_commission_percentage_is_never_changed():
    for o in run(signature()).offers:
        assert o.snapshot.waterfall.partner_commission == o.snapshot.waterfall.realized_revenue * D("0.10")


def test_headline_reduction_is_bounded_by_config():
    res = run(signature())
    limit = D(CFG.levers["offer_constraints"]["max_headline_reduction_pts"])
    for o in res.offers:
        assert D("15") - o.headline_pct <= limit


def test_search_is_deterministic():
    a = [(o.offer_id, o.deltas) for o in run(signature()).offers]
    b = [(o.offer_id, o.deltas) for o in run(signature()).offers]
    assert a == b


def test_already_within_target_needs_no_offer():
    res = run(signature(headline="5", fractions=tuple([D(1)] * 12)))
    assert res.status == oo.STATUS_ALREADY_WITHIN_TARGET
    assert res.offers == ()


def test_no_feasible_option_when_even_the_best_counter_stays_above_target():
    # 60% headline, no free months: the floor and the 5-point reduction cannot reach the target tier.
    res = run(signature(headline="60", fractions=tuple([D(1)] * 12)))
    assert res.status == oo.STATUS_NO_FEASIBLE
    assert res.offers == ()


def test_legal_clause_keeps_legal_track_and_does_not_block_the_search():
    res = run(signature(), legal=["Unlimited liability"])
    assert res.current.legal_status == "LEGAL_REVIEW_REQUIRED"
    assert res.status == oo.STATUS_OK
    assert all(o.snapshot.legal_status == "LEGAL_REVIEW_REQUIRED" for o in res.offers)


def test_not_modeled_items_are_listed_not_invented():
    res = run(signature())
    text = " ".join(res.not_modeled)
    assert "partner_commission" in text
    assert "onboarding_fee" not in text and "payment_terms" not in text and "sla" not in text.lower()


@pytest.mark.parametrize("bad", ["-1", "100"])
def test_invalid_headline_is_refused_by_the_waterfall(bad):
    from src.concession_engine import InvalidTermsError
    with pytest.raises((InvalidTermsError, ValueError)):
        run(signature(headline=bad))


def test_config_load_rejects_non_positive_headline_step(tmp_path):
    import json, shutil
    src_dir = Path(__file__).resolve().parents[1] / "config"
    for name in ("commercial_rules.json", "approval_matrix.json", "negotiation_levers.json"):
        shutil.copy(src_dir / name, tmp_path / name)
    levers = json.loads((tmp_path / "negotiation_levers.json").read_text(encoding="utf-8"))
    levers["offer_constraints"]["headline_step_pts"] = "0.00"
    (tmp_path / "negotiation_levers.json").write_text(json.dumps(levers), encoding="utf-8")
    with pytest.raises(ValueError, match="headline_step_pts must be > 0"):
        load_config(tmp_path)
