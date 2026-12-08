"""4F acceptance: the full Signature demo runs green in mock mode, in an isolated workspace."""

import json

from src import run_demo_flow


def test_mock_demo_flow_passes_all_checks(workspace):
    code = run_demo_flow.run("mock", root=workspace)
    assert code == 0
    summary = json.loads((workspace / "output" / "demo_summary_mock.json").read_text(encoding="utf-8"))
    assert summary["passed"] is True
    assert all(c["ok"] for c in summary["checks"])
    assert summary["signature_layers"]["D_effective_discount_pct"] == "36.25"
    assert summary["checkpoint"]["event_count"] == summary["audit_events"]


def test_mock_demo_exports_audit_artifacts(workspace):
    run_demo_flow.run("mock", root=workspace)
    lines = (workspace / "output" / "audit_mock.jsonl").read_text(encoding="utf-8").splitlines()
    types = [json.loads(line)["event_type"] for line in lines]
    assert "MATERIAL_TERM_CHANGED" in types
    assert "CRM_SYNC_RETRY" in types
    assert (workspace / "output" / "audit_checkpoint_mock.json").exists()
