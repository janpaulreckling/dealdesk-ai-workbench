#!/usr/bin/env python3
"""End-to-end acceptance run for the Signature demo (DEAL-2026-001) plus the boundary deals.

Flow:
  1. Intake + routing for every CRM deal (boundary overview), asserted against expected outcomes.
  2. Signature deal: SoD refusal (AE self-approval), VP Finance approval -> APPROVED.
  3. Material change after approval (amendment 01: 4 free months) -> approval invalidated,
     PENDING_REAPPROVAL, CFO / Executive Approver required. Sync is refused meanwhile.
  4. Under-authority attempt (VP Finance on CFO tier) refused; CFO approval -> APPROVED.
  5. CRM sync with a simulated lost response: retry is a replay, exactly one CRM record, read-back verified.
  6. Audit chain verified; JSONL export and checkpoint written to output/.

Usage:
    python3 src/run_demo_flow.py --mock     # deterministic extraction (no network)
    python3 src/run_demo_flow.py --live     # live LLM extraction via LLM_PROVIDER/LLM_MODEL/LLM_API_KEY
                                            # (no fallback to mock; CRM stays the local sandbox)

Exit codes: 0 = all checks passed, 1 = a check failed, 2 = configuration/extraction error.
"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src import commercial_engine as ce  # noqa: E402
from src import rbac, state_store  # noqa: E402
from src.audit_log import AuditLog  # noqa: E402
from src.term_reconciliation import (  # noqa: E402
    ExtractionError,
    LiveExtractor,
    ProseAssistedExtractor,
    MockExtractor,
    adapter_from_env,
    load_crm_rows,
)

SIGNATURE = "DEAL-2026-001"
AMENDMENT = "DEAL-2026-001_amendment_01.txt"
ORG = "vpf.demo.01"  # VP Finance
CFO = "cfo.demo.01"
AE = "ae.demo.01"  # submitter of DEAL-2026-001
LEGAL = "legal.demo.01"

# Expected outcome per CRM deal: (status, financial tier, legal status)
EXPECTED: Dict[str, Tuple[str, Optional[str], Optional[str]]] = {
    "DEAL-2026-001": ("PENDING_APPROVAL", "VP Finance", "NOT_REQUIRED"),
    "DEAL-2026-002": ("APPROVED", "SYSTEM_AUTO_APPROVE", "NOT_REQUIRED"),
    "DEAL-2026-003": ("PENDING_APPROVAL", "AE", "NOT_REQUIRED"),
    "DEAL-2026-004": ("PENDING_APPROVAL", "Deal Desk Analyst", "NOT_REQUIRED"),
    "DEAL-2026-005": ("PENDING_APPROVAL", "VP Finance", "NOT_REQUIRED"),
    "DEAL-2026-006": ("PENDING_APPROVAL", "VP Finance", "NOT_REQUIRED"),
    "DEAL-2026-007": ("PENDING_APPROVAL", "CFO / Executive Approver", "NOT_REQUIRED"),
    "DEAL-2026-008": ("PENDING_LEGAL_REVIEW", "SYSTEM_AUTO_APPROVE", "LEGAL_REVIEW_REQUIRED"),
    "DEAL-2026-009": ("PENDING_APPROVAL", "Deal Desk Analyst", "NOT_REQUIRED"),
    "DEAL-2026-010": ("BLOCKED_MISSING_DATA", None, None),
}


class Checks:
    def __init__(self) -> None:
        self.rows: List[Tuple[bool, str]] = []

    def check(self, condition: bool, label: str) -> None:
        self.rows.append((bool(condition), label))
        print(f"  [{'PASS' if condition else 'FAIL'}] {label}")

    @property
    def failed(self) -> int:
        return sum(1 for ok, _ in self.rows if not ok)


def headline_only_tier(headline_pct: Decimal, config: ce.Config) -> str:
    """What routing would say if the CRM headline were used instead of the effective discount."""
    return ce._band_by_max(headline_pct, config.matrix["triggers"]["effective_discount_pct"]["bands"])


def _print_view(label: str, view: ce.DealView) -> None:
    print(f"  {label}: status={view.status} tier={view.financial_tier} legal={view.legal_status} "
          f"reapproval={view.reapproval_required}")


def run(mode: str, root: Path = REPO_ROOT) -> int:
    data_dir = root / "data"
    config_dir = root / "config"
    out_dir = root / "output"
    out_dir.mkdir(parents=True, exist_ok=True)

    # Build extractor first: live misconfiguration aborts before any DB is touched.
    extractor = MockExtractor() if mode == "mock" else ProseAssistedExtractor(adapter_from_env())

    db_path = out_dir / f"demo_{mode}.db"
    for stale in (db_path, Path(str(db_path) + "-journal")):
        if stale.exists():
            stale.unlink()
    conn = state_store.connect(str(db_path))
    config = ce.load_config(config_dir)
    directory = rbac.Directory.load(data_dir / "org_directory.json")
    crm = load_crm_rows(data_dir / "crm_accounts.csv")
    svc = ce.DealService(conn, config, directory, extractor, data_dir, crm)
    checks = Checks()

    print(f"== DealDesk demo ({mode}) ==")
    print("\n[1] Intake and routing, all CRM deals (boundary overview)")
    for deal_id in crm:
        view = svc.intake(deal_id)
        exp = EXPECTED[deal_id]
        got = (view.status, view.financial_tier, view.legal_status)
        _print_view(deal_id, view)
        checks.check(got == exp, f"{deal_id} routes to {exp}")

    sig_layers = svc.view(SIGNATURE).layers
    print("\n[2] Signature waterfall (A-F)")
    for key, value in sig_layers.items():
        print(f"  {key:<34} {value}")
    checks.check(sig_layers["A_list_value"] == "240000.00", "A list value = 240,000.00")
    checks.check(sig_layers["B_contract_value"] == "204000.00", "B contract value after 15% = 204,000.00")
    checks.check(sig_layers["C_realized_revenue"] == "153000.00", "C realized revenue after 3 free months = 153,000.00")
    checks.check(sig_layers["D_effective_discount_pct"] == "36.25", "D effective discount = 36.25%")
    checks.check(sig_layers["E_partner_commission"] == "15300.00", "E partner commission = 15,300.00")
    checks.check(sig_layers["F_contribution"] == "95700.00", "F contribution = 95,700.00")
    checks.check(sig_layers["F_deal_contribution_margin_pct"] == "62.55", "F DCM = 62.55%")
    headline_tier = headline_only_tier(Decimal("15.00"), config)
    print(f"  CRM headline 15% alone would route to: {headline_tier}; effective 36.25% routes to VP Finance")
    checks.check(headline_tier == "AE", "headline-only routing would have been AE (the misrouting risk)")

    print("\n[3] Signature: approval, segregation of duties, RBAC")
    try:
        svc.approve(SIGNATURE, AE)
        checks.check(False, "submitter self-approval must be refused")
    except rbac.AuthorizationError as exc:
        checks.check(True, f"submitter self-approval refused: {exc}")
    view = svc.approve(SIGNATURE, ORG, ce.TRACK_FIN)
    _print_view("after VP Finance approval", view)
    checks.check(view.status == "APPROVED", "VP Finance approval -> APPROVED")

    print("\n[4] Material change after approval (amendment 01: 4 free months)")
    view = svc.change_terms(SIGNATURE, AMENDMENT, AE)
    _print_view("after amendment", view)
    checks.check(view.status == "PENDING_REAPPROVAL", "amendment invalidates approval -> PENDING_REAPPROVAL")
    checks.check(view.financial_tier == "CFO / Executive Approver", "effective discount 43.33% now routes to CFO")
    checks.check(view.layers.get("D_effective_discount_pct") == "43.33", "new effective discount = 43.33%")
    try:
        svc.sync(SIGNATURE)
        checks.check(False, "sync must be refused while PENDING_REAPPROVAL")
    except ce.DealServiceError:
        checks.check(True, "sync refused while PENDING_REAPPROVAL")
    try:
        svc.approve(SIGNATURE, ORG, ce.TRACK_FIN)
        checks.check(False, "VP Finance must not approve CFO-tier version")
    except rbac.AuthorizationError as exc:
        checks.check(True, f"VP Finance refused on CFO tier ({exc})")

    print("\n[5] Re-approval by CFO / Executive Approver")
    view = svc.approve(SIGNATURE, CFO, ce.TRACK_FIN)
    _print_view("after CFO approval", view)
    checks.check(view.status == "APPROVED", "CFO approval -> APPROVED")

    print("\n[6] CRM sync with simulated lost response, retry, read-back")
    result = svc.sync(SIGNATURE, simulate_timeouts=1)
    print(f"  attempts={result.attempts} write={result.write_outcome} records={result.record_count} "
          f"read_back_ok={result.read_back_ok}")
    checks.check(result.attempts == 2 and result.retried, "first attempt lost, retry performed")
    checks.check(result.write_outcome == "replayed", "retry is an idempotent replay (no second write)")
    checks.check(result.record_count == 1 and result.read_back_ok, "exactly one CRM record, read-back verified")

    print("\n[7] Other deals: legal track (DEAL-2026-008)")
    view = svc.approve("DEAL-2026-008", LEGAL, ce.TRACK_LEGAL)
    checks.check(view.status == "APPROVED", "legal approval completes DEAL-2026-008")

    print("\n[8] Audit chain and exports")
    audit = AuditLog(conn)
    verify = audit.verify()
    checks.check(verify.ok, f"audit chain valid ({verify.count} events)")
    event_types = {r["event_type"] for r in conn.execute("SELECT DISTINCT event_type FROM audit_events")}
    for needed in ("APPROVAL_REJECTED", "MATERIAL_TERM_CHANGED", "APPROVAL_INVALIDATED",
                   "SYNC_REFUSED", "CRM_SYNC_RETRY", "CRM_SYNC_VERIFIED"):
        checks.check(needed in event_types, f"audit contains {needed}")
    jsonl = out_dir / f"audit_{mode}.jsonl"
    exported = audit.export_jsonl(jsonl)
    checkpoint = audit.checkpoint(out_dir / f"audit_checkpoint_{mode}.json")
    checks.check(exported == verify.count, f"JSONL export complete ({exported} lines)")
    summary = {
        "mode": mode,
        "passed": checks.failed == 0,
        "checks": [{"ok": ok, "label": label} for ok, label in checks.rows],
        "signature_layers": sig_layers,
        "audit_events": verify.count,
        "checkpoint": checkpoint,
        "db": str(db_path),
    }
    (out_dir / f"demo_summary_{mode}.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    conn.close()

    print(f"\nResult: {len(checks.rows) - checks.failed}/{len(checks.rows)} checks passed")
    print(f"Artifacts: {jsonl}, {out_dir / f'audit_checkpoint_{mode}.json'}")
    return 0 if checks.failed == 0 else 1


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="DealDesk Meilenstein 1 end-to-end demo.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--mock", action="store_true", help="deterministic mock extraction")
    mode.add_argument("--live", action="store_true", help="live LLM extraction (no mock fallback)")
    args = parser.parse_args(argv)
    try:
        return run("mock" if args.mock else "live")
    except ExtractionError as exc:
        print(f"ABORTED (extraction/provider error, no fallback used): {exc}", file=sys.stderr)
        return 2
    except ce.DealServiceError as exc:
        print(f"ABORTED (service error): {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(_main())
