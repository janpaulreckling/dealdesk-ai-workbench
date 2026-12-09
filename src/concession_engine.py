"""Deterministic Decimal waterfall, layers A-F (see config/commercial_rules.json).

Pure functions only: no I/O, no floats. Every money value is quantized to cents with
ROUND_HALF_UP; every percentage is in percentage points quantized to 0.01.

Layers (onboarding = one-time implementation fee at list; headline applies to the subscription only):
  A  list value                    = list_value + onboarding_fee_list
  B  contract value after headline = list_value * (1 - headline_pct/100) + onboarding_fee_list
  C  realized revenue              = list_value * (1 - headline_pct/100) * sum(paid_fractions) / term_months
                                     + onboarding_charged (0 if the implementation fee is waived)
  D  effective discount %          = (1 - C/A) * 100
  E  partner commission            = C * commission_pct/100
  F  gross contribution / DCM %    = C - E - delivery - incremental_sla_delivery_cost ; DCM = F / C * 100 (financing excluded)
  G  contribution after financing  = F - financing_cost (separately labeled, informational)
     incremental_sla_delivery_cost  = policy["incremental_sla_delivery_cost_usd"][sla_tier]
     financing_cost = C * cost_of_capital/100 * max(0, net_days - baseline_net_days) / 365

The policy dict is always passed in (config/commercial_rules.json "prototype_default_policy").
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Mapping, Optional, Sequence, Tuple

MONEY_Q = Decimal("0.01")
PCT_Q = Decimal("0.01")
HUNDRED = Decimal("100")
ZERO = Decimal("0")
ONE = Decimal("1")

SLA_TIERS = ("standard", "custom_sla")
PAYMENT_TERMS = ("Net-30", "Net-45", "Net-60", "Net-90")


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
    onboarding_fee_list: Decimal = Decimal("0")  # one-time implementation/onboarding fee at list
    waived_implementation_fee: bool = False
    sla_tier: str = "standard"
    payment_terms: Optional[str] = None  # required; no default (missing terms = NEEDS_CLARIFICATION at intake)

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
        if self.onboarding_fee_list < ZERO:
            raise InvalidTermsError("onboarding_fee_list must be >= 0")
        if not isinstance(self.waived_implementation_fee, bool):
            raise InvalidTermsError("waived_implementation_fee must be a bool")
        if self.sla_tier not in SLA_TIERS:
            raise InvalidTermsError(f"sla_tier must be one of {SLA_TIERS}, got {self.sla_tier!r}")
        if self.payment_terms is None:
            raise InvalidTermsError("payment_terms is required (no default)")
        if self.payment_terms not in PAYMENT_TERMS:
            raise InvalidTermsError(f"payment_terms must be one of {PAYMENT_TERMS}, got {self.payment_terms!r}")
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
    onboarding_fee_list: Decimal = Decimal("0")  # A (detail)
    onboarding_charged: Decimal = Decimal("0")  # C (detail)
    incremental_sla_delivery_cost: Decimal = Decimal("0")  # F (cost add-on)
    financing_cost: Decimal = Decimal("0")  # G (cost add-on, not part of DCM)
    contribution_after_financing: Decimal = Decimal("0")  # G
    contribution_after_financing_pct: Decimal = Decimal("0")  # G (separately labeled)

    def as_layers(self) -> Dict[str, str]:
        """Ordered, string-valued view for audit payloads and reports."""
        return {
            "A_list_value": str(self.list_value),
            "A_onboarding_fee": str(self.onboarding_fee_list),
            "B_contract_value": str(self.contract_value),
            "C_realized_revenue": str(self.realized_revenue),
            "C_free_months": str(self.free_months),
            "C_onboarding_charged": str(self.onboarding_charged),
            "D_effective_discount_pct": str(self.effective_discount_pct),
            "E_partner_commission": str(self.partner_commission),
            "F_incremental_sla_delivery_cost": str(self.incremental_sla_delivery_cost),
            "F_financing_cost": str(self.financing_cost),
            "F_contribution": str(self.contribution),
            "G_contribution_after_financing": str(self.contribution_after_financing),
            "G_contribution_after_financing_pct": str(self.contribution_after_financing_pct),
            "F_deal_contribution_margin_pct": str(self.dcm_pct),
            "ramp": "true" if self.is_ramp else "false",
        }


def is_ramp(fractions: Sequence[Decimal]) -> bool:
    """Ramp = paid months use more than one distinct non-zero fraction (playbook §2.2)."""
    return len({f for f in fractions if f > ZERO}) > 1


def compute_waterfall(terms: DealTerms, policy: Mapping) -> Waterfall:
    """Deterministic waterfall. `policy` is required (no hidden defaults)."""
    terms.validate()

    onboarding = q_money(terms.onboarding_fee_list)
    subscription_b = q_money(q_money(terms.list_value) * (ONE - terms.headline_discount_pct / HUNDRED))
    a = q_money(terms.list_value) + onboarding
    b = subscription_b + onboarding
    onboarding_charged = ZERO if terms.waived_implementation_fee else onboarding

    fraction_sum = sum(terms.paid_month_fractions, ZERO)
    c = q_money(subscription_b * fraction_sum / Decimal(terms.term_months)) + onboarding_charged
    if c <= ZERO:
        raise InvalidTermsError("realized revenue must be > 0 (all months free?)")

    d = q_pct((ONE - c / a) * HUNDRED)
    e = q_money(c * terms.partner_commission_pct / HUNDRED)

    surcharges = policy["incremental_sla_delivery_cost_usd"]
    if terms.sla_tier not in surcharges:
        raise InvalidTermsError(f"policy has no incremental SLA delivery cost for {terms.sla_tier!r}")
    incremental_sla_delivery_cost = q_money(to_decimal(surcharges[terms.sla_tier]))
    net_days = Decimal(terms.payment_terms.split("-")[1])  # validate() guarantees a supported term
    baseline = Decimal(str(policy["baseline_net_days"]))
    extra_days = max(ZERO, net_days - baseline)
    cost_of_capital = to_decimal(policy["cost_of_capital_pct_annual"])
    financing = q_money(c * cost_of_capital / HUNDRED * extra_days / Decimal(365))

    f = q_money(c - e - q_money(terms.direct_delivery_cost) - incremental_sla_delivery_cost)
    dcm = q_pct(f / c * HUNDRED)
    g = q_money(f - financing)
    g_pct = q_pct(g / c * HUNDRED)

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
        onboarding_fee_list=onboarding,
        onboarding_charged=onboarding_charged,
        incremental_sla_delivery_cost=incremental_sla_delivery_cost,
        financing_cost=financing,
        contribution_after_financing=g,
        contribution_after_financing_pct=g_pct,
    )


def uniform_fractions(term_months: int, fraction: str = "1") -> Tuple[Decimal, ...]:
    """Helper for tests and simple deals: every month paid at the same fraction."""
    return tuple(Decimal(fraction) for _ in range(term_months))
