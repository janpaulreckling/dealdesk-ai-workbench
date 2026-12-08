"""'Try it yourself' runs for the Streamlit app (synthetic data only).

A visitor edits the order-form (and partner agreement) text of a synthetic deal. The run writes the text
into a throwaway folder under output/, then runs the same intake gate, the same Decimal waterfall, the same
routing and the same counter-offer search as the sandbox. Nothing is persisted and no state is changed.
Extraction is the deterministic mock (rule-based): text the rules do not recognize is flagged, never guessed.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

from src.commercial_engine import Config, evaluate
from src.offer_optimizer import STATUS_ALREADY_WITHIN_TARGET, optimize
from src.term_reconciliation import MockExtractor, load_crm_rows, load_intake

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = REPO_ROOT / "data" / "deal_documents"
CRM_PATH = REPO_ROOT / "data" / "crm_accounts.csv"


def sample_deals() -> Dict[str, Dict[str, str]]:
    """Synthetic CRM rows offered in the try-it selector."""
    return load_crm_rows(CRM_PATH)


def sample_texts(deal_id: str) -> Dict[str, str]:
    """The order form and (optional) partner agreement text, as stored in the demo data."""
    out = {"order_form": (DOCS_DIR / f"{deal_id}_order_form.txt").read_text(encoding="utf-8")}
    agreement = DOCS_DIR / f"{deal_id}_partner_agreement.txt"
    out["partner_agreement"] = agreement.read_text(encoding="utf-8") if agreement.exists() else ""
    return out


def run_trial(deal_id: str, order_form_text: str, partner_text: str, config: Config,
              workdir_root: Optional[Path] = None,
              crm_overrides: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Run intake, waterfall, routing and offer search on user-edited text. Returns a JSON-friendly dict.

    `crm_overrides` edits the synthetic CRM row for this run only (e.g. headline_discount_pct). The gate still
    compares the documents with the CRM, so a document value that disagrees with the CRM is reported, not hidden.
    """
    crm = sample_deals()
    if deal_id not in crm:
        raise ValueError(f"unknown synthetic deal: {deal_id}")
    crm_row = dict(crm[deal_id])
    crm_row.update(crm_overrides or {})
    root = Path(workdir_root) if workdir_root else REPO_ROOT / "output" / "try"
    root.mkdir(parents=True, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="trial_", dir=root))
    try:
        docs = workdir / "deal_documents"
        docs.mkdir()
        (docs / f"{deal_id}_order_form.txt").write_text(order_form_text, encoding="utf-8")
        if partner_text.strip():
            (docs / f"{deal_id}_partner_agreement.txt").write_text(partner_text, encoding="utf-8")
        intake = load_intake(deal_id, workdir, crm_row, MockExtractor(), (), config.policy)
        result: Dict[str, Any] = {
            "deal_id": deal_id,
            "intake_status": intake.status,
            "missing": list(intake.missing),
            "mismatches": list(intake.mismatches),
            "notes": list(intake.notes),
            "records": [{"field": r.name, "value": r.value, "source": r.source} for r in intake.records],
            "documents": [d["name"] for d in intake.documents],
        }
        if intake.terms is None:
            return result

        ev = evaluate(intake.terms, intake.legal_clauses, intake.documents, config)
        result.update({
            "layers": ev.waterfall.as_layers(),
            "tier": ev.routing.tier,
            "legal_status": ev.routing.legal_status,
            "triggers": dict(ev.routing.triggers),
            "version_hash": ev.version_hash,
        })
        opt = optimize(intake.terms, intake.legal_clauses, intake.documents, config)
        result["offers"] = {
            "status": opt.status,
            "items": [
                {"id": o.offer_id, "headline_pct": str(o.headline_pct), "free_months": o.free_months,
                 "route": ", ".join(o.approval_roles), "deltas": dict(o.deltas)}
                for o in opt.offers
            ],
            "not_modeled": list(opt.not_modeled),
            "already_within_target": opt.status == STATUS_ALREADY_WITHIN_TARGET,
        }
        return result
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
