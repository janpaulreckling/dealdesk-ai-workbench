"""Partner commission must agree across all documents; a conflicting amendment blocks the deal.

Regression: load_intake used the first commission record and ignored later ones, so an amendment
stating a different commission was silently dropped and the waterfall understated partner commission.
"""

import shutil
from decimal import Decimal
from pathlib import Path

from src.term_reconciliation import MockExtractor, load_crm_rows, load_intake

REPO = Path(__file__).resolve().parent.parent
AMENDMENT = "DEAL-2026-001_amendment_01.txt"


def _stage(tmp_path, extra_amendment_line=None):
    data = tmp_path / "data"
    shutil.copytree(REPO / "data", data)
    if extra_amendment_line is not None:
        with (data / "deal_documents" / AMENDMENT).open("a", encoding="utf-8") as fh:
            fh.write(extra_amendment_line + "\n")
    return data


def _intake(data_dir, amendments=()):
    crm = load_crm_rows(data_dir / "crm_accounts.csv")["DEAL-2026-001"]
    return load_intake("DEAL-2026-001", data_dir, crm, MockExtractor(), list(amendments))


def test_unchanged_commission_is_clean(tmp_path):
    data = _stage(tmp_path)
    intake = _intake(data, [AMENDMENT])
    assert intake.status == "OK"
    assert intake.terms.partner_commission_pct == Decimal("10.00")


def test_conflicting_amendment_commission_blocks_deal(tmp_path):
    data = _stage(tmp_path, "Partner Commission: 25.00% of Realized Net Revenue")
    intake = _intake(data, [AMENDMENT])
    assert intake.status == "BLOCKED_RECONCILIATION"
    assert any("partner_commission_pct conflicts" in m and "10.00" in m and "25.00" in m
               for m in intake.mismatches)
    assert intake.terms is None


def test_conflict_is_detected_without_amendment_in_intake(tmp_path):
    # Same commission line in the amendment but the amendment is not part of this intake: no conflict.
    data = _stage(tmp_path, "Partner Commission: 25.00% of Realized Net Revenue")
    intake = _intake(data, [])
    assert intake.status == "OK"
    assert intake.terms.partner_commission_pct == Decimal("10.00")
