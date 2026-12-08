"""4F: deterministic Decimal arithmetic, layers A-F, validation and ramp detection."""

from decimal import Decimal

import pytest

from src.concession_engine import (
    InvalidTermsError,
    compute_waterfall as _compute_waterfall,
    is_ramp,
    to_decimal,
)
from tests.policy import POLICY


def compute_waterfall(terms):
    """The policy is always passed in explicitly; here it is the repo's prototype default policy."""
    return _compute_waterfall(terms, POLICY)


def test_signature_waterfall_matches_demo_numbers_exactly(make_terms):
    terms = make_terms(
        list_value="240000", headline="15", delivery="42000", commission="10",
        fractions=["1"] * 9 + ["0"] * 3, term=12, deal_id="DEAL-2026-001",
    )
    w = compute_waterfall(terms)
    assert w.list_value == Decimal("240000.00")  # A
    assert w.contract_value == Decimal("204000.00")  # B
    assert w.realized_revenue == Decimal("153000.00")  # C
    assert w.free_months == 3
    assert w.effective_discount_pct == Decimal("36.25")  # D
    assert w.partner_commission == Decimal("15300.00")  # E
    assert w.contribution == Decimal("95700.00")  # F
    assert w.dcm_pct == Decimal("62.55")  # F margin (~62.55 %)
    assert w.is_ramp is False


def test_all_outputs_are_decimal_not_float(make_terms):
    w = compute_waterfall(make_terms(list_value="100000", headline="10", delivery="20000", commission="10"))
    for value in (w.list_value, w.contract_value, w.realized_revenue, w.effective_discount_pct,
                  w.partner_commission, w.contribution, w.dcm_pct):
        assert isinstance(value, Decimal)


def test_effective_discount_counts_free_months_fully(make_terms):
    no_free = compute_waterfall(make_terms(list_value="240000", headline="15", delivery="0"))
    with_free = compute_waterfall(make_terms(
        list_value="240000", headline="15", delivery="0", fractions=["1"] * 9 + ["0"] * 3))
    assert no_free.effective_discount_pct == Decimal("15.00")
    assert with_free.effective_discount_pct == Decimal("36.25")


def test_rounding_is_half_up_to_cents(make_terms):
    # B = 100.00 * (1 - 0.33333) -> 66.667 -> 66.67 ; commission 10% of 66.67 = 6.667 -> 6.67
    w = compute_waterfall(make_terms(list_value="100.00", headline="33.333", delivery="0", commission="10"))
    assert w.contract_value == Decimal("66.67")
    assert w.realized_revenue == Decimal("66.67")
    assert w.partner_commission == Decimal("6.67")


def test_half_up_on_exact_half_cent(make_terms):
    # 10.005 -> 10.01 under ROUND_HALF_UP (not banker's rounding to 10.00)
    w = compute_waterfall(make_terms(list_value="10.005", headline="0", delivery="0"))
    assert w.list_value == Decimal("10.01")


def test_floats_are_refused():
    with pytest.raises(InvalidTermsError):
        to_decimal(240000.0)
    with pytest.raises(InvalidTermsError):
        to_decimal(True)


def test_string_inputs_are_parsed_exactly():
    assert to_decimal("0.1") + to_decimal("0.2") == Decimal("0.3")  # no binary float drift


def test_fraction_count_must_match_term(make_terms):
    with pytest.raises(InvalidTermsError, match="paid_month_fractions"):
        compute_waterfall(make_terms(term=12, fractions=["1"] * 11))


def test_fraction_out_of_range_is_rejected(make_terms):
    with pytest.raises(InvalidTermsError, match="within"):
        compute_waterfall(make_terms(term=2, fractions=["1", "1.5"]))


def test_headline_must_be_below_100(make_terms):
    with pytest.raises(InvalidTermsError, match="headline"):
        compute_waterfall(make_terms(headline="100"))


def test_all_free_months_is_rejected(make_terms):
    with pytest.raises(InvalidTermsError, match="realized revenue"):
        compute_waterfall(make_terms(term=2, fractions=["0", "0"]))


def test_missing_list_value_is_rejected(make_terms):
    with pytest.raises(InvalidTermsError):
        compute_waterfall(make_terms(list_value="0"))


@pytest.mark.parametrize("fractions, expected", [
    (["0.8"] * 3 + ["1"] * 9, True),  # ramp: two distinct paid fractions
    (["1"] * 12, False),  # uniform
    (["1"] * 9 + ["0"] * 3, False),  # free months only: one paid fraction
    (["0.5", "1"] + ["1"] * 10, True),
])
def test_ramp_detection(fractions, expected):
    assert is_ramp([Decimal(f) for f in fractions]) is expected


def test_repeated_calculation_is_identical(make_terms):
    terms = make_terms(list_value="240000", headline="15", delivery="42000", commission="10",
                       fractions=["1"] * 9 + ["0"] * 3)
    first = compute_waterfall(terms).as_layers()
    assert all(compute_waterfall(terms).as_layers() == first for _ in range(50))
