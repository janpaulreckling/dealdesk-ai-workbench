"""Approval routing, deal_version_hash, re-approval invalidation and the deal service.

Routing:
  * Financial track: each trigger yields a tier; the highest tier across triggers wins.
    Triggers: effective discount, DCM, realized revenue, partner commission, ramp (min tier).
  * Legal track: independent. Any legal clause -> LEGAL_REVIEW_REQUIRED. Never auto-approved and
    never changes the financial tier.

deal_version_hash:
  * sha256 over the canonical JSON of all material inputs: terms, legal clauses, and the
    name + sha256 of every source document (order form, partner agreement, amendments).
  * Any material change yields a different hash -> approvals bound to the old hash are invalid.

All persistent writes go through state_store.transaction(); each public DealService method is one unit of work.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from src import rbac
from src.audit_log import AuditLog, canonical, sha256_hex
from src.concession_engine import DealTerms, Waterfall, compute_waterfall
from src.crm_sync import SandboxCRM, SyncResult, sync_opportunity
from src.state_store import transaction
from src.term_reconciliation import Intake, load_intake

STATUS_PENDING_APPROVAL = "PENDING_APPROVAL"
STATUS_PENDING_LEGAL = "PENDING_LEGAL_REVIEW"
STATUS_PENDING_REAPPROVAL = "PENDING_REAPPROVAL"
STATUS_APPROVED = "APPROVED"
STATUS_BLOCKED_MISSING = "BLOCKED_MISSING_DATA"
STATUS_BLOCKED_RECON = "BLOCKED_RECONCILIATION"
STATUS_NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"
_INTAKE_TO_STATUS = {
    "BLOCKED_MISSING_DATA": STATUS_BLOCKED_MISSING,
    "BLOCKED_RECONCILIATION": STATUS_BLOCKED_RECON,
    "NEEDS_CLARIFICATION": STATUS_NEEDS_CLARIFICATION,
}

LEGAL_NOT_REQUIRED = "NOT_REQUIRED"
LEGAL_REQUIRED = "LEGAL_REVIEW_REQUIRED"
TRACK_FIN = "FINANCIAL"
TRACK_LEGAL = "LEGAL"
SYSTEM_TIER = rbac.SYSTEM_TIER
SYNC_ACTOR = "system"


class DealServiceError(RuntimeError):
    """A requested operation is not allowed in the current state (not an authorization failure)."""


# ----------------------------------------------------------------------- config

@dataclass(frozen=True)
class Config:
    rules: dict
    matrix: dict
    levers: dict

    @property
    def tier_order(self) -> List[str]:
        return list(self.matrix["tier_order"])

    @property
    def policy(self) -> dict:
        """Prototype default policy (config/commercial_rules.json). Reference values, not company policy."""
        return self.rules["prototype_default_policy"]

    def rank(self, tier: str) -> int:
        return self.tier_order.index(tier)


def load_config(config_dir: Path) -> Config:
    d = Path(config_dir)
    config = Config(
        rules=json.loads((d / "commercial_rules.json").read_text(encoding="utf-8")),
        matrix=json.loads((d / "approval_matrix.json").read_text(encoding="utf-8")),
        levers=json.loads((d / "negotiation_levers.json").read_text(encoding="utf-8")),
    )
    # The offer search steps the headline down by this amount; zero or negative would never terminate.
    step = Decimal(str(config.levers["offer_constraints"]["headline_step_pts"]))
    if step <= 0:
        raise ValueError(f"offer_constraints.headline_step_pts must be > 0, got {step}")
    return config


# ----------------------------------------------------------------------- routing

def _band_by_max(value: Decimal, bands: Sequence[dict]) -> str:
    for band in bands:
        limit = band.get("max_inclusive")
        if limit is None or value <= Decimal(limit):
            return band["tier"]
    raise ValueError("no band matched; matrix must end with a null bound")


def _band_by_min(value: Decimal, bands: Sequence[dict]) -> str:
    for band in bands:
        limit = band.get("min_inclusive")
        if limit is None or value >= Decimal(limit):
            return band["tier"]
    raise ValueError("no band matched; matrix must end with a null bound")


@dataclass(frozen=True)
class Routing:
    tier: str
    triggers: Dict[str, str]
    legal_status: str


def _is_blocked(status: str) -> bool:
    """Deals that cannot be approved or synced: BLOCKED_* and NEEDS_CLARIFICATION."""
    return status.startswith("BLOCKED") or status == STATUS_NEEDS_CLARIFICATION


def route(waterfall: Waterfall, commission_pct: Decimal, legal_clauses: Sequence[str], config: Config,
          payment_terms: str) -> Routing:
    t = config.matrix["triggers"]
    by_term = t["payment_terms"]["minimum_tier_by_term"]
    if payment_terms not in by_term:
        # Intake turns missing or unsupported terms into NEEDS_CLARIFICATION; reaching here is a bug.
        raise DealServiceError(f"no payment-terms rule for {payment_terms!r}")
    triggers = {
        "effective_discount_pct": _band_by_max(waterfall.effective_discount_pct, t["effective_discount_pct"]["bands"]),
        "deal_contribution_margin_pct": _band_by_min(waterfall.dcm_pct, t["deal_contribution_margin_pct"]["bands"]),
        "realized_revenue": _band_by_max(waterfall.realized_revenue, t["realized_revenue"]["bands"]),
        "partner_commission_pct": _band_by_max(commission_pct, t["partner_commission_pct"]["bands"]),
        # Independent of profitability: a Net-60/90 deal needs VP Finance even with a high DCM.
        "payment_terms": by_term[payment_terms],
    }
    if waterfall.is_ramp:
        triggers["ramp"] = t["ramp"]["minimum_tier"]

    tier = max(triggers.values(), key=config.rank)
    legal_status = LEGAL_REQUIRED if legal_clauses else LEGAL_NOT_REQUIRED
    return Routing(tier=tier, triggers=triggers, legal_status=legal_status)


# ----------------------------------------------------------------------- hash

def _norm(value: Decimal) -> str:
    return format(value.normalize(), "f")


def material_payload(terms: DealTerms, legal_clauses: Sequence[str], documents: Sequence[dict]) -> dict:
    return {
        "schema": "deal-material/2",
        "deal_id": terms.deal_id,
        "term_months": terms.term_months,
        "list_value": _norm(terms.list_value),
        "headline_discount_pct": _norm(terms.headline_discount_pct),
        "paid_month_fractions": [_norm(f) for f in terms.paid_month_fractions],
        "partner_commission_pct": _norm(terms.partner_commission_pct),
        "direct_delivery_cost": _norm(terms.direct_delivery_cost),
        "onboarding_fee_list": _norm(terms.onboarding_fee_list),
        "waived_implementation_fee": bool(terms.waived_implementation_fee),
        "sla_tier": terms.sla_tier,
        "payment_terms": terms.payment_terms,
        "legal_clauses": sorted(legal_clauses),
        "documents": sorted(
            ({"name": d["name"], "sha256": d["sha256"]} for d in documents), key=lambda d: d["name"]
        ),
    }


def deal_version_hash(payload: dict) -> str:
    return sha256_hex(canonical(payload))


# ----------------------------------------------------------------------- evaluation

@dataclass(frozen=True)
class Evaluation:
    deal_id: str
    waterfall: Waterfall
    routing: Routing
    legal_clauses: Tuple[str, ...]
    version_hash: str
    material: dict

    def to_json(self) -> str:
        return canonical({
            "layers": self.waterfall.as_layers(),
            "tier": self.routing.tier,
            "triggers": self.routing.triggers,
            "legal_status": self.routing.legal_status,
            "legal_clauses": list(self.legal_clauses),
            "policy_fingerprint": self.material["policy_fingerprint"],
        })


def policy_fingerprint(config: Config) -> str:
    """Fingerprint of the approval policy (matrix + commercial rules).

    It is part of every version hash, so changing the policy yields a new version and
    invalidates approvals granted under the old one. Approve and sync also compare it
    with the fingerprint stored at evaluation time (fail-closed).
    """
    return sha256_hex(canonical({"matrix": config.matrix, "rules": config.rules}))


def evaluate(terms: DealTerms, legal_clauses: Sequence[str], documents: Sequence[dict], config: Config) -> Evaluation:
    waterfall = compute_waterfall(terms, config.policy)
    routing = route(waterfall, terms.partner_commission_pct, legal_clauses, config, terms.payment_terms)
    payload = material_payload(terms, legal_clauses, documents)
    payload["policy_fingerprint"] = policy_fingerprint(config)
    return Evaluation(terms.deal_id, waterfall, routing, tuple(legal_clauses), deal_version_hash(payload), payload)


@dataclass(frozen=True)
class DealView:
    deal_id: str
    status: str
    version_hash: Optional[str]
    financial_tier: Optional[str]
    legal_status: Optional[str]
    reapproval_required: bool
    layers: Dict[str, str] = field(default_factory=dict)
    triggers: Dict[str, str] = field(default_factory=dict)
    blocking: List[str] = field(default_factory=list)


# ----------------------------------------------------------------------- service

class DealService:
    def __init__(self, conn: sqlite3.Connection, config: Config, directory: rbac.Directory,
                 extractor, data_dir: Path, crm_rows: Dict[str, Dict[str, str]]):
        self.conn = conn
        self.config = config
        self.directory = directory
        self.extractor = extractor
        self.data_dir = Path(data_dir)
        self.crm_rows = crm_rows
        self.audit = AuditLog(conn)
        self.crm = SandboxCRM(conn)

    # ---- reads
    def _row(self, deal_id: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM deals WHERE deal_id = ?", (deal_id,)).fetchone()

    def _require(self, deal_id: str) -> sqlite3.Row:
        row = self._row(deal_id)
        if row is None:
            raise DealServiceError(f"deal {deal_id} has not been ingested")
        return row

    def _amenders(self, deal_id: str, version_hash: Optional[str]) -> List[str]:
        if not version_hash:
            return []
        rows = self.conn.execute(
            "SELECT actor_id FROM version_amenders WHERE deal_id=? AND version_hash=?",
            (deal_id, version_hash),
        ).fetchall()
        return [r["actor_id"] for r in rows]

    def _active_approval(self, deal_id: str, track: str, version_hash: Optional[str]):
        if not version_hash:
            return None
        return self.conn.execute(
            "SELECT * FROM approvals WHERE deal_id=? AND track=? AND version_hash=? AND active=1 ORDER BY id DESC LIMIT 1",
            (deal_id, track, version_hash),
        ).fetchone()

    def view(self, deal_id: str) -> DealView:
        row = self._require(deal_id)
        ev = json.loads(row["evaluation_json"]) if row["evaluation_json"] else {}
        blocking = json.loads(row["terms_json"]).get("_blocking", []) if _is_blocked(row["status"]) else []
        return DealView(
            deal_id=deal_id,
            status=row["status"],
            version_hash=row["version_hash"],
            financial_tier=row["financial_tier"],
            legal_status=row["legal_status"],
            reapproval_required=bool(row["reapproval_required"]),
            layers=ev.get("layers", {}),
            triggers=ev.get("triggers", {}),
            blocking=blocking,
        )

    # ---- intake
    def intake(self, deal_id: str, actor_id: str = SYNC_ACTOR) -> DealView:
        if deal_id not in self.crm_rows:
            raise DealServiceError(f"{deal_id} not in CRM extract")
        if self._row(deal_id) is not None:
            raise DealServiceError(f"{deal_id} already ingested")
        with transaction(self.conn):
            self._ingest(deal_id, actor_id, amendments=[])
        return self.view(deal_id)

    def reevaluate(self, deal_id: str, actor_id: str) -> DealView:
        """Fresh evaluation of a blocked deal after its inputs were corrected.

        Old approvals stay inactive: a corrected deal needs new approvals, even if the
        corrected version hashes to the same value as the one that was approved before.
        """
        row = self._require(deal_id)
        if not _is_blocked(row["status"]):
            raise DealServiceError(f"{deal_id} is {row['status']}; re-evaluation applies to blocked deals only")
        with transaction(self.conn):
            self.audit.append("REEVALUATION_REQUESTED", actor_id, deal_id, {"previous_status": row["status"]})
            self._ingest(deal_id, actor_id, json.loads(row["amendments_json"]))
        return self.view(deal_id)

    def _ingest(self, deal_id: str, actor_id: str, amendments: List[str]) -> Optional[Evaluation]:
        crm = self.crm_rows[deal_id]
        intake = load_intake(deal_id, self.data_dir, crm, self.extractor, amendments, self.config.policy)
        self._audit_intake("INTAKE_EXTRACTED", actor_id, deal_id, intake)

        if intake.status != "OK":
            status = _INTAKE_TO_STATUS[intake.status]
            blocking = intake.missing + intake.mismatches + intake.clarifications
            self._upsert_deal(deal_id, status, crm.get("submitter_id", ""), amendments,
                              terms_json=canonical({"_blocking": blocking}), version_hash=None,
                              tier=None, legal=None, evaluation_json=None, reapproval=0)
            self.audit.append("INTAKE_BLOCKED", actor_id, deal_id, {"status": status, "blocking": blocking})
            return None

        ev = evaluate(intake.terms, intake.legal_clauses, intake.documents, self.config)
        self._upsert_deal(deal_id, STATUS_PENDING_APPROVAL, crm["submitter_id"], amendments,
                          terms_json=canonical(_terms_dict(intake.terms)),
                          version_hash=ev.version_hash, tier=ev.routing.tier,
                          legal=ev.routing.legal_status, evaluation_json=ev.to_json(), reapproval=0)
        self.audit.append("DEAL_EVALUATED", actor_id, deal_id, self._eval_payload(ev))
        self._auto_approve_if_eligible(deal_id, ev)
        self._refresh_status(deal_id)
        return ev

    def _audit_intake(self, event: str, actor_id: str, deal_id: str, intake: Intake) -> None:
        self.audit.append(event, actor_id, deal_id, {
            "documents": intake.documents,
            "records": [{"name": r.name, "value": r.value, "excerpt": r.excerpt, "source": r.source}
                        for r in intake.records],
            "missing": intake.missing,
            "mismatches": intake.mismatches,
            "notes": intake.notes,
        })

    def _eval_payload(self, ev: Evaluation) -> dict:
        return {
            "version_hash": ev.version_hash,
            "layers": ev.waterfall.as_layers(),
            "tier": ev.routing.tier,
            "triggers": ev.routing.triggers,
            "legal_status": ev.routing.legal_status,
            "legal_clauses": list(ev.legal_clauses),
        }

    def _auto_approve_if_eligible(self, deal_id: str, ev: Evaluation) -> None:
        if ev.routing.tier != SYSTEM_TIER:
            return
        self._record_approval(deal_id, TRACK_FIN, ev.version_hash, SYSTEM_TIER, SYNC_ACTOR)
        self.audit.append("AUTO_APPROVED", SYNC_ACTOR, deal_id, {
            "version_hash": ev.version_hash, "tier": SYSTEM_TIER,
        })

    def _upsert_deal(self, deal_id, status, submitter, amendments, terms_json, version_hash, tier,
                     legal, evaluation_json, reapproval):
        self.conn.execute(
            """INSERT INTO deals (deal_id, status, submitter_id, terms_json, amendments_json, version_hash,
                   financial_tier, legal_status, reapproval_required, evaluation_json, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%S','now'))
               ON CONFLICT(deal_id) DO UPDATE SET
                   status=excluded.status, terms_json=excluded.terms_json, amendments_json=excluded.amendments_json,
                   version_hash=excluded.version_hash, financial_tier=excluded.financial_tier,
                   legal_status=excluded.legal_status, reapproval_required=excluded.reapproval_required,
                   evaluation_json=excluded.evaluation_json, updated_at=excluded.updated_at""",
            (deal_id, status, submitter, terms_json, canonical(amendments), version_hash, tier, legal,
             reapproval, evaluation_json),
        )

    def _record_approval(self, deal_id, track, version_hash, tier_or_role, approver_id) -> None:
        self.conn.execute(
            "INSERT INTO approvals (deal_id, track, version_hash, tier_or_role, approver_id, approved_at, active) "
            "VALUES (?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%S','now'), 1)",
            (deal_id, track, version_hash, tier_or_role, approver_id),
        )

    def _refresh_status(self, deal_id: str) -> str:
        row = self._require(deal_id)
        if _is_blocked(row["status"]):
            return row["status"]
        h = row["version_hash"]
        fin_ok = self._active_approval(deal_id, TRACK_FIN, h) is not None
        legal_required = row["legal_status"] == LEGAL_REQUIRED
        legal_ok = (not legal_required) or self._active_approval(deal_id, TRACK_LEGAL, h) is not None
        reapproval = int(row["reapproval_required"])
        if fin_ok and legal_ok:
            status, reapproval = STATUS_APPROVED, 0
        elif reapproval:
            status = STATUS_PENDING_REAPPROVAL
        elif not fin_ok:
            status = STATUS_PENDING_APPROVAL
        else:
            status = STATUS_PENDING_LEGAL
        self.conn.execute(
            "UPDATE deals SET status=?, reapproval_required=?, updated_at=strftime('%Y-%m-%dT%H:%M:%S','now') WHERE deal_id=?",
            (status, reapproval, deal_id),
        )
        return status

    # ---- revalidation of the current version (policy and authoritative documents)
    def _guard_current(self, deal_id: str, row, actor_id: str) -> Optional[str]:
        """Re-check the current version against the active policy and the authoritative documents.

        Returns None when the version is still current, otherwise the refusal message. Every state
        change (audit, re-route, blocked status, approval invalidation) is committed before returning.

        - Policy changed or documents changed, still valid: the deal is re-routed (new hash, old
          approvals deactivated, PENDING_REAPPROVAL).
        - Documents or policy no longer yield a valid intake: the blocked status is persisted and
          active approvals are deactivated (audit kept). Nothing is synced.
        """
        if _is_blocked(row["status"]) or not row["evaluation_json"]:
            return None
        stored = json.loads(row["evaluation_json"]).get("policy_fingerprint")
        policy_changed = stored != policy_fingerprint(self.config)
        trigger = "POLICY_CHANGED" if policy_changed else "INPUTS_CHANGED"
        if policy_changed:
            with transaction(self.conn):
                self.audit.append("POLICY_CHANGED", actor_id, deal_id, {
                    "old_policy_fingerprint": stored,
                    "new_policy_fingerprint": policy_fingerprint(self.config),
                    "version_hash": row["version_hash"],
                })

        amendments = json.loads(row["amendments_json"])
        intake = load_intake(deal_id, self.data_dir, self.crm_rows[deal_id], self.extractor,
                             amendments, self.config.policy)
        if intake.status != "OK":
            status = self._block_current(deal_id, row, intake, amendments, actor_id, trigger)
            return (
                f"{deal_id} is {status} after revalidation of version {row['version_hash']}: "
                "approvals invalidated, sync refused; correct the inputs and re-evaluate"
            )

        ev = evaluate(intake.terms, intake.legal_clauses, intake.documents, self.config)
        if ev.version_hash == row["version_hash"]:
            return None
        with transaction(self.conn):
            self._audit_intake("REVALIDATION_EXTRACTED", actor_id, deal_id, intake)
            self._reroute(deal_id, row, intake, ev, amendments, actor_id, trigger)
        reason = "policy changed" if policy_changed else "inputs changed"
        return f"{reason} since {deal_id} was routed; deal re-routed, re-approval required"

    def revalidate(self, deal_id: str, actor_id: str) -> DealView:
        """Check the current version against the authoritative documents and the active policy now.

        Approvals are invalidated here as soon as the inputs stop supporting them, without waiting
        for approve() or sync(). The returned view shows the resulting status.
        """
        row = self._require(deal_id)
        self._guard_current(deal_id, row, actor_id)
        return self.view(deal_id)

    def _block_current(self, deal_id: str, row, intake: Intake, amendments: List[str],
                       actor_id: str, trigger: str) -> str:
        status = _INTAKE_TO_STATUS[intake.status]
        blocking = intake.missing + intake.mismatches + intake.clarifications
        old_hash = row["version_hash"]
        with transaction(self.conn):
            self._audit_intake("REVALIDATION_EXTRACTED", actor_id, deal_id, intake)
            invalidated = self.conn.execute(
                "UPDATE approvals SET active=0 WHERE deal_id=? AND version_hash=? AND active=1",
                (deal_id, old_hash),
            ).rowcount
            if invalidated:
                self.audit.append("APPROVAL_INVALIDATED", actor_id, deal_id, {
                    "old_version_hash": old_hash, "count": invalidated, "reason": trigger,
                })
            self._upsert_deal(deal_id, status, row["submitter_id"], amendments,
                              terms_json=canonical({"_blocking": blocking}), version_hash=None,
                              tier=None, legal=None, evaluation_json=None, reapproval=0)
            self.audit.append("REVALIDATION_BLOCKED", actor_id, deal_id, {
                "trigger": trigger,
                "status": status,
                "affected_version_hash": old_hash,
                "blocking": blocking,
            })
        return status

    # ---- approvals
    def approve(self, deal_id: str, actor_id: str, track: str = TRACK_FIN) -> DealView:
        row = self._require(deal_id)
        if _is_blocked(row["status"]):
            raise DealServiceError(f"{deal_id} is {row['status']}; nothing to approve")
        refusal = self._guard_current(deal_id, row, actor_id)
        if refusal:
            raise DealServiceError(refusal)
        h = row["version_hash"]
        fin_approver = self._active_approval(deal_id, TRACK_FIN, h)
        legal_approver = self._active_approval(deal_id, TRACK_LEGAL, h)
        amenders = self._amenders(deal_id, h)
        try:
            if track == TRACK_FIN:
                if fin_approver is not None:
                    raise DealServiceError("financial approval already granted for this version")
                rbac.check_financial_approval(
                    self.directory, actor_id, row["financial_tier"], row["submitter_id"],
                    other_track_approver=legal_approver["approver_id"] if legal_approver else None,
                    version_amenders=amenders,
                )
                tier_or_role = row["financial_tier"]
            elif track == TRACK_LEGAL:
                if row["legal_status"] != LEGAL_REQUIRED:
                    raise DealServiceError("no legal review required for this deal")
                if legal_approver is not None:
                    raise DealServiceError("legal approval already granted for this version")
                rbac.check_legal_review(
                    self.directory, actor_id, row["submitter_id"],
                    other_track_approver=fin_approver["approver_id"] if fin_approver else None,
                    version_amenders=amenders,
                )
                tier_or_role = rbac.LEGAL_ROLE
            else:
                raise DealServiceError(f"unknown track {track}")
        except rbac.AuthorizationError as exc:
            with transaction(self.conn):
                self.audit.append("APPROVAL_REJECTED", actor_id, deal_id, {
                    "track": track, "version_hash": h, "reason": str(exc),
                })
            raise

        with transaction(self.conn):
            self._record_approval(deal_id, track, h, tier_or_role, actor_id)
            self.audit.append("APPROVAL_GRANTED", actor_id, deal_id, {
                "track": track, "version_hash": h, "tier_or_role": tier_or_role,
            })
            self._refresh_status(deal_id)
        return self.view(deal_id)

    # ---- material change
    def change_terms(self, deal_id: str, amendment: str, actor_id: str) -> DealView:
        row = self._require(deal_id)
        # NEEDS_CLARIFICATION may be resolved by an amendment (e.g. one that states the payment terms).
        if row["status"].startswith("BLOCKED"):
            raise DealServiceError(f"{deal_id} is {row['status']}; cannot amend")
        try:
            rbac.check_can_change_terms(self.directory, actor_id, row["submitter_id"])
        except rbac.AuthorizationError as exc:
            with transaction(self.conn):
                self.audit.append("TERMS_CHANGE_REJECTED", actor_id, deal_id, {"reason": str(exc)})
            raise

        amendments = json.loads(row["amendments_json"]) + [amendment]
        return self._revalidate(deal_id, row, amendments, actor_id, amendment)

    def _revalidate(self, deal_id: str, row, amendments: List[str], actor_id: str, amendment: str) -> DealView:
        """Apply a proposed amendment. A proposal that cannot be applied is rejected without touching
        the deal: the current version, its status and its active approvals stay as they are."""
        crm = self.crm_rows[deal_id]
        intake = load_intake(deal_id, self.data_dir, crm, self.extractor, amendments, self.config.policy)
        if intake.status != "OK":
            blocking = intake.missing + intake.mismatches + intake.clarifications
            with transaction(self.conn):
                self._audit_intake("AMENDMENT_EXTRACTED", actor_id, deal_id, intake)
                self.audit.append("AMENDMENT_BLOCKED", actor_id, deal_id, {
                    "amendment": amendment, "blocking": blocking, "version_hash": row["version_hash"],
                })
            raise DealServiceError(f"amendment {amendment} cannot be applied: {blocking}")

        ev = evaluate(intake.terms, intake.legal_clauses, intake.documents, self.config)
        with transaction(self.conn):
            self._audit_intake("AMENDMENT_EXTRACTED", actor_id, deal_id, intake)
            self._reroute(deal_id, row, intake, ev, amendments, actor_id, amendment)
        return self.view(deal_id)

    def _reroute(self, deal_id: str, row, intake: Intake, ev: Evaluation, amendments: List[str],
                 actor_id: str, trigger: str) -> None:
        """Store a freshly evaluated version. Caller holds the transaction. A changed version hash
        invalidates approvals bound to the old hash and moves the deal to PENDING_REAPPROVAL.
        `trigger` is the audit label: an amendment file name, POLICY_CHANGED or INPUTS_CHANGED."""
        old_hash = row["version_hash"]
        old_layers = json.loads(row["evaluation_json"])["layers"] if row["evaluation_json"] else {}
        # Whoever produces a version (even a no-op amendment) may never approve that version.
        self.conn.execute(
            "INSERT OR IGNORE INTO version_amenders (deal_id, version_hash, actor_id) VALUES (?, ?, ?)",
            (deal_id, ev.version_hash, actor_id),
        )
        if ev.version_hash == old_hash:
            self.conn.execute("UPDATE deals SET amendments_json=? WHERE deal_id=?",
                              (canonical(amendments), deal_id))
            self.audit.append("TERMS_UNCHANGED", actor_id, deal_id, {
                "amendment": trigger, "version_hash": old_hash,
            })
            return

        self.audit.append("MATERIAL_TERM_CHANGED", actor_id, deal_id, {
            "amendment": trigger,
            "old_version_hash": old_hash,
            "new_version_hash": ev.version_hash,
            "old_layers": old_layers,
            "new_layers": ev.waterfall.as_layers(),
        })
        invalidated = self.conn.execute(
            "UPDATE approvals SET active=0 WHERE deal_id=? AND version_hash=? AND active=1",
            (deal_id, old_hash),
        ).rowcount
        if invalidated:
            self.audit.append("APPROVAL_INVALIDATED", actor_id, deal_id, {
                "old_version_hash": old_hash, "count": invalidated, "reason": trigger,
            })
        reapproval = 1 if invalidated else 0
        self._upsert_deal(deal_id, STATUS_PENDING_REAPPROVAL, row["submitter_id"], amendments,
                          terms_json=canonical(_terms_dict(intake.terms)),
                          version_hash=ev.version_hash, tier=ev.routing.tier,
                          legal=ev.routing.legal_status, evaluation_json=ev.to_json(),
                          reapproval=reapproval)
        self.audit.append("DEAL_EVALUATED", actor_id, deal_id, self._eval_payload(ev))
        self._auto_approve_if_eligible(deal_id, ev)
        self._refresh_status(deal_id)

    # ---- CRM sync
    def sync(self, deal_id: str, actor_id: str = SYNC_ACTOR, simulate_timeouts: int = 0,
             max_attempts: int = 3) -> SyncResult:
        row = self._require(deal_id)
        refusal = self._guard_current(deal_id, row, actor_id)
        if refusal:
            raise DealServiceError(refusal)
        if row["status"] != STATUS_APPROVED:
            with transaction(self.conn):
                self.audit.append("SYNC_REFUSED", actor_id, deal_id, {"status": row["status"]})
            raise DealServiceError(f"sync refused: {deal_id} is {row['status']}, not APPROVED")

        ev = json.loads(row["evaluation_json"])
        payload = {
            "deal_id": deal_id,
            "version_hash": row["version_hash"],
            "status": row["status"],
            "financial_tier": row["financial_tier"],
            "legal_status": row["legal_status"],
            "realized_revenue": ev["layers"]["C_realized_revenue"],
            "effective_discount_pct": ev["layers"]["D_effective_discount_pct"],
            "dcm_pct": ev["layers"]["F_deal_contribution_margin_pct"],
            "headline_discount_pct": self.crm_rows[deal_id]["headline_discount_pct"],
        }
        self.crm.arm_timeouts(simulate_timeouts)
        with transaction(self.conn):
            self.audit.append("CRM_SYNC_STARTED", actor_id, deal_id, {"version_hash": row["version_hash"]})
            result = sync_opportunity(self.conn, self.audit, self.crm, deal_id,
                                      row["version_hash"], payload, max_attempts=max_attempts)
        if not result.read_back_ok:
            raise DealServiceError(f"CRM read-back verification failed for {deal_id}")
        return result


def _terms_dict(terms: DealTerms) -> dict:
    return {
        "deal_id": terms.deal_id,
        "term_months": terms.term_months,
        "list_value": _norm(terms.list_value),
        "headline_discount_pct": _norm(terms.headline_discount_pct),
        "paid_month_fractions": [_norm(f) for f in terms.paid_month_fractions],
        "partner_commission_pct": _norm(terms.partner_commission_pct),
        "direct_delivery_cost": _norm(terms.direct_delivery_cost),
        "onboarding_fee_list": _norm(terms.onboarding_fee_list),
        "waived_implementation_fee": bool(terms.waived_implementation_fee),
        "sla_tier": terms.sla_tier,
        "payment_terms": terms.payment_terms,
    }
