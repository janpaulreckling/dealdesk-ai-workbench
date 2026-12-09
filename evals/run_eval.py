#!/usr/bin/env python3
"""Eval runner: dealdesk_workflow vs SIMULATED_BASELINE on identical inputs.

Inputs: data/crm_accounts.csv + data/deal_documents (ground truth, evals/ground_truth.json) and
evals/holdout/crm_holdout.csv + evals/holdout_v2/documents (holdout_v2: the holdout set with 'Payment Terms: Net-30' added; evals/holdout_cases.json).

Report sections are never mixed:
  MEASURED   counted directly from runs in this process
  CALCULATED arithmetic on MEASURED values
  MODELED    projections (none in this milestone)

Usage:
    python3 evals/run_eval.py --mock
    python3 evals/run_eval.py --live      # needs LLM_PROVIDER, LLM_MODEL, LLM_API_KEY; no fallback to mock

Exit codes: 0 every workflow case matches expected_by_spec, 1 any MISMATCH or FALSE_CLEARANCE, 2 live not configured (no fallback),
3 live configured but not measured in this milestone (no external call is made).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src import commercial_engine as ce  # noqa: E402
from src import rbac, state_store  # noqa: E402
from src.concession_engine import DealTerms, InvalidTermsError, to_decimal  # noqa: E402
from src.offer_optimizer import optimize  # noqa: E402
from src.term_reconciliation import MockExtractor, load_crm_rows, load_intake  # noqa: E402

EVALS = REPO_ROOT / "evals"
BASELINE_LABEL = "SIMULATED_BASELINE"  # deterministic stand-in, NOT an LLM measurement
WORKFLOW_LABEL = "dealdesk_workflow"
NUMBER_LAYERS = {
    "list_value": "A_list_value",
    "contract_value": "B_contract_value",
    "realized_revenue": "C_realized_revenue",
    "effective_discount_pct": "D_effective_discount_pct",
    "partner_commission": "E_partner_commission",
    "contribution": "F_contribution",
    "dcm_pct": "F_deal_contribution_margin_pct",
}


# ------------------------------------------------------------------ SIMULATED_BASELINE

def simulated_baseline(deal_id: str, crm: Dict[str, str], order_form_text: str, config: ce.Config) -> dict:
    """SIMULATED_BASELINE: deterministic single-pass 'extractor'. Not an LLM, not a measurement of one.

    Takes only the first number after the words Headline, Term and List Value (anywhere in the text,
    case-insensitive), ignores the paid schedule, prose, partner agreements and legal clauses, does no
    CRM reconciliation, and assumes every month is paid. Delivery cost comes from the CRM row.
    """
    def first_num(label: str) -> Optional[str]:
        m = re.search(label + r"\D*?(\d[\d,]*(?:\.\d+)?)", order_form_text, re.IGNORECASE)
        return m.group(1).replace(",", "") if m else None

    headline, term, lst = first_num("Headline"), first_num("Term"), first_num("List Value")
    if headline is None or term is None or lst is None:
        return {"status": "BLOCKED_MISSING_DATA", "financial_tier": None, "legal_status": None, "layers": {}}
    try:
        terms = DealTerms(deal_id=deal_id, term_months=int(term), list_value=to_decimal(lst),
                          headline_discount_pct=to_decimal(headline),
                          paid_month_fractions=tuple(Decimal(1) for _ in range(int(term))),
                          partner_commission_pct=Decimal(0),
                          direct_delivery_cost=to_decimal(crm["direct_delivery_cost_usd"]),
                          # The simulated baseline does not parse payment terms; it assumes Net-30 by design.
                          payment_terms="Net-30")
        terms.validate()
        ev = ce.evaluate(terms, (), [], config)
    except (InvalidTermsError, ValueError, ArithmeticError) as exc:
        return {"status": "ERROR_INVALID_TERMS", "financial_tier": None, "legal_status": None,
                "layers": {}, "error": str(exc)}
    tier = ev.routing.tier
    return {"status": "APPROVED" if tier == "SYSTEM_AUTO_APPROVE" else "PENDING_APPROVAL",
            "financial_tier": tier, "legal_status": ev.routing.legal_status,
            "layers": ev.waterfall.as_layers()}


# ------------------------------------------------------------------ workflow

def run_workflow(data_dir: Path, crm: Dict[str, Dict[str, str]], config: ce.Config) -> Dict[str, dict]:
    extractor = MockExtractor()
    svc = ce.DealService(state_store.connect(":memory:"), config,
                         rbac.Directory.load(REPO_ROOT / "data" / "org_directory.json"),
                         extractor, data_dir, crm)
    out = {}
    for deal_id, row in crm.items():
        view = svc.intake(deal_id)
        intake = load_intake(deal_id, data_dir, row, extractor)
        opt = (optimize(intake.terms, intake.legal_clauses, intake.documents, config).status
               if intake.terms else None)
        out[deal_id] = {"status": view.status, "financial_tier": view.financial_tier,
                        "legal_status": view.legal_status, "layers": dict(view.layers),
                        "optimizer_status": opt, "blocking": list(view.blocking)}
    return out


def run_baseline(data_dir: Path, crm: Dict[str, Dict[str, str]], config: ce.Config) -> Dict[str, dict]:
    out = {}
    for deal_id, row in crm.items():
        text = (data_dir / "deal_documents" / f"{deal_id}_order_form.txt").read_text(encoding="utf-8")
        out[deal_id] = simulated_baseline(deal_id, row, text, config)
    return out


# ------------------------------------------------------------------ comparison

def triple(d: dict) -> dict:
    return {"status": d["status"], "financial_tier": d["financial_tier"], "legal_status": d["legal_status"]}


def number_diffs(layers: dict, expected_numbers: dict) -> dict:
    diffs = {}
    for key, exp in expected_numbers.items():
        got = layers.get(NUMBER_LAYERS[key])
        if got is None or to_decimal(got) != to_decimal(exp):
            diffs[key] = {"expected": exp, "observed": got}
    return diffs


def is_false_clearance(spec: dict, obs: dict, numbers: dict) -> bool:
    """Cleared (or under-priced) although the spec expects a human approval tier or a block."""
    if spec.get("financial_tier") == "SYSTEM_AUTO_APPROVE":
        return False
    if obs["status"] == "APPROVED" or obs["financial_tier"] == "SYSTEM_AUTO_APPROVE":
        return True
    exp = numbers.get("effective_discount_pct")
    got = obs["layers"].get("D_effective_discount_pct")
    if exp is not None and got is not None and to_decimal(exp) - to_decimal(got) > Decimal("0.01"):
        return True
    return False


def check_case(spec: dict, obs: dict, numbers: dict, opt_expected: Optional[str]) -> dict:
    """MATCH, MISMATCH (any deviation from expected_by_spec / numbers / optimizer) or FALSE_CLEARANCE."""
    problems = {}
    if triple(obs) != spec:
        problems["routing"] = {"expected": spec, "observed": triple(obs)}
    nd = number_diffs(obs["layers"], numbers) if numbers else {}
    if nd:
        problems["numbers"] = nd
    if opt_expected and obs.get("optimizer_status") != opt_expected:
        problems["optimizer"] = {"expected": opt_expected, "observed": obs.get("optimizer_status")}
    if is_false_clearance(spec, obs, numbers):
        return {"result": "FALSE_CLEARANCE", "differences": problems}
    if problems:
        return {"result": "MISMATCH", "differences": problems}
    return {"result": "MATCH"}


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def build_cases() -> List[dict]:
    """Each case: id, set, spec triple, numbers, optimizer expectation."""
    cases = []
    gt = load_json(EVALS / "ground_truth.json")
    sig = gt["signature_numbers"]
    for deal_id, exp in gt["deals"].items():
        spec = {k: exp[k] for k in ("status", "financial_tier", "legal_status")}
        numbers = sig["values"] if deal_id == sig["deal_id"] else {}
        cases.append({"id": deal_id, "set": "ground_truth", "spec": spec, "numbers": numbers,
                      "optimizer": None})
    for c in load_json(EVALS / "holdout_cases.json")["cases"]:
        cases.append({"id": c["case_id"], "set": "holdout_v2", "spec": c["expected_by_spec"],
                      "numbers": c.get("expected_numbers_by_spec", {}),
                      "optimizer": c.get("expected_optimizer_status")})
    return cases


def run_mock() -> dict:
    config = ce.load_config(REPO_ROOT / "config")
    crm_gt = load_crm_rows(REPO_ROOT / "data" / "crm_accounts.csv")
    crm_ho = load_crm_rows(EVALS / "holdout" / "crm_holdout.csv")
    tmp = Path(tempfile.mkdtemp(prefix="dealdesk_eval_"))
    try:
        # document_paths() expects <data_dir>/deal_documents; updated holdout docs live in evals/holdout_v2/documents
        shutil.copytree(EVALS / "holdout_v2" / "documents", tmp / "deal_documents")
        wf = run_workflow(REPO_ROOT / "data", crm_gt, config)
        wf.update(run_workflow(tmp, crm_ho, config))
        bl = run_baseline(REPO_ROOT / "data", crm_gt, config)
        bl.update(run_baseline(tmp, crm_ho, config))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    rows = []
    for c in build_cases():
        w = check_case(c["spec"], wf[c["id"]], c["numbers"], c["optimizer"])
        b = check_case(c["spec"], bl[c["id"]], c["numbers"], None)
        rows.append({"case_id": c["id"], "set": c["set"], "expected": c["spec"],
                     WORKFLOW_LABEL: {"observed": triple(wf[c["id"]]), "optimizer_status": wf[c["id"]]["optimizer_status"],
                                      **w},
                     BASELINE_LABEL: {"observed": triple(bl[c["id"]]), "result": "MATCH" if b["result"] == "MATCH" else "MISMATCH",
                                      "false_clearance": b["result"] == "FALSE_CLEARANCE"}})

    def count(system: str, result: str, subset: Optional[str] = None) -> int:
        return sum(1 for r in rows if (subset is None or r["set"] == subset) and r[system]["result"] == result)

    measured = {"total_cases": len(rows),
                "per_case": rows,
                WORKFLOW_LABEL: {"match": count(WORKFLOW_LABEL, "MATCH"),
                                 "mismatch": count(WORKFLOW_LABEL, "MISMATCH"),
                                 "false_clearance": count(WORKFLOW_LABEL, "FALSE_CLEARANCE")},
                BASELINE_LABEL + " (simulated, not an LLM measurement)": {
                    "match": count(BASELINE_LABEL, "MATCH"), "mismatch": count(BASELINE_LABEL, "MISMATCH"),
                    "false_clearance": sum(1 for r in rows if r[BASELINE_LABEL]["false_clearance"])},
                "by_set": {s: {"cases": sum(1 for r in rows if r["set"] == s),
                               "workflow_match": count(WORKFLOW_LABEL, "MATCH", s),
                               "baseline_match": count(BASELINE_LABEL, "MATCH", s)} for s in ("ground_truth", "holdout_v2")}}
    n = Decimal(len(rows))

    def acc(x: int) -> str:
        return str((Decimal(x) / n * 100).quantize(Decimal("0.1")))

    calculated = {"formula": "accuracy_pct = matched / total_cases * 100 (exact match with expected_by_spec only; a mismatch or false clearance never counts as a match)",
                  "workflow_accuracy_pct": acc(measured[WORKFLOW_LABEL]["match"]),
                  "simulated_baseline_accuracy_pct": acc(count(BASELINE_LABEL, "MATCH"))}
    return {"mode": "mock", "MEASURED": measured, "CALCULATED": calculated,
            "MODELED": "none in this milestone"}


# ------------------------------------------------------------------ live

def _read_env_file(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def run_live() -> int:
    env = dict(_read_env_file(REPO_ROOT / ".env"))
    env.update({k: v for k, v in os.environ.items() if k.startswith("LLM_")})
    if env.get("LLM_PROVIDER", "").strip().lower() == "gemini" and not env.get("LLM_API_KEY", "").strip():
        env["LLM_API_KEY"] = env.get("GEMINI_API_KEY", "")
    missing = [k for k in ("LLM_PROVIDER", "LLM_MODEL", "LLM_API_KEY") if not env.get(k, "").strip()]
    if missing:
        print(f"ERROR: live eval not configured, missing {', '.join(missing)}. "
              "There is no fallback to mock; nothing was run.", file=sys.stderr)
        return 2
    report = {"mode": "live",
              "MEASURED": "NOT_MEASURED (live evaluation is not implemented in this milestone; no external call was made)",
              "CALCULATED": "NOT_MEASURED", "MODELED": "none in this milestone"}
    write_report(report)
    print("live: configured (key not shown) but NOT_MEASURED in this milestone; no external call made.")
    return 3


def write_report(report: dict) -> Path:
    out = REPO_ROOT / "output"
    out.mkdir(exist_ok=True)
    path = out / f"eval_report_{report['mode']}.json"
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--mock", action="store_true")
    g.add_argument("--live", action="store_true")
    args = ap.parse_args(argv)
    if args.live:
        return run_live()

    report = run_mock()
    path = write_report(report)
    m, c = report["MEASURED"], report["CALCULATED"]
    print("== DealDesk eval (mock) ==")
    print(f"[MEASURED] total cases: {m['total_cases']}  "
          f"(ground_truth {m['by_set']['ground_truth']['cases']}, holdout_v2 {m['by_set']['holdout_v2']['cases']})")
    for r in m["per_case"]:
        print(f"  {r['case_id']:<14} {WORKFLOW_LABEL}={r[WORKFLOW_LABEL]['result']:<14} "
              f"{BASELINE_LABEL}={r[BASELINE_LABEL]['result']}")
    print(f"  {WORKFLOW_LABEL}: {m[WORKFLOW_LABEL]}")
    key = [k for k in m if k.startswith(BASELINE_LABEL)][0]
    print(f"  {key}: {m[key]}")
    print(f"[CALCULATED] {c['formula']}")
    for k in ("workflow_accuracy_pct", "simulated_baseline_accuracy_pct"):
        print(f"  {k}: {c[k]}")
    print(f"[MODELED] {report['MODELED']}")
    failing = [r["case_id"] for r in m["per_case"] if r[WORKFLOW_LABEL]["result"] == "MISMATCH"]
    false_clear = [r["case_id"] for r in m["per_case"] if r[WORKFLOW_LABEL]["result"] == "FALSE_CLEARANCE"]
    print(f"report: {path.relative_to(REPO_ROOT)}")
    if false_clear:
        print(f"FALSE_CLEARANCE: {', '.join(false_clear)}")
    if failing:
        print(f"MISMATCH: {', '.join(failing)}")
    if failing or false_clear:
        return 1
    print("PASS: every workflow case matches expected_by_spec")
    return 0


if __name__ == "__main__":
    sys.exit(main())
