"""Holdout regressions: the real pipeline must reproduce expected_by_spec for every holdout case.

Plus the prose free-month reconciliation, the unparsed-concession guard and unit tests for each
prose/anchored extraction rule.
"""

import json
import shutil
from decimal import Decimal
from pathlib import Path

import pytest

from src import commercial_engine as ce
from src import rbac, state_store
from src.term_reconciliation import (
    FieldRecord, LiveExtractor, MockExtractor, ExcerptVerificationError, ProviderAdapter,
    load_crm_rows, load_intake, parse_all,
)

REPO = Path(__file__).resolve().parent.parent
CASES = json.loads((REPO / "evals" / "holdout_cases.json").read_text(encoding="utf-8"))["cases"]


def _stage(tmp_path, extra_docs=None, docs_dir="holdout_v2"):
    shutil.copytree(REPO / "evals" / docs_dir / "documents", tmp_path / "deal_documents")
    for name, text in (extra_docs or {}).items():
        (tmp_path / "deal_documents" / name).write_text(text, encoding="utf-8")
    return tmp_path


def _service(data_dir, crm):
    config = ce.load_config(REPO / "config")
    conn = state_store.connect(":memory:")
    svc = ce.DealService(conn, config, rbac.Directory.load(REPO / "data" / "org_directory.json"),
                         MockExtractor(), data_dir, crm)
    return svc, config


@pytest.mark.parametrize("case", CASES, ids=[c["case_id"] for c in CASES])
def test_holdout_case_matches_expected_by_spec(case, tmp_path):
    """Updated set (evals/holdout_v2): payment terms are stated, so the expectations apply in full.

    This is NOT the original independent holdout; see test_original_holdout_without_payment_terms below.
    """
    assert "known_mismatch" not in case
    data_dir = _stage(tmp_path, docs_dir="holdout_v2")
    crm = load_crm_rows(REPO / "evals" / "holdout" / "crm_holdout.csv")
    svc, _ = _service(data_dir, crm)
    view = svc.intake(case["case_id"])
    exp = case["expected_by_spec"]
    assert {"status": view.status, "financial_tier": view.financial_tier,
            "legal_status": view.legal_status} == exp
    nums = case.get("expected_numbers_by_spec", {})
    if nums:
        assert view.layers["D_effective_discount_pct"] == nums["effective_discount_pct"]
        assert view.layers["C_realized_revenue"] == nums["realized_revenue"]
        assert view.layers["F_deal_contribution_margin_pct"] == nums["dcm_pct"]


@pytest.mark.parametrize("case", CASES, ids=[c["case_id"] for c in CASES])
def test_original_holdout_without_payment_terms_needs_clarification(case, tmp_path):
    """Regression on the ORIGINAL holdout documents (they state no customer payment terms).

    A case that would be OK becomes NEEDS_CLARIFICATION with no tier. Cases already blocked for
    missing data or reconciliation keep their blocked status (blocks take precedence).
    """
    data_dir = _stage(tmp_path, docs_dir="holdout")
    crm = load_crm_rows(REPO / "evals" / "holdout" / "crm_holdout.csv")
    svc, _ = _service(data_dir, crm)
    view = svc.intake(case["case_id"])
    expected = case["expected_by_spec"]["status"]
    if expected.startswith("BLOCKED"):
        assert view.status == expected
    else:
        # Spec status is a routed status (e.g. PENDING_APPROVAL): without stated terms it must stop here.
        assert view.status == "NEEDS_CLARIFICATION" and view.financial_tier is None


def _crm_row(deal_id="DEAL-9001-002"):
    return load_crm_rows(REPO / "evals" / "holdout" / "crm_holdout.csv")[deal_id]


def _doc(deal_id, body):
    return ("ORDER FORM - test\nOrder Form Reference: %s\nTerm: 12 months\nList Value: USD 100,000.00\n"
            "Headline Discount: 8.00%%\n%s\nPayment Terms: Net-30\nLegal Clause: none\n" % (deal_id, body))


def _intake_with_body(tmp_path, body):
    docs = tmp_path / "deal_documents"
    docs.mkdir()
    (docs / "DEAL-9001-002_order_form.txt").write_text(_doc("DEAL-9001-002", body), encoding="utf-8")
    return load_intake("DEAL-9001-002", tmp_path, _crm_row(), MockExtractor())


def test_prose_free_months_are_caught_when_schedule_contradicts(tmp_path):
    body = ("Paid Schedule:\nMonths 1-10: 100% of monthly fee\nMonths 11-12: 0% of monthly fee\n"
            "The supplier also grants three complimentary months.")
    intake = _intake_with_body(tmp_path, body)
    assert intake.status == "BLOCKED_RECONCILIATION"
    assert any("prose says 3, schedule shows 2" in m for m in intake.mismatches)


