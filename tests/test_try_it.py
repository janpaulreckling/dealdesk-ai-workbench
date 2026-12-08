"""Try-it runs (synthetic, user-edited text) use the same gate, waterfall and routing as the sandbox."""

from pathlib import Path

from src.commercial_engine import load_config
from src.try_it import run_trial, sample_texts

REPO = Path(__file__).resolve().parent.parent
CONFIG = load_config(REPO / "config")


def test_signature_text_reproduces_the_demo_numbers(tmp_path):
    texts = sample_texts("DEAL-2026-001")
    res = run_trial("DEAL-2026-001", texts["order_form"], texts["partner_agreement"], CONFIG, tmp_path)
    assert res["intake_status"] == "OK"
    assert res["tier"] == "VP Finance"
    assert res["layers"]["D_effective_discount_pct"] == "36.25"
    assert res["layers"]["F_deal_contribution_margin_pct"] == "62.55"
    assert res["layers"]["F_contribution"] == "95700.00"


def test_edited_headline_changes_the_routing_result(tmp_path):
    texts = sample_texts("DEAL-2026-002")
    res = run_trial("DEAL-2026-002", texts["order_form"], texts["partner_agreement"], CONFIG, tmp_path)
    assert res["intake_status"] == "OK"
    assert res["tier"] == "SYSTEM_AUTO_APPROVE"
    # Same deal with a larger headline: the engine must route differently, not reuse the old answer.
    edited = texts["order_form"].replace("Headline Discount: 10.00%", "Headline Discount: 30.00%")
    assert edited != texts["order_form"]
    # Documents and CRM must agree: an edited headline alone is reported as a mismatch, not routed.
    blocked = run_trial("DEAL-2026-002", edited, texts["partner_agreement"], CONFIG, tmp_path)
    assert blocked["intake_status"] == "BLOCKED_RECONCILIATION"
    # Editing the CRM value as well (what the try-it form does) routes the deal differently.
    res2 = run_trial("DEAL-2026-002", edited, texts["partner_agreement"], CONFIG, tmp_path,
                     crm_overrides={"headline_discount_pct": "30.00"})
    assert res2["intake_status"] == "OK"
    assert res2["tier"] != "SYSTEM_AUTO_APPROVE"


def test_concession_sentence_added_in_try_it_is_blocked(tmp_path):
    texts = sample_texts("DEAL-2026-001")
    edited = texts["order_form"].replace(
        "Months 10-12: 0% of monthly fee (complimentary, inside the Term)",
        "Months 10-12: 0% of monthly fee (complimentary, inside the Term). The supplier will credit back the first quarter.")
    res = run_trial("DEAL-2026-001", edited, texts["partner_agreement"], CONFIG, tmp_path)
    assert res["intake_status"] == "BLOCKED_RECONCILIATION"
    assert "layers" not in res


def test_workdir_is_removed_after_every_run(tmp_path):
    texts = sample_texts("DEAL-2026-001")
    run_trial("DEAL-2026-001", texts["order_form"], texts["partner_agreement"], CONFIG, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_unknown_deal_is_rejected(tmp_path):
    import pytest
    with pytest.raises(ValueError, match="unknown synthetic deal"):
        run_trial("DEAL-9999-999", "x", "", CONFIG, tmp_path)
