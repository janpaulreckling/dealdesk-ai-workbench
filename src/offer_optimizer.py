"""Policy-constrained counter-offer search (Meilenstein 2).

Deterministic grid search over levers from config/negotiation_levers.json:
  * free_months_reduction: convert the last r free (fraction 0) months into full paid months.
  * headline_discount_adjustment: lower the customer headline discount in fixed steps.
  * restore_implementation_fee: charge a waived implementation fee again (only if waived and list > 0).
  * payment_terms: shorten toward Net-30, never lengthen.
  * sla_tier: custom_sla -> standard.
Payment terms and SLA tier do not change the effective discount (they act on contribution only), so by the
feasibility rule below they can only appear in an offer together with a lever that lowers the discount.

Each candidate is recomputed with the same Decimal waterfall and routing as the deal itself.
A candidate is feasible only if it
  * moves the effective discount strictly below the current one (a real counter-offer),
  * routes to a financial tier at or below offer_constraints.target_tier,
  * keeps the headline at or above headline_floor_pct and reduces it by at most max_headline_reduction_pts,
  * does not add or remove legal clauses (the legal track stays unchanged).

Not searched (see offer_constraints.not_modeled): partner commission (fixed at the contracted percentage).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, List, Optional, Sequence, Tuple

from src.commercial_engine import Config, evaluate
from src.concession_engine import DealTerms, Waterfall, q_money, q_pct, to_decimal

STATUS_OK = "OK"
STATUS_ALREADY_WITHIN_TARGET = "ALREADY_WITHIN_TARGET"
STATUS_NO_FEASIBLE = "NO_FEASIBLE_OPTION_WITHIN_CURRENT_CONSTRAINTS"


@dataclass(frozen=True)
class Snapshot:
    headline_pct: Decimal
    free_months: int
    waterfall: Waterfall
    tier: str
    legal_status: str


@dataclass(frozen=True)
class Offer:
    offer_id: str
    headline_pct: Decimal
    free_months: int
    fractions: Tuple[Decimal, ...]
    snapshot: Snapshot
    changed_months: Tuple[int, ...]  # 1-based month numbers whose paid fraction changed
    deltas: Dict[str, str] = field(default_factory=dict)
    approval_roles: Tuple[str, ...] = ()
    implementation_fee_waived: bool = False
    payment_terms: str = "Net-30"
    sla_tier: str = "standard"


@dataclass(frozen=True)
class OptimizerResult:
    deal_id: str
    status: str
    current: Snapshot
    offers: Tuple[Offer, ...]
    not_modeled: Tuple[str, ...]


def _constraints(config: Config) -> dict:
    return config.levers["offer_constraints"]


def _snapshot(terms: DealTerms, legal_clauses: Sequence[str], documents: Sequence[dict], config: Config) -> Snapshot:
    ev = evaluate(terms, legal_clauses, documents, config)
    return Snapshot(
        headline_pct=terms.headline_discount_pct,
        free_months=ev.waterfall.free_months,
        waterfall=ev.waterfall,
        tier=ev.routing.tier,
        legal_status=ev.routing.legal_status,
    )


def _free_month_indexes(fractions: Sequence[Decimal]) -> List[int]:
    return [i for i, x in enumerate(fractions) if x == 0]


def _candidate_fractions(fractions: Sequence[Decimal], reduce_by: int) -> Tuple[Tuple[Decimal, ...], Tuple[int, ...]]:
    """Turn the last `reduce_by` free months into full paid months (fraction 1)."""
    free = _free_month_indexes(fractions)
    to_pay = free[len(free) - reduce_by:] if reduce_by > 0 else []
    new = list(fractions)
    for i in to_pay:
        new[i] = Decimal(1)
    return tuple(new), tuple(i + 1 for i in to_pay)


def _headline_levels(current: Decimal, constraints: dict) -> List[Decimal]:
    floor = to_decimal(constraints["headline_floor_pct"])
    max_red = to_decimal(constraints["max_headline_reduction_pts"])
    step = to_decimal(constraints["headline_step_pts"])
    levels = [current]
    lowest = max(floor, current - max_red)
    value = current - step
    while value >= lowest:
        levels.append(q_pct(value))
        value -= step
    return levels


def _net_days(payment_terms: str) -> int:
    return int(payment_terms.split("-")[1])


def _payment_options(terms: DealTerms, config: Config) -> List[str]:
    """Current terms plus every allowed term that is shorter (toward baseline), never longer."""
    allowed = config.policy["payment_terms_allowed"]
    cur = _net_days(terms.payment_terms)
    shorter = [t for t in allowed if _net_days(t) < cur]
    return [terms.payment_terms] + sorted(shorter, key=_net_days, reverse=True)


def _deltas(cur: Snapshot, new: Snapshot, changed_months: Tuple[int, ...], terms: DealTerms,
            cand: Optional[DealTerms] = None) -> Dict[str, str]:
    c, n = cur.waterfall, new.waterfall
    extra = {}
    if cand is not None:
        extra = {
            "implementation_fee_waived": f"{terms.waived_implementation_fee} -> {cand.waived_implementation_fee}",
            "payment_terms": f"{terms.payment_terms} -> {cand.payment_terms}",
            "sla_tier": f"{terms.sla_tier} -> {cand.sla_tier}",
            "financing_cost_usd": f"{c.financing_cost} -> {n.financing_cost}",
            "sla_surcharge_usd": f"{c.sla_surcharge} -> {n.sla_surcharge}",
        }
    return {
        **extra,
        "headline_discount_pct": f"{cur.headline_pct} -> {new.headline_pct}",
        "free_months": f"{cur.free_months} -> {new.free_months}",
        "months_changed": ", ".join(str(m) for m in changed_months) or "none",
        "realized_revenue_usd": f"{c.realized_revenue} -> {n.realized_revenue}",
        "cash_delta_over_term_usd": str(q_money(n.realized_revenue - c.realized_revenue)),
        "effective_discount_pct": f"{c.effective_discount_pct} -> {n.effective_discount_pct}",
        "partner_commission_usd": f"{c.partner_commission} -> {n.partner_commission}",
        "contribution_usd": f"{c.contribution} -> {n.contribution}",
        "contribution_delta_usd": str(q_money(n.contribution - c.contribution)),
        "dcm_pct": f"{c.dcm_pct} -> {n.dcm_pct}",
        "financial_tier": f"{cur.tier} -> {new.tier}",
    }


def optimize(terms: DealTerms, legal_clauses: Sequence[str], documents: Sequence[dict], config: Config) -> OptimizerResult:
    constraints = _constraints(config)
    target_rank = config.rank(constraints["target_tier"])
    max_offers = int(constraints["max_offers"])
    not_modeled = tuple(constraints["not_modeled"])

    current = _snapshot(terms, legal_clauses, documents, config)
    if config.rank(current.tier) <= target_rank:
        return OptimizerResult(terms.deal_id, STATUS_ALREADY_WITHIN_TARGET, current, (), not_modeled)

    free_total = len(_free_month_indexes(terms.paid_month_fractions))
    fee_options = [terms.waived_implementation_fee]
    if terms.waived_implementation_fee and terms.onboarding_fee_list > 0:
        fee_options.append(False)  # restore_implementation_fee
    payment_options = _payment_options(terms, config)
    sla_options = [terms.sla_tier] + (["standard"] if terms.sla_tier == "custom_sla" else [])
    feasible: List[Offer] = []
    seen = set()
    for reduce_by in range(free_total + 1):
        fractions, changed = _candidate_fractions(terms.paid_month_fractions, reduce_by)
        for headline in _headline_levels(terms.headline_discount_pct, constraints):
            for waived in fee_options:
                for pay in payment_options:
                    for sla in sla_options:
                        if (reduce_by == 0 and headline == terms.headline_discount_pct
                                and waived == terms.waived_implementation_fee
                                and pay == terms.payment_terms and sla == terms.sla_tier):
                            continue  # the current deal itself
                        key = (fractions, headline, waived, pay, sla)
                        if key in seen:
                            continue
                        seen.add(key)
                        cand_terms = DealTerms(
                            deal_id=terms.deal_id, term_months=terms.term_months, list_value=terms.list_value,
                            headline_discount_pct=headline, paid_month_fractions=fractions,
                            partner_commission_pct=terms.partner_commission_pct,
                            direct_delivery_cost=terms.direct_delivery_cost,
                            onboarding_fee_list=terms.onboarding_fee_list,
                            waived_implementation_fee=waived, sla_tier=sla, payment_terms=pay,
                        )
                        snap = _snapshot(cand_terms, legal_clauses, documents, config)
                        if snap.waterfall.effective_discount_pct >= current.waterfall.effective_discount_pct:
                            continue
                        if config.rank(snap.tier) > target_rank:
                            continue
                        if snap.legal_status != current.legal_status:
                            continue
                        feasible.append(Offer(
                            offer_id="", headline_pct=headline, free_months=snap.free_months, fractions=fractions,
                            snapshot=snap, changed_months=changed,
                            deltas=_deltas(current, snap, changed, terms, cand_terms),
                            approval_roles=(snap.tier,),
                            implementation_fee_waived=waived, payment_terms=pay, sla_tier=sla,
                        ))

    if not feasible:
        return OptimizerResult(terms.deal_id, STATUS_NO_FEASIBLE, current, (), not_modeled)

    # Best first: lowest approval tier, then smallest visible change to the customer's terms
    # (headline points moved plus months changed), then most contribution dollars.
    def deviation(o: Offer) -> Decimal:
        other = ((o.implementation_fee_waived != terms.waived_implementation_fee)
                 + (o.payment_terms != terms.payment_terms) + (o.sla_tier != terms.sla_tier))
        return abs(current.headline_pct - o.headline_pct) + Decimal(len(o.changed_months)) + Decimal(other)

    feasible.sort(key=lambda o: (
        config.rank(o.snapshot.tier),
        deviation(o),
        -o.snapshot.waterfall.contribution,
        o.offer_id,
    ))
    # Offer genuinely different alternatives: keep only the best candidate per (tier, remaining free months, fee waiver, payment terms, SLA tier),
    # so the operator sees distinct trade-offs instead of three headline variants of the same concession.
    distinct: List[Offer] = []
    keys = set()
    for o in feasible:
        key = (o.snapshot.tier, o.free_months, o.implementation_fee_waived, o.payment_terms, o.sla_tier)
        if key not in keys:
            keys.add(key)
            distinct.append(o)
    chosen = tuple(
        Offer(offer_id=f"OFFER-{i + 1}", headline_pct=o.headline_pct, free_months=o.free_months,
              fractions=o.fractions, snapshot=o.snapshot, changed_months=o.changed_months,
              deltas=o.deltas, approval_roles=o.approval_roles,
              implementation_fee_waived=o.implementation_fee_waived, payment_terms=o.payment_terms,
              sla_tier=o.sla_tier)
        for i, o in enumerate(distinct[:max_offers])
    )
    return OptimizerResult(terms.deal_id, STATUS_OK, current, chosen, not_modeled)
