"""Deterministic Decimal waterfall, layers A-F (see config/commercial_rules.json).

Pure functions only: no I/O, no floats. Every money value is quantized to cents with
ROUND_HALF_UP; every percentage is in percentage points quantized to 0.01.

Layers:
  A  list value                    = list_value
  B  contract value after headline = A * (1 - headline_pct/100)
  C  realized revenue (free months, ramps) = B * sum(paid_fractions) / term_months
  D  effective discount %          = (1 - C/A) * 100
  E  partner commission            = C * commission_pct/100
  F  contribution / DCM %          = C - E - delivery ; DCM = F / C * 100
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Sequence, Tuple

MONEY_Q = Decimal("0.01")
PCT_Q = Decimal("0.01")
HUNDRED = Decimal("100")
ZERO = Decimal("0")
ONE = Decimal("1")


class InvalidTermsError(ValueError):
    """Raised when deal terms cannot be calculated (never silently defaulted)."""


def to_decimal(value) -> Decimal:
    """Convert str/int/Decimal to Decimal. Floats are refused to avoid binary artefacts."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise InvalidTermsError("booleans are not numeric terms")
    if isinstance(value, float):
        raise InvalidTermsError("floats are not allowed; pass str, int or Decimal")
    if isinstance(value, (str, int)):
        try:
            return Decimal(str(value).strip())
        except Exception as exc:  # decimal.InvalidOperation
            raise InvalidTermsError(f"not a number: {value!r}") from exc
    raise InvalidTermsError(f"unsupported type: {type(value).__name__}")


def q_money(value: Decimal) -> Decimal:
    return value.quantize(MONEY_Q, rounding=ROUND_HALF_UP)


def q_pct(value: Decimal) -> Decimal:
    return value.quantize(PCT_Q, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class DealTerms:
    """Material commercial inputs for one deal. All numbers are Decimal."""

    deal_id: str
    term_months: int
    list_value: Decimal
    headline_discount_pct: Decimal  # percentage points, 0 <= x < 100
    paid_month_fractions: Tuple[Decimal, ...]  # one entry per term month, 0 <= x <= 1
    partner_commission_pct: Decimal  # percentage points, 0 <= x < 100
    direct_delivery_cost: Decimal  # money, >= 0

    def validate(self) -> None:
        if not self.deal_id:
            raise InvalidTermsError("deal_id is required")
        if not isinstance(self.term_months, int) or self.term_months <= 0:
            raise InvalidTermsError("term_months must be a positive integer")
        if self.list_value <= ZERO:
            raise InvalidTermsError("list_value must be > 0")
        if not (ZERO <= self.headline_discount_pct < HUNDRED):
            raise InvalidTermsError("headline_discount_pct must be in [0, 100)")
        if not (ZERO <= self.partner_commission_pct < HUNDRED):
            raise InvalidTermsError("partner_commission_pct must be in [0, 100)")
        if self.direct_delivery_cost < ZERO:
            raise InvalidTermsError("direct_delivery_cost must be >= 0")
        if len(self.paid_month_fractions) != self.term_months:
            raise InvalidTermsError(
                f"paid_month_fractions has {len(self.paid_month_fractions)} entries, "
                f"term has {self.term_months} months"
            )
        for fraction in self.paid_month_fractions:
            if not (ZERO <= fraction <= ONE):
                raise InvalidTermsError("paid-month fractions must be within [0, 1]")


@dataclass(frozen=True)
class Waterfall:
    list_value: Decimal  # A
    contract_value: Decimal  # B
    realized_revenue: Decimal  # C
    free_months: int  # C (detail): months with fraction 0
    effective_discount_pct: Decimal  # D
    partner_commission: Decimal  # E
    contribution: Decimal  # F
    dcm_pct: Decimal  # F (margin)
    is_ramp: bool

    def as_layers(self) -> Dict[str, str]:
        """Ordered, string-valued view for audit payloads and reports."""
        return {
            "A_list_value": str(self.list_value),
            "B_contract_value": str(self.contract_value),
            "C_realized_revenue": str(self.realized_revenue),
            "C_free_months": str(self.free_months),
            "D_effective_discount_pct": str(self.effective_discount_pct),
            "E_partner_commission": str(self.partner_commission),
            "F_contribution": str(self.contribution),
            "F_deal_contribution_margin_pct": str(self.dcm_pct),
            "ramp": "true" if self.is_ramp else "false",
        }


def is_ramp(fractions: Sequence[Decimal]) -> bool:
    """Ramp = paid months use more than one distinct non-zero fraction (playbook §2.2)."""
    return len({f for f in fractions if f > ZERO}) > 1


def compute_waterfall(terms: DealTerms) -> Waterfall:
    terms.validate()

    a = q_money(terms.list_value)
    b = q_money(a * (ONE - terms.headline_discount_pct / HUNDRED))

    fraction_sum = sum(terms.paid_month_fractions, ZERO)
    c = q_money(b * fraction_sum / Decimal(terms.term_months))
    if c <= ZERO:
        raise InvalidTermsError("realized revenue must be > 0 (all months free?)")

    d = q_pct((ONE - c / a) * HUNDRED)
    e = q_money(c * terms.partner_commission_pct / HUNDRED)
    f = q_money(c - e - q_money(terms.direct_delivery_cost))
    dcm = q_pct(f / c * HUNDRED)

    free = sum(1 for x in terms.paid_month_fractions if x == ZERO)
    return Waterfall(
        list_value=a,
        contract_value=b,
        realized_revenue=c,
        free_months=free,
        effective_discount_pct=d,
        partner_commission=e,
        contribution=f,
        dcm_pct=dcm,
        is_ramp=is_ramp(terms.paid_month_fractions),
    )


def uniform_fractions(term_months: int, fraction: str = "1") -> Tuple[Decimal, ...]:
    """Helper for tests and simple deals: every month paid at the same fraction."""
    return tuple(Decimal(fraction) for _ in range(term_months))