def test_prose_free_months_equal_to_schedule_are_fine(tmp_path):
    body = ("Paid Schedule:\nMonths 1-10: 100% of monthly fee\nMonths 11-12: 0% of monthly fee\n"
            "The supplier waives all fees for the last two months of the Term.")
    assert _intake_with_body(tmp_path, body).status == "OK"


def test_prose_free_months_contradicting_fully_paid_schedule_block_reconciliation(tmp_path):
    body = "Paid Schedule:\nMonths 1-12: 100% of monthly fee\nThe first two months are free."
    intake = _intake_with_body(tmp_path, body)
    assert intake.status == "BLOCKED_RECONCILIATION"
    assert any("prose says 2, schedule shows 0" in m for m in intake.mismatches)


def test_prose_free_months_without_any_schedule_use_trailing_months_and_note(tmp_path):
    intake = _intake_with_body(tmp_path, "Special Terms: three complimentary months.")
    assert intake.status == "OK"
    assert intake.terms.paid_month_fractions == tuple([Decimal(1)] * 9 + [Decimal(0)] * 3)
    assert any("trailing months assumed" in n for n in intake.notes)


def test_concession_sentence_appended_to_a_record_line_is_not_waved_through(tmp_path):
    body = "Paid Schedule:\nMonths 1-12: 100% of monthly fee. The supplier will credit back the first quarter."
    intake = _intake_with_body(tmp_path, body)
    assert intake.status == "BLOCKED_RECONCILIATION"
    assert any("credit back the first quarter" in m for m in intake.mismatches)


def test_concession_sentence_appended_to_legal_clause_line_is_not_waved_through(tmp_path):
    body = ("Paid Schedule:\nMonths 1-12: 100% of monthly fee\n"
            "Legal Clause: none. The supplier waives the first quarter.")
    intake = _intake_with_body(tmp_path, body)
    assert intake.status == "BLOCKED_RECONCILIATION"
    assert any("waives the first quarter" in m for m in intake.mismatches)


def test_unparsed_concession_guard_blocks_unknown_phrasing(tmp_path):
    body = "Paid Schedule:\nMonths 1-12: 100% of monthly fee\nThe supplier will credit back the first quarter."
    intake = _intake_with_body(tmp_path, body)
    assert intake.status == "BLOCKED_RECONCILIATION"
    assert any(m.startswith("unrecognized concession language in DEAL-9001-002_order_form.txt: "
                            "'The supplier will credit back the first quarter.'") for m in intake.mismatches)


def test_guard_applies_to_live_extractor_too(tmp_path):
    class Empty(ProviderAdapter):
        def complete(self, system, user):
            return json.dumps({"fields": []})

    docs = tmp_path / "deal_documents"
    docs.mkdir()
    (docs / "DEAL-9001-002_order_form.txt").write_text(_doc("DEAL-9001-002", "Months 1-12: 100% of monthly fee\n"
                                                           "A rebate applies."), encoding="utf-8")
    intake = load_intake("DEAL-9001-002", tmp_path, _crm_row(), LiveExtractor(Empty()))
    assert any("unrecognized concession language" in m for m in intake.mismatches)


def test_guard_does_not_block_existing_synthetic_documents():
    crm = load_crm_rows(REPO / "data" / "crm_accounts.csv")
    for deal_id in crm:
        intake = load_intake(deal_id, REPO / "data", crm[deal_id], MockExtractor())
        assert not any("unrecognized concession" in m for m in intake.mismatches), deal_id


# ---- unit tests per rule: (line, expected (name, value)) positive and a negative line

def _names(line):
    return {(n, v) for n, v, _ in parse_all(line)}


@pytest.mark.parametrize("line, expected", [
    ("three complimentary months", ("free_months_prose", "unspecified:3")),
    ("first two months free", ("free_months_prose", "first:2")),
    ("The first 3 months are at no charge", ("free_months_prose", "first:3")),
    ("the last six months are waived", ("free_months_prose", "last:6")),
    ("waives all fees for the last two months of the Term", ("free_months_prose", "last:2")),
    ("waives all fees for the first one months", ("free_months_prose", "first:1")),
    ("90-day free period", ("free_months_prose", "unspecified:3")),
])
def test_free_months_prose_positive(line, expected):
    assert expected in _names(line)


@pytest.mark.parametrize("line", ["45-day free period", "Months 1-12: 100% of monthly fee",
                                  "two months of onboarding support", "first two months billed monthly"])
def test_free_months_prose_negative(line):
    assert not any(n == "free_months_prose" for n, _, _ in parse_all(line))


def test_free_months_excerpt_is_verbatim_matched_text():
    line = "As agreed, the first two months free of charge."
    (name, value, excerpt), = parse_all(line)
    assert excerpt in line and excerpt == "first two months free"


@pytest.mark.parametrize("line, expected", [
    ("Payment Terms: Net-45", ("payment_terms", "Net-45")),
    ("Invoices are payable within 60 days of receipt", ("payment_terms", "Net-60")),
])
def test_payment_terms_positive(line, expected):
    assert expected in _names(line)


