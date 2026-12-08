"""Meilenstein 2: static dashboard preview is self-contained, labelled as synthetic, and not script-injectable."""

import json
import re
from pathlib import Path

from src import build_dashboard as bd

REPO = Path(__file__).resolve().parent.parent


def _page():
    return bd.render(bd.build_payload())


def test_page_is_self_contained_and_labelled_synthetic():
    page = _page()
    assert "<script src=" not in page and "<link " not in page, "no external assets"
    assert "Synthetic demo data" in page
    assert "static demonstration" in page.lower() or "static preview" in page.lower()


def test_embedded_data_cannot_close_the_script_tag():
    page = _page()
    blob = re.search(r'<script id="data" type="application/json">(.*?)</script>', page, re.S).group(1)
    assert "</script" not in blob
    data = json.loads(blob)
    assert data["audit"]["ok"] is True
    assert len(data["queue"]) == 10


def test_committed_preview_is_present_and_carries_the_signature_hash():
    # Audit timestamps differ per run, so the page is not byte-identical across builds.
    # Check that each published copy exists and carries the same Signature version hash as the generator.
    expected = bd.build_payload()["deals"]["DEAL-2026-001"]["version_hash"]
    for path in bd.OUTPUTS:
        assert path.exists(), f"{path} missing: run python3 src/build_dashboard.py"
        assert expected in path.read_text(encoding="utf-8"), f"{path} is stale: run python3 src/build_dashboard.py"


def test_amended_scenario_shows_reapproval_gate(tmp_path):
    from src import workbench_view as wv
    data = wv.build(tmp_path / "amended.db", "amended", REPO)
    sig = data["deals"]["DEAL-2026-001"]
    assert sig["status"] == "PENDING_REAPPROVAL"
    assert sig["approval_gate"]["financial_track"]["eligible_approvers"] == ["cfo.demo.01"]
    assert data["audit"]["ok"] is True
