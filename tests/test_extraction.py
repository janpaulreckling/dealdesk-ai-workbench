"""4F: extraction, verbatim-excerpt verification, live-provider configuration and no silent mock fallback."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from src.term_reconciliation import (
    ExcerptVerificationError,
    FieldRecord,
    LiveExtractor,
    LiveProviderError,
    MockExtractor,
    adapter_from_env,
    load_crm_rows,
    load_intake,
    verify_excerpts,
)

REPO = Path(__file__).resolve().parent.parent
SIG_TEXT = (REPO / "data" / "deal_documents" / "DEAL-2026-001_order_form.txt").read_text(encoding="utf-8")


def test_mock_extracts_signature_terms_with_verbatim_excerpts():
    recs = {(r.name, r.value): r for r in MockExtractor().extract("order.txt", SIG_TEXT)}
    assert ("term_months", "12") in recs
    assert ("list_value", "240000.00") in recs
    assert ("headline_discount_pct", "15.00") in recs
    assert ("paid_schedule", "10,12,0") in recs
    for rec in recs.values():
        assert rec.excerpt in SIG_TEXT.splitlines(), "excerpt must be a verbatim line of the document"


def test_fabricated_excerpt_is_rejected():
    fake = [FieldRecord("term_months", "99", "Term: 99 months", "order.txt")]
    with pytest.raises(ExcerptVerificationError):
        verify_excerpts(SIG_TEXT, fake)


def test_whitespace_differences_are_tolerated_but_words_are_not():
    ok = [FieldRecord("term_months", "12", "Term:   12   months", "order.txt")]
    assert verify_excerpts(SIG_TEXT, ok)
    wrong_word = [FieldRecord("term_months", "12", "Term: 12 monthz", "order.txt")]
    with pytest.raises(ExcerptVerificationError):
        verify_excerpts(SIG_TEXT, wrong_word)


def test_adapter_refuses_missing_key_or_model():
    with pytest.raises(LiveProviderError, match="LLM_API_KEY"):
        adapter_from_env({"LLM_PROVIDER": "anthropic", "LLM_MODEL": "m"})
    with pytest.raises(LiveProviderError, match="LLM_MODEL"):
        adapter_from_env({"LLM_PROVIDER": "anthropic", "LLM_API_KEY": "k"})
    with pytest.raises(LiveProviderError, match="LLM_PROVIDER"):
        adapter_from_env({"LLM_PROVIDER": "unknown", "LLM_MODEL": "m", "LLM_API_KEY": "k"})


class _FailingAdapter:
    provider = "test"

    def complete(self, system, user):
        raise LiveProviderError("simulated outage")


class _FabricatingAdapter:
    provider = "test"

    def complete(self, system, user):
        return '{"fields":[{"name":"term_months","value":"24","excerpt":"Term: 24 months"}]}'


class _GarbageAdapter:
    provider = "test"

    def complete(self, system, user):
        return "not json"


def test_live_outage_aborts_and_never_falls_back_to_mock(workspace):
    crm = load_crm_rows(workspace / "data" / "crm_accounts.csv")
    with pytest.raises(LiveProviderError, match="simulated outage"):
        load_intake("DEAL-2026-001", workspace / "data", crm["DEAL-2026-001"], LiveExtractor(_FailingAdapter()))


def test_live_fabricated_excerpt_is_rejected(workspace):
    crm = load_crm_rows(workspace / "data" / "crm_accounts.csv")
    with pytest.raises(ExcerptVerificationError):
        load_intake("DEAL-2026-001", workspace / "data", crm["DEAL-2026-001"], LiveExtractor(_FabricatingAdapter()))


def test_live_non_conforming_output_is_rejected(workspace):
    crm = load_crm_rows(workspace / "data" / "crm_accounts.csv")
    with pytest.raises(LiveProviderError, match="non-conforming"):
        load_intake("DEAL-2026-001", workspace / "data", crm["DEAL-2026-001"], LiveExtractor(_GarbageAdapter()))


def test_live_mode_without_configuration_exits_2_and_does_not_run_mock():
    env = {k: v for k, v in os.environ.items() if not k.startswith("LLM_")}
    proc = subprocess.run(
        [sys.executable, str(REPO / "src" / "run_demo_flow.py"), "--live"],
        capture_output=True, text=True, env=env, timeout=120,
    )
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "no fallback" in proc.stderr


class _WrongValueAdapter:
    """Excerpt is verbatim, but the claimed value does not match what the excerpt says."""

    provider = "test"

    def complete(self, system, user):
        return '{"fields":[{"name":"term_months","value":"24","excerpt":"Term: 12 months"}]}'


def test_live_value_must_match_its_excerpt(workspace):
    crm = load_crm_rows(workspace / "data" / "crm_accounts.csv")
    with pytest.raises(ExcerptVerificationError, match="does not match its excerpt"):
        load_intake("DEAL-2026-001", workspace / "data", crm["DEAL-2026-001"], LiveExtractor(_WrongValueAdapter()))


def test_live_list_value_with_thousands_separator_is_accepted(workspace):
    class _Adapter:
        provider = "test"

        def complete(self, system, user):
            return ('{"fields":[{"name":"list_value","value":"240,000.00",'
                    '"excerpt":"List Value: USD 240,000.00"}]}')

    recs = LiveExtractor(_Adapter()).extract("order.txt", SIG_TEXT)
    assert recs[0].value == "240,000.00"


def test_amendment_with_different_headline_is_blocked(workspace):
    # Every record is compared with the CRM, not only the first one.
    (workspace / "data" / "deal_documents" / "DEAL-2026-001_amendment_99.txt").write_text(
        "Order Form Reference: DEAL-2026-001\nHeadline Discount: 20.00%\n"
        "Paid Schedule:\nMonths 1-12: 100% of monthly fee\n",
        encoding="utf-8",
    )
    crm = load_crm_rows(workspace / "data" / "crm_accounts.csv")
    intake = load_intake("DEAL-2026-001", workspace / "data", crm["DEAL-2026-001"], MockExtractor(),
                         ["DEAL-2026-001_amendment_99.txt"])
    assert intake.status == "BLOCKED_RECONCILIATION"
    assert any("headline discount in" in m and "20.00" in m for m in intake.mismatches)


def test_partner_agreement_without_crm_partner_is_reported(workspace):
    # DEAL-2026-002 has no partner_id in the CRM. Adding an agreement must not be silently ignored.
    src = workspace / "data" / "deal_documents" / "DEAL-2026-003_partner_agreement.txt"
    (workspace / "data" / "deal_documents" / "DEAL-2026-002_partner_agreement.txt").write_text(
        src.read_text(encoding="utf-8").replace("DEAL-2026-003", "DEAL-2026-002"), encoding="utf-8")
    crm = load_crm_rows(workspace / "data" / "crm_accounts.csv")
    intake = load_intake("DEAL-2026-002", workspace / "data", crm["DEAL-2026-002"], MockExtractor())
    assert intake.status == "BLOCKED_RECONCILIATION"
    assert any("no partner_id" in m for m in intake.mismatches)


def test_xai_adapter_is_selected_and_parses_openai_style_reply(monkeypatch):
    import io
    import json as _json
    from src import term_reconciliation as tr

    adapter = adapter_from_env({"LLM_PROVIDER": "xai", "LLM_MODEL": "grok-test", "LLM_API_KEY": "k"})
    assert isinstance(adapter, tr.XAIAdapter)

    seen = {}

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["auth"] = req.get_header("Authorization")
        seen["body"] = _json.loads(req.data.decode("utf-8"))
        reply = {"choices": [{"message": {"content": '{"fields": []}'}}]}
        return _Resp(_json.dumps(reply).encode("utf-8"))

    monkeypatch.setattr(tr.urllib.request, "urlopen", fake_urlopen)
    assert adapter.complete("sys", "doc") == '{"fields": []}'
    assert seen["url"] == "https://api.x.ai/v1/chat/completions"
    assert seen["auth"] == "Bearer k"
    assert seen["body"]["model"] == "grok-test"
    assert seen["body"]["messages"][0] == {"role": "system", "content": "sys"}


def test_gemini_adapter_uses_gemini_key_and_endpoint(monkeypatch):
    import io
    import json as _json
    from src import term_reconciliation as tr

    adapter = adapter_from_env({"LLM_PROVIDER": "gemini", "LLM_MODEL": "gemini-test",
                                "GEMINI_API_KEY": "g-key"})
    assert isinstance(adapter, tr.GeminiAdapter)
    seen = {}

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["auth"] = req.get_header("Authorization")
        reply = {"choices": [{"message": {"content": '{"fields": []}'}}]}
        return _Resp(_json.dumps(reply).encode("utf-8"))

    monkeypatch.setattr(tr.urllib.request, "urlopen", fake_urlopen)
    assert adapter.complete("sys", "doc") == '{"fields": []}'
    assert seen["url"].startswith("https://generativelanguage.googleapis.com/v1beta/openai/")
    assert seen["auth"] == "Bearer g-key"


class _ProseAdapter:
    provider = "prose-test"

    def __init__(self, reply):
        self.reply = reply

    def complete(self, system, user):
        return self.reply


def test_prose_assisted_accepts_verified_prose_and_keeps_line_fields():
    from src.term_reconciliation import ProseAssistedExtractor
    text = "Headline Discount: 15.00%\nThe first two months are free of charge.\n"
    reply = '{"fields":[{"value":"first:2","excerpt":"The first two months are free of charge."}]}'
    recs = ProseAssistedExtractor(_ProseAdapter(reply)).extract("order.txt", text)
    got = {(r.name, r.value) for r in recs}
    assert ("headline_discount_pct", "15.00") in got
    assert ("free_months_prose", "first:2") in got


def test_prose_assisted_rejects_schedule_line_claimed_as_prose():
    from src.term_reconciliation import ProseAssistedExtractor
    text = "Months 10-12: 0% of monthly fee (complimentary, inside the Term)\n"
    reply = ('{"fields":[{"value":"last:3","excerpt":'
             '"Months 10-12: 0% of monthly fee (complimentary, inside the Term)"}]}')
    with pytest.raises(ExcerptVerificationError):
        ProseAssistedExtractor(_ProseAdapter(reply)).extract("order.txt", text)


def test_prose_assisted_without_claims_equals_deterministic_rules():
    from src.term_reconciliation import ProseAssistedExtractor
    mock = MockExtractor().extract("order.txt", SIG_TEXT)
    live = ProseAssistedExtractor(_ProseAdapter('{"fields":[]}')).extract("order.txt", SIG_TEXT)
    assert [(r.name, r.value) for r in live] == [(r.name, r.value) for r in mock]