@pytest.mark.parametrize("line", ["Payment Terms: Net 30 after customer cash receipt",
                                  "payable within 20 days", "payable within 45 weeks"])
def test_payment_terms_negative(line):
    assert not any(n == "payment_terms" for n, _, _ in parse_all(line))


@pytest.mark.parametrize("line, expected", [
    ("Support SLA: custom_sla", ("sla_tier", "custom_sla")),
    ("Support SLA: standard", ("sla_tier", "standard")),
    ("Includes a custom service level agreement for the customer", ("sla_tier", "custom_sla")),
])
def test_sla_tier_positive(line, expected):
    assert expected in _names(line)


@pytest.mark.parametrize("line", ["Support SLA: platinum", "Standard service levels apply"])
def test_sla_tier_negative(line):
    assert not any(n == "sla_tier" for n, _, _ in parse_all(line))


def test_implementation_fee_list_positive_strips_commas():
    assert ("implementation_fee_list", "12500.00") in _names("Implementation Fee: USD 12,500.00")


def test_implementation_fee_list_negative():
    assert not any(n == "implementation_fee_list" for n, _, _ in parse_all("Implementation Fee: about 12,500"))


@pytest.mark.parametrize("line", ["The implementation fee is waived.", "onboarding fee waived",
                                  "Implementation Fee Waived: yes"])
def test_implementation_fee_waived_positive(line):
    assert ("implementation_fee_waived", "yes") in _names(line)


@pytest.mark.parametrize("line", ["The implementation fee is payable on signing"])
def test_implementation_fee_waived_negative(line):
    assert not any(n == "implementation_fee_waived" for n, _, _ in parse_all(line))


def test_implementation_fee_waived_no_is_recorded_but_not_a_waiver_and_not_blocked(tmp_path):
    intake = _intake_with_body(tmp_path, "Months 1-12: 100% of monthly fee\nImplementation Fee: USD 5,000.00\n"
                                         "Implementation Fee Waived: no")
    assert intake.status == "OK" and intake.terms.waived_implementation_fee is False
    assert intake.terms.onboarding_fee_list == Decimal("5000.00")


# ---- live re-parse uses the same prose rules

class _Fixed(ProviderAdapter):
    def __init__(self, fields):
        self.fields = fields

    def complete(self, system, user):
        return json.dumps({"fields": self.fields})


def _live(tmp_path, fields, body="The first two months free."):
    docs = tmp_path / "deal_documents"
    docs.mkdir()
    (docs / "DEAL-9001-002_order_form.txt").write_text(_doc("DEAL-9001-002", "Months 1-12: 100% of monthly fee\n" + body),
                                                      encoding="utf-8")
    return load_intake("DEAL-9001-002", tmp_path, _crm_row(), LiveExtractor(_Fixed(fields)))


def test_live_prose_record_accepted_when_value_matches_excerpt(tmp_path):
    ok = [{"name": "free_months_prose", "value": "first:2", "excerpt": "first two months free"}]
    intake = _live(tmp_path, ok + [
        {"name": "paid_schedule", "value": "1,12,100", "excerpt": "Months 1-12: 100% of monthly fee"}])
    assert any(r.name == "free_months_prose" for r in intake.records)


def test_live_prose_record_rejected_when_value_differs(tmp_path):
    bad = [{"name": "free_months_prose", "value": "first:3", "excerpt": "first two months free"}]
    with pytest.raises(ExcerptVerificationError):
        _live(tmp_path, bad)


def test_partner_agreement_customer_free_months_block_and_never_touch_order_form(tmp_path):
    docs = tmp_path / "deal_documents"
    docs.mkdir()
    (docs / "DEAL-9001-002_order_form.txt").write_text(
        _doc("DEAL-9001-002", "Paid Schedule:\nMonths 1-12: 100% of monthly fee\n"), encoding="utf-8")
    (docs / "DEAL-9001-002_partner_agreement.txt").write_text(
        "PARTNER AGREEMENT - synthetic\nAgreement Reference: DEAL-9001-002-PA\nPartner: PTR-ALPHA (synthetic)\n"
        "Deal Reference: DEAL-9001-002\nPartner Commission: 10.00% of Realized Net Revenue\n"
        "The customer receives two complimentary months.\n", encoding="utf-8")
    crm = dict(_crm_row())
    crm["partner_id"] = "PTR-ALPHA"
    intake = load_intake("DEAL-9001-002", tmp_path, crm, MockExtractor())
    assert intake.status == "BLOCKED_RECONCILIATION"
    assert any("customer free months stated in partner agreement" in m and "DEAL-9001-002_partner_agreement.txt" in m
               for m in intake.mismatches)
    assert not any("prose concession applied" in n or "trailing months" in n for n in intake.notes)
