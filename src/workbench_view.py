"""Read-only view model for the operator UI and the static dashboard (Meilenstein 2).

Builds a fresh sandbox database from the synthetic demo data and returns plain, JSON-serialisable
dictionaries. Both app.py (Streamlit) and build_dashboard.py use this module, so the interactive
app and the static preview show the same numbers.

Scenarios:
  * "intake":  every CRM deal intaken as-is.
  * "amended": as "intake", plus DEAL-2026-001 amended with amendment_01 by an AE, which invalidates
               the prior approval and requires CFO re-approval.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from src import commercial_engine as ce
from src import rbac, state_store
from src.offer_optimizer import optimize
from src.term_reconciliation import MockExtractor, load_crm_rows, load_intake

REPO_ROOT = Path(__file__).resolve().parent.parent
SIGNATURE = "DEAL-2026-001"
SIGNATURE_AMENDMENT = "DEAL-2026-001_amendment_01.txt"
SCENARIOS = ("intake", "amended")
DEMO_NOTICE = ("Synthetic demo data. Results are recorded outputs of the deterministic mock pipeline, "
               "not live model output and not company data.")


def _dec(value) -> str:
    return "" if value is None else str(value)


def _terms_view(intake) -> Dict[str, Any]:
    """Commercial terms as used by the engine (empty when intake is blocked)."""
    t = intake.terms
    if t is None:
        return {}
    return {
        "list_value": str(t.list_value),
        "headline_discount_pct": str(t.headline_discount_pct),
        "onboarding_fee_list": str(t.onboarding_fee_list),
        "waived_implementation_fee": t.waived_implementation_fee,
        "sla_tier": t.sla_tier,
        "payment_terms": t.payment_terms,
        "partner_commission_pct": str(t.partner_commission_pct),
        "direct_delivery_cost": str(t.direct_delivery_cost),
    }


def _history(conn, deal_id: str) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT seq, ts, event_type, actor_id FROM audit_events WHERE deal_id = ? ORDER BY seq", (deal_id,)
    ).fetchall()
    return [{"seq": r["seq"], "ts": r["ts"], "event": r["event_type"], "actor": r["actor_id"]} for r in rows]


def _eligible_approvers(directory_json: dict, tier: Optional[str], rank: Dict[str, int]) -> List[str]:
    if tier is None or tier not in rank:
        return []
    needed = rank[tier]
    out = []
    for u in directory_json["users"]:
        if not u.get("active", True):
            continue
        fin = max((rank.get(r, -1) for r in u["roles"]), default=-1)
        if fin >= needed and fin > 0:
            out.append(u["id"])
    return out


def build(db_path: Path, scenario: str = "intake", root: Path = REPO_ROOT) -> Dict[str, Any]:
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario {scenario!r}")
    data_dir, config_dir = root / "data", root / "config"
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for stale in (db_path, Path(str(db_path) + "-journal")):
        if stale.exists():
            stale.unlink()

    conn = state_store.connect(str(db_path))
    config = ce.load_config(config_dir)
    dir_json = json.loads((data_dir / "org_directory.json").read_text(encoding="utf-8"))
    directory = rbac.Directory.load(data_dir / "org_directory.json")
    crm = load_crm_rows(data_dir / "crm_accounts.csv")
    svc = ce.DealService(conn, config, directory, MockExtractor(), data_dir, crm)

    for deal_id in crm:
        svc.intake(deal_id)
    if scenario == "amended":
        # Approve first, then amend: the amendment must invalidate a live approval (re-approval).
        svc.approve(SIGNATURE, "vpf.demo.01", ce.TRACK_FIN)
        svc.change_terms(SIGNATURE, SIGNATURE_AMENDMENT, "ae.demo.01")
    # Simulated lost response on the auto-approved deal: the retry must replay, not duplicate.
    svc.sync("DEAL-2026-002", simulate_timeouts=2, max_attempts=3)

    queue, deals = [], {}
    for deal_id in crm:
        view = svc.view(deal_id)
        amendments = [SIGNATURE_AMENDMENT] if (scenario == "amended" and deal_id == SIGNATURE) else []
        intake = load_intake(deal_id, data_dir, crm[deal_id], MockExtractor(), amendments, config.policy)
        layers = view.layers
        queue.append({
            "deal_id": deal_id,
            "account": crm[deal_id].get("account_name", ""),
            "status": view.status,
            "tier": view.financial_tier or "",
            "legal": view.legal_status or "",
            "effective_discount_pct": layers.get("D_effective_discount_pct", ""),
            "dcm_pct": layers.get("F_deal_contribution_margin_pct", ""),
            "reapproval_required": view.reapproval_required,
        })

        detail: Dict[str, Any] = {
            "deal_id": deal_id,
            "status": view.status,
            "version_hash": view.version_hash,
            "crm": crm[deal_id],
            "intake_status": intake.status,
            "missing": intake.missing,
            "mismatches": intake.mismatches,
            "documents": intake.documents,
            "records": [
                {"field": r.name, "value": r.value, "excerpt": r.excerpt, "source": r.source}
                for r in intake.records
            ],
            "terms": _terms_view(intake),
            "notes": list(intake.notes),
            "layers": view.layers,
            "triggers": view.triggers,
            "blocking": view.blocking,
            "approval_gate": {
                "financial_track": {
                    "required_tier": view.financial_tier,
                    "eligible_approvers": _eligible_approvers(dir_json, view.financial_tier, dir_json["role_rank"]),
                    "reapproval_required": view.reapproval_required,
                },
                "legal_track": {
                    "status": view.legal_status or "",
                    "independent": True,
                    "note": "Separate from the financial tier. Never auto-approved.",
                },
            },
            "history": _history(conn, deal_id),
            "sync": _sync_record(conn, deal_id),
        }

        if intake.terms is not None:
            res = optimize(intake.terms, intake.legal_clauses, intake.documents, config)
            detail["offers"] = {
                "status": res.status,
                "current_effective_discount_pct": str(res.current.waterfall.effective_discount_pct),
                "items": [
                    {"id": o.offer_id, "headline_pct": str(o.headline_pct), "free_months": o.free_months,
                     "approval_roles": list(o.approval_roles),
                     "implementation_fee_waived": o.implementation_fee_waived,
                     "payment_terms": o.payment_terms, "sla_tier": o.sla_tier, "months_changed": list(o.changed_months),
                     "deltas": o.deltas}
                    for o in res.offers
                ],
                "not_modeled": list(res.not_modeled),
            }
        else:
            detail["offers"] = {"status": "NOT_APPLICABLE_BLOCKED", "items": [], "not_modeled": []}
        deals[deal_id] = detail

    audit = svc.audit.verify()
    return {
        "notice": DEMO_NOTICE,
        "scenario": scenario,
        "queue": queue,
        "deals": deals,
        "audit": {"ok": audit.ok, "event_count": audit.count, "last_hash": audit.last_hash,
                  "reason": audit.reason, "first_bad_seq": audit.first_bad_seq},
        "crm_sync": _sync_summary(conn),
    }


def _sync_record(conn, deal_id: str) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        "SELECT external_id, idempotency_key, payload_hash, updated_at FROM crm_sandbox_opportunities WHERE deal_id=?",
        (deal_id,),
    ).fetchone()
    if row is None:
        return None
    return {"external_id": row["external_id"], "idempotency_key": row["idempotency_key"],
            "payload_hash": row["payload_hash"], "updated_at": row["updated_at"]}


def _sync_summary(conn) -> Dict[str, Any]:
    n = conn.execute("SELECT COUNT(*) AS n FROM crm_sandbox_opportunities").fetchone()["n"]
    return {"sandbox_records": n, "note": "CRM is a local SQLite sandbox; no external CRM is contacted."}
