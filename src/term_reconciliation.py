"""Document term extraction, verbatim-excerpt verification and CRM reconciliation.

Modes:
  * MockExtractor  — deterministic regex rules over the synthetic documents (--mock).
  * LiveExtractor  — sends document text to a configured LLM provider adapter (--live).
    Errors raise LiveProviderError. There is NO fallback to the mock extractor.

Every extracted value must carry an excerpt that appears verbatim (after whitespace
normalization) in the source document. Otherwise the extraction is rejected.

CLI (single deal, for inspection):
    python3 src/term_reconciliation.py --mock DEAL-2026-001
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.concession_engine import PAYMENT_TERMS, DealTerms, InvalidTermsError, to_decimal  # noqa: E402

ALLOWED_FIELDS = (
    "deal_reference",
    "term_months",
    "list_value",
    "headline_discount_pct",
    "paid_schedule",  # value: "start,end,pct"
    "partner_commission_pct",
    "legal_clause",
    "free_months_prose",  # value: "first:N" | "last:N" | "unspecified:N"
    "payment_terms",  # value: "Net-30" | "Net-45" | "Net-60" | "Net-90"
    "sla_tier",  # value: "standard" | "custom_sla"
    "implementation_fee_list",  # value: decimal string, no thousands separators
    "implementation_fee_waived",  # value: "yes" (or "no": recorded, no effect)
)


class ExtractionError(RuntimeError):
    """Base class: the document could not be processed. Never silently ignored."""


class ExcerptVerificationError(ExtractionError):
    """An extracted value's excerpt is not present verbatim in the source document."""


class LiveProviderError(ExtractionError):
    """Live LLM provider is misconfigured, unreachable or returned unusable output."""


@dataclass(frozen=True)
class FieldRecord:
    name: str
    value: str
    excerpt: str
    source: str


def normalize_ws(text: str) -> str:
    return " ".join(text.split())


def verify_excerpts(text: str, records: Sequence[FieldRecord]) -> List[FieldRecord]:
    """Reject any record whose excerpt is not a verbatim substring of the document."""
    haystack = normalize_ws(text)
    for rec in records:
        if not rec.excerpt or normalize_ws(rec.excerpt) not in haystack:
            raise ExcerptVerificationError(
                f"excerpt for '{rec.name}' in {rec.source} is not verbatim in the document: {rec.excerpt!r}"
            )
    return list(records)


# --------------------------------------------------------------------------- mock

_MOCK_RULES = [
    ("deal_reference", re.compile(r"^(?:Order Form Reference|Deal Reference): (DEAL-\d{4}-\d{3})$")),
    ("term_months", re.compile(r"^Term: (\d+) months$")),
    ("list_value", re.compile(r"^List Value: USD ([\d,]+\.\d{2})$")),
    ("headline_discount_pct", re.compile(r"^Headline Discount: (\d+\.\d{2})%$")),
    ("paid_schedule", re.compile(r"^Months? (\d+)(?:-(\d+))?: (\d+(?:\.\d+)?)% of monthly fee(?: \([^)]*\))?")),
    ("partner_commission_pct", re.compile(r"^Partner Commission: (\d+\.\d{2})% of Realized Net Revenue$")),
    ("legal_clause", re.compile(r"^Legal Clause: (.+)$")),
    ("payment_terms", re.compile(r"^Payment Terms: (Net-\d+)$")),
    ("sla_tier", re.compile(r"^Support SLA: (standard|custom_sla)$")),
    ("implementation_fee_list", re.compile(r"^Implementation Fee: USD ([\d,]+\.\d{2})$")),
    ("implementation_fee_waived", re.compile(r"^Implementation Fee Waived: (yes|no)$")),
]

# Number words one..twelve or digits.
_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
}
_N = r"(\d+|" + "|".join(_NUMBER_WORDS) + r")"
_FREE = r"(?:free|at no charge|waived|complimentary|no[- ]charge)"


def _num(token: str) -> int:
    token = token.lower()
    return int(token) if token.isdigit() else _NUMBER_WORDS[token]


# Prose rules: re.search over a line (not anchored). Each returns (field, value) or None; the verbatim
# matched text is the excerpt. Order matters only for readability: identical (field, value) pairs on one
# line are de-duplicated.
_PROSE_RULES = [
    (re.compile(rf"\b(first|last)\s+{_N}\s+months?\b[^.;]{{0,80}}?\b{_FREE}\b", re.I),
     lambda m: ("free_months_prose", f"{m.group(1).lower()}:{_num(m.group(2))}")),
    (re.compile(rf"\bwaives?\s+(?:all\s+)?(?:fees|charges)\s+for\s+the\s+(first|last)\s+{_N}\s+months?\b", re.I),
     lambda m: ("free_months_prose", f"{m.group(1).lower()}:{_num(m.group(2))}")),
    (re.compile(rf"\b{_N}\s+(?:complimentary|free|no[- ]charge)\s+months?\b", re.I),
     lambda m: ("free_months_prose", f"unspecified:{_num(m.group(1))}")),
    (re.compile(r"\b(\d+)[- ]day\s+(?:free|complimentary)\s+period\b", re.I),
     lambda m: ("free_months_prose", f"unspecified:{int(m.group(1)) // 30}") if int(m.group(1)) % 30 == 0 and int(m.group(1)) > 0 else None),
    (re.compile(r"\bpayable\s+within\s+(30|45|60|90)\s+days\b", re.I),
     lambda m: ("payment_terms", f"Net-{m.group(1)}")),
    (re.compile(r"\bcustom\s+service\s+level\s+agreement\b", re.I),
     lambda m: ("sla_tier", "custom_sla")),
    (re.compile(r"\b(?:implementation|onboarding)\s+fee\s+(?:is\s+|are\s+)?waived\b(?!\s*:)", re.I),
     lambda m: ("implementation_fee_waived", "yes")),
]


def parse_all(raw: str) -> List[Tuple[str, str, str]]:
    """All deterministic matches on one line as (field, normalized value, verbatim excerpt).

    Anchored rules use the whole stripped line as excerpt; prose rules use the matched text.
    'Legal Clause: none' is returned as ('legal_clause', 'none', line); callers decide how to treat it.
    """
    line = raw.strip()
    out: List[Tuple[str, str, str]] = []
    anchored = _match_anchored(line)
    if anchored:
        out.append(anchored)
    seen = {(n, v) for n, v, _ in out}
    for pattern, fn in _PROSE_RULES:
        m = pattern.search(line)
        if not m:
            continue
        res = fn(m)
        if res is None or res in seen:
            continue
        seen.add(res)
        out.append((res[0], res[1], m.group(0)))
    return out


def _match_anchored(line: str) -> Optional[Tuple[str, str, str]]:
    """Anchored rule on one stripped line: (field, normalized value, verbatim excerpt) or None.

    The excerpt is the span the rule matched, not the whole line, so text appended to a record's line
    (e.g. "Months 1-12: 100% of monthly fee. The supplier will credit back ...") stays outside every
    excerpt and is caught by the unparsed-concession guard. Legal clauses are the exception: their
    pattern captures to end of line by design, so the whole line is the clause.
    """
    for name, pattern in _MOCK_RULES:
        m = pattern.match(line)
        if not m:
            continue
        if name == "paid_schedule":
            value = f"{m.group(1)},{m.group(2) or m.group(1)},{m.group(3)}"
        elif name == "legal_clause":
            return name, m.group(1).strip(), line
        elif name in ("list_value", "implementation_fee_list"):
            value = m.group(1).replace(",", "")
        else:
            value = m.group(1)
        return name, value, m.group(0)
    return None


def parse_line(raw: str) -> Optional[Tuple[str, str]]:
    """Apply the deterministic rules to one line. Returns (field, normalized value) or None.

    'Legal Clause: none' returns ('legal_clause', 'none'); callers decide how to treat it.
    """
    found = _match_anchored(raw.strip())
    return (found[0], found[1]) if found else None


class MockExtractor:
    name = "mock"

    def extract(self, source: str, text: str) -> List[FieldRecord]:
        records: List[FieldRecord] = []
        for raw in text.splitlines():
            for name, value, excerpt in parse_all(raw):
                if name == "legal_clause" and value.lower() == "none":
                    continue
                records.append(FieldRecord(name, value, excerpt, source))
        return verify_excerpts(text, records)


# --------------------------------------------------------------------------- live

class ProviderAdapter:
    """Interface for an LLM provider. complete() returns the model's raw text."""

    provider = "abstract"

    def complete(self, system: str, user: str) -> str:  # pragma: no cover - interface
        raise NotImplementedError


class AnthropicAdapter(ProviderAdapter):
    provider = "anthropic"
    endpoint = "https://api.anthropic.com/v1/messages"

    def __init__(self, model: str, api_key: str, timeout: float = 60.0):
        if not model:
            raise LiveProviderError("LLM_MODEL is not set")
        if not api_key:
            raise LiveProviderError("LLM_API_KEY is not set")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout

    def complete(self, system: str, user: str) -> str:
        body = json.dumps({
            "model": self.model,
            "max_tokens": 2048,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }).encode("utf-8")
        req = urllib.request.Request(
            self.endpoint,
            data=body,
            method="POST",
            headers={
                "content-type": "application/json",
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise LiveProviderError(f"anthropic request failed: {exc}") from exc
        try:
            return payload["content"][0]["text"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LiveProviderError("anthropic response has no text content") from exc


class XAIAdapter(ProviderAdapter):
    """xAI Grok via its OpenAI-compatible chat completions endpoint."""

    provider = "xai"
    endpoint = "https://api.x.ai/v1/chat/completions"

    def __init__(self, model: str, api_key: str, timeout: float = 60.0):
        if not model:
            raise LiveProviderError("LLM_MODEL is not set")
        if not api_key:
            raise LiveProviderError("LLM_API_KEY is not set")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout

    def complete(self, system: str, user: str) -> str:
        body = json.dumps({
            "model": self.model,
            "max_tokens": 2048,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }).encode("utf-8")
        req = urllib.request.Request(
            self.endpoint,
            data=body,
            method="POST",
            headers={
                "content-type": "application/json",
                "authorization": f"Bearer {self.api_key}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise LiveProviderError(f"{self.provider} request failed: {exc}") from exc
        try:
            return payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LiveProviderError(f"{self.provider} response has no text content") from exc


class GeminiAdapter(XAIAdapter):
    """Google Gemini via its OpenAI-compatible endpoint (same request/response shape as xAI)."""

    provider = "gemini"
    endpoint = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"


PROVIDERS = {"anthropic": AnthropicAdapter, "xai": XAIAdapter, "gemini": GeminiAdapter}

SYSTEM_PROMPT = (
    "You extract commercial terms from a contract document. Reply with JSON only: "
    '{"fields":[{"name":..., "value":..., "excerpt":...}]}. '
    f"Allowed names: {', '.join(ALLOWED_FIELDS)}. "
    "excerpt must be copied character-for-character from the document. "
    "paid_schedule value is 'start,end,pct' (1-based months, pct = percent of monthly fee). "
    "Free months stated in prose (e.g. 'first two months free', 'waives all fees for the last two months', "
    "'three complimentary months', '90-day free period') must be reported as free_months_prose with value "
    "'first:N', 'last:N' or 'unspecified:N' (N = number of months, digits). "
    "payment_terms value is Net-30/Net-45/Net-60/Net-90; sla_tier value is standard or custom_sla; "
    "implementation_fee_list is a decimal without thousands separators; implementation_fee_waived value is 'yes'. "
    "headline_discount_pct value is the number only with two decimals and no % sign (e.g. 15.00). "
    "list_value value is the number only with two decimals and no currency or thousands separators (e.g. 240000.00). "
    "Report each document line as its own field entry. Never merge two lines into one excerpt; "
    "an excerpt is exactly one line copied character-for-character, and the value must appear inside that excerpt. "
    "Schedule lines such as 'Months 10-12: 0% of monthly fee' are paid_schedule entries only; never report them as free_months_prose. "
    "free_months_prose is only for free-month sentences in running prose."
)


def adapter_from_env(env: Optional[Dict[str, str]] = None) -> ProviderAdapter:
    env = dict(os.environ if env is None else env)
    provider = env.get("LLM_PROVIDER", "").strip().lower()
    if provider not in PROVIDERS:
        raise LiveProviderError(f"LLM_PROVIDER must be one of {sorted(PROVIDERS)}, got {provider!r}")
    timeout = float(env.get("LLM_TIMEOUT_SECONDS") or 60)
    api_key = env.get("LLM_API_KEY", "").strip()
    if not api_key and provider == "gemini":
        api_key = env.get("GEMINI_API_KEY", "").strip()
    return PROVIDERS[provider](model=env.get("LLM_MODEL", "").strip(),
                               api_key=api_key,
                               timeout=timeout)


class LiveExtractor:
    name = "live"

    def __init__(self, adapter: ProviderAdapter):
        self.adapter = adapter

    def extract(self, source: str, text: str) -> List[FieldRecord]:
        raw = self.adapter.complete(SYSTEM_PROMPT, f"Document ({source}):\n{text}")
        try:
            data = json.loads(raw)
            items = data["fields"]
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise LiveProviderError(f"provider returned non-conforming JSON for {source}") from exc
        records: List[FieldRecord] = []
        for item in items:
            name = item.get("name")
            if name not in ALLOWED_FIELDS:
                raise LiveProviderError(f"provider returned unknown field {name!r}")
            value = str(item.get("value", "")).strip()
            excerpt = str(item.get("excerpt", ""))
            if name == "legal_clause" and value.lower() == "none":
                continue  # "none" is not a clause; mirrors the mock rule
            records.append(FieldRecord(name, value, excerpt, source))
        records = verify_excerpts(text, records)
        for rec in records:
            _check_value_against_excerpt(rec)
        return records


PROSE_PROMPT = (
    "You find free-month sentences in contract prose. Reply with JSON only: "
    '{"fields":[{"value":..., "excerpt":...}]}. '
    "Only sentences of running prose that state free or complimentary months, for example "
    "'The first two months are free' or 'Fees are waived for the last three months'. "
    "value is 'first:N', 'last:N' or 'unspecified:N' with N as digits. "
    "excerpt is one complete sentence copied character-for-character from the document. "
    "Never use table or schedule lines such as 'Months 10-12: 0% of monthly fee'. "
    'If there is no such sentence, reply {"fields":[]}.'
)


class ProseAssistedExtractor:
    """Deterministic rules read every line-format field; the LLM is asked only about free-month prose.

    Every LLM claim must pass the same checks as the deterministic rules (verbatim excerpt, and the
    value must be what the deterministic prose rules read from that excerpt). A failing claim aborts;
    there is no fallback. Claims already found by the rules are not added twice.
    """

    name = "prose-assisted"

    def __init__(self, adapter: ProviderAdapter):
        self.adapter = adapter

    def extract(self, source: str, text: str) -> List[FieldRecord]:
        base = MockExtractor().extract(source, text)
        raw = self.adapter.complete(PROSE_PROMPT, f"Document ({source}):\n{text}")
        try:
            items = json.loads(raw)["fields"]
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise LiveProviderError(f"provider returned non-conforming JSON for {source}") from exc
        known = {(r.name, r.value) for r in base}
        candidates: List[FieldRecord] = []
        for item in items:
            value = str(item.get("value", "")).strip()
            excerpt = str(item.get("excerpt", ""))
            if (("free_months_prose", value)) in known or any(c.value == value and c.excerpt == excerpt for c in candidates):
                continue
            candidates.append(FieldRecord("free_months_prose", value, excerpt, source))
        candidates = verify_excerpts(text, candidates)
        for rec in candidates:
            _check_value_against_excerpt(rec)
        return base + candidates


def _check_value_against_excerpt(rec: FieldRecord) -> None:
    """The claimed value must be exactly what the excerpt says under the deterministic rules."""
    claimed = rec.value.replace(",", "") if rec.name in ("list_value", "implementation_fee_list") else rec.value
    if not any(n == rec.name and v == claimed for n, v, _ in parse_all(rec.excerpt)):
        raise ExcerptVerificationError(
            f"value {rec.value!r} for '{rec.name}' in {rec.source} does not match its excerpt {rec.excerpt!r}"
        )


# --------------------------------------------------------------------------- intake

@dataclass
class Intake:
    deal_id: str
    crm: Dict[str, str]
    documents: List[Dict[str, str]]  # [{"name", "sha256"}]
    records: List[FieldRecord]
    missing: List[str] = field(default_factory=list)
    mismatches: List[str] = field(default_factory=list)
    terms: Optional[DealTerms] = None
    legal_clauses: Tuple[str, ...] = ()
    notes: List[str] = field(default_factory=list)  # assumptions and defaults applied (never blocking)
    clarifications: List[str] = field(default_factory=list)  # e.g. missing or unsupported payment terms

    @property
    def status(self) -> str:
        if self.missing:
            return "BLOCKED_MISSING_DATA"
        if self.mismatches:
            return "BLOCKED_RECONCILIATION"
        if self.clarifications:
            return "NEEDS_CLARIFICATION"
        return "OK"


def load_crm_rows(path: Path) -> Dict[str, Dict[str, str]]:
    with Path(path).open(newline="", encoding="utf-8") as fh:
        return {row["deal_id"]: row for row in csv.DictReader(fh)}


def document_paths(deal_id: str, data_dir: Path, crm: Dict[str, str], amendments: Sequence[str]) -> List[Path]:
    docs = data_dir / "deal_documents"
    paths = [docs / f"{deal_id}_order_form.txt"]
    agreement = docs / f"{deal_id}_partner_agreement.txt"
    # Load the agreement whenever it exists or the CRM names a partner. If it exists but the CRM has
    # no partner_id, the mismatch check below reports it.
    if crm.get("partner_id", "").strip() or agreement.exists():
        paths.append(agreement)
    paths.extend(docs / name for name in amendments)
    return paths


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sched_months(records: Sequence[FieldRecord]) -> List[Tuple[int, int, Decimal]]:
    out = []
    for r in records:
        start, end, pct = r.value.split(",")
        out.append((int(start), int(end), to_decimal(pct) / Decimal(100)))
    return out


_CONCESSION_WORDS = re.compile(
    r"\b(?:free|complimentary|no[- ]charge|waive\w*|defer\w*|credit\w*|rebate\w*|discount\w*)\b", re.I)
# Name/label lines: a keyword inside a company name ("... Free Months Inc") is not contract language.
# Prose rules still run on these lines, so a real concession hidden there is still extracted.
_LABEL_LINE = re.compile(r"^(?:Customer|Product|Partner|Agreement Reference|Amendment Reference):", re.I)


def _policy_from_repo() -> dict:
    path = REPO_ROOT / "config" / "commercial_rules.json"
    return json.loads(path.read_text(encoding="utf-8"))["prototype_default_policy"]


def _excerpt_spans(line: str, excerpts: Sequence[str]) -> List[Tuple[int, int]]:
    spans: List[Tuple[int, int]] = []
    for ex in excerpts:
        start = line.find(ex)
        while start != -1:
            spans.append((start, start + len(ex)))
            start = line.find(ex, start + 1)
    return spans


def unparsed_concession_lines(source: str, text: str, records: Sequence[FieldRecord]) -> List[str]:
    """Non-empty lines with concession language that no extracted record covers (any extractor).

    A concession word counts as covered only when it sits inside a matched excerpt span of the line.
    Otherwise a sentence appended to a record's line (e.g. "Months 1-12: 100% ... . The supplier will
    credit back the first quarter.") would be waved through because the record's excerpt matches the line.
    """
    # A legal clause whose text carries commercial concession language ("none. The supplier waives ...")
    # does not cover that language: it is not priced and must not pass as a clause.
    excerpts = [normalize_ws(r.excerpt) for r in records
                if r.source == source and r.excerpt
                and not (r.name == "legal_clause" and _CONCESSION_WORDS.search(r.value))]
    out: List[str] = []
    for raw in text.splitlines():
        line = normalize_ws(raw)
        if not line or not _CONCESSION_WORDS.search(line):
            continue
        if _LABEL_LINE.match(line):
            continue
        spans = _excerpt_spans(line, excerpts)
        if all(any(s <= m.start() and m.end() <= e for s, e in spans)
               for m in _CONCESSION_WORDS.finditer(line)):
            continue
        out.append(line)
    return out


def _free_positions(spec: str, term_months: int) -> List[int]:
    """0-based month indexes for a 'first:N' / 'last:N' / 'unspecified:N' value (unspecified = trailing)."""
    kind, n = spec.split(":")
    n = min(int(n), term_months)
    return list(range(n)) if kind == "first" else list(range(term_months - n, term_months))


def load_intake(deal_id: str, data_dir: Path, crm: Dict[str, str], extractor,
                amendments: Sequence[str] = (), policy: Optional[Dict] = None) -> Intake:
    """Extract, verify and reconcile all documents for one deal against its CRM row.

    `policy` supplies the prototype defaults (payment terms, SLA); None loads config/commercial_rules.json.
    """
    policy = policy if policy is not None else _policy_from_repo()
    data_dir = Path(data_dir)
    paths = document_paths(deal_id, data_dir, crm, amendments)
    docs_meta: List[Dict[str, str]] = []
    records: List[FieldRecord] = []
    texts: Dict[str, str] = {}
    for path in paths:
        if not path.exists():
            # Recorded as missing below, not silently skipped.
            records.append(FieldRecord("_document_missing", path.name, path.name, path.name))
            continue
        text = path.read_text(encoding="utf-8")
        texts[path.name] = text
        docs_meta.append({"name": path.name, "sha256": _sha256_file(path)})
        records.extend(extractor.extract(path.name, text))

    intake = Intake(deal_id=deal_id, crm=dict(crm), documents=docs_meta, records=records)

    missing_docs = [r.value for r in records if r.name == "_document_missing"]
    intake.missing.extend(f"document not found: {n}" for n in missing_docs)
    intake.records = [r for r in records if r.name != "_document_missing"]

    # Unparsed-concession guard: free/waive/credit/... language that no record covers blocks the deal.
    for name, text in texts.items():
        for line in unparsed_concession_lines(name, text, intake.records):
            intake.mismatches.append(f"unrecognized concession language in {name}: '{line}'")

    def by(name: str, source_filter=None) -> List[FieldRecord]:
        return [r for r in intake.records if r.name == name and (source_filter is None or source_filter(r))]

    # Document must reference this deal
    for r in by("deal_reference"):
        if r.value != deal_id:
            intake.mismatches.append(f"{r.source} references {r.value}, expected {deal_id}")

    # Term and list value: document is evidence, CRM must agree
    terms_recs = by("term_months")
    list_recs = by("list_value")
    headline_recs = by("headline_discount_pct")
    if not terms_recs:
        intake.missing.append("term_months (order form)")
    if not list_recs:
        intake.missing.append("list_value (order form)")
    if not headline_recs:
        intake.missing.append("headline_discount_pct (order form)")
    if not crm.get("term_months", "").strip():
        intake.missing.append("term_months (CRM)")
    if not crm.get("list_value_usd", "").strip():
        intake.missing.append("list_value_usd (CRM)")
    if not crm.get("headline_discount_pct", "").strip():
        intake.missing.append("headline_discount_pct (CRM)")
    if not crm.get("direct_delivery_cost_usd", "").strip():
        intake.missing.append("direct_delivery_cost_usd (CRM)")

    # Every record (order form AND amendments) must agree with the CRM, not just the first one.
    if crm.get("term_months", "").strip():
        for r in terms_recs:
            if int(r.value) != int(crm["term_months"]):
                intake.mismatches.append(f"term in {r.source}: {r.value} vs CRM {crm['term_months']}")
    if crm.get("list_value_usd", "").strip():
        for r in list_recs:
            if to_decimal(r.value) != to_decimal(crm["list_value_usd"]):
                intake.mismatches.append(f"list value in {r.source}: {r.value} vs CRM {crm['list_value_usd']}")
    if crm.get("headline_discount_pct", "").strip():
        for r in headline_recs:
            if to_decimal(r.value) != to_decimal(crm["headline_discount_pct"]):
                intake.mismatches.append(
                    f"headline discount in {r.source}: {r.value}% vs CRM {crm['headline_discount_pct']}%"
                )

    # Paid schedule: latest amendment with a schedule replaces the order-form schedule in full
    sched_source = None
    for name in amendments:
        recs = by("paid_schedule", lambda r, n=name: r.source == n)
        if recs:
            sched_source = recs
    if sched_source is None:
        sched_source = by("paid_schedule", lambda r: r.source == f"{deal_id}_order_form.txt")

    term_months = int(terms_recs[0].value) if terms_recs else None
    fractions: Optional[List[Decimal]] = None
    if not sched_source:
        intake.missing.append("paid_schedule (order form)")
    elif term_months:
        coverage = [0] * term_months
        fractions = [Decimal(0)] * term_months
        ok = True
        for start, end, frac in _sched_months(sched_source):
            if not (1 <= start <= end <= term_months):
                intake.mismatches.append(f"paid schedule {start}-{end} outside term of {term_months} months")
                ok = False
                break
            for m in range(start, end + 1):
                coverage[m - 1] += 1
                fractions[m - 1] = frac
        if ok and any(c != 1 for c in coverage):
            intake.missing.append("paid_schedule does not cover each month exactly once")
            fractions = None

    # A schedule line that charges anything but 0% must not describe a concession in its parenthetical
    # (e.g. "100% ... (complimentary)"): the two contradict each other.
    for r in by("paid_schedule"):
        start, end, pct = r.value.split(",")
        if to_decimal(pct) != 0 and _CONCESSION_WORDS.search(r.excerpt):
            intake.mismatches.append(
                f"{r.source}: schedule charges {pct}% for months {start}-{end} but describes a concession: '{r.excerpt}'")

    # Free months stated in prose: reconcile per document against that document's own schedule.
    prose_by_doc: Dict[str, List[str]] = {}
    for r in by("free_months_prose"):
        prose_by_doc.setdefault(r.source, []).append(r.value)
    for doc, specs in prose_by_doc.items():
        if doc.endswith("_partner_agreement.txt"):
            # A partner agreement governs partner terms only. Customer free months there are never applied
            # to the order-form schedule; they block until the order form carries them.
            intake.mismatches.append(
                f"customer free months stated in partner agreement {doc} ({', '.join(specs)}) "
                "are not on the order form schedule")
            continue
        prose_n = sum(int(v.split(":")[1]) for v in specs)
        doc_sched = by("paid_schedule", lambda r, d=doc: r.source == d)
        if doc_sched:
            sched_free = sum(e - s_ + 1 for s_, e, f in _sched_months(doc_sched) if f == 0)
            if sched_free == prose_n:
                continue
            # Strict: a schedule and prose that disagree block the deal until clarified (never waved through).
            intake.mismatches.append(
                f"free months in {doc}: prose says {prose_n}, schedule shows {sched_free}")
            continue
        else:
            note = (f"{doc}: prose grants {prose_n} free month(s) ({', '.join(specs)}) and the document has no "
                    "schedule; positions taken from the prose, trailing months assumed when unspecified")
        if term_months:
            if fractions is None and not sched_source:
                fractions = [Decimal(1)] * term_months
                if "paid_schedule (order form)" in intake.missing:
                    intake.missing.remove("paid_schedule (order form)")
            if fractions is not None:
                for spec in specs:
                    for i in _free_positions(spec, term_months):
                        fractions[i] = Decimal(0)
                intake.notes.append(note)

    # Optional commercial terms with prototype defaults (the CRM has no columns for them).
    def single(name: str, default: str, label: str) -> str:
        recs = by(name)
        values = sorted({r.value for r in recs})
        if len(values) > 1:
            intake.mismatches.append(f"{label} conflicts between documents: {', '.join(values)}")
            return default
        if values:
            return values[0]
        intake.notes.append(f"{label} not stated in documents: {default} (prototype default) applied")
        return default

    # Payment terms have no default. Missing or unsupported terms are a clarification, never Net-30.
    # Partner agreements state the partner payout term ("after customer cash receipt"), never the customer's term.
    partner_pt = by("payment_terms", lambda r: r.source.endswith("_partner_agreement.txt"))
    if partner_pt:
        intake.notes.append("partner agreement payment terms are partner payouts and are not used as customer terms")
    pt_recs = [r for r in by("payment_terms") if not r.source.endswith("_partner_agreement.txt")]
    amended_pt = [n for n in amendments if any(r.source == n for r in pt_recs)]
    if amended_pt:
        # A payment-terms amendment replaces the order-form value (latest such amendment wins), as for the schedule.
        pt_values = sorted({r.value for r in pt_recs if r.source == amended_pt[-1]})
        intake.notes.append(f"payment_terms taken from amendment {amended_pt[-1]} (replaces order form value)")
    else:
        pt_values = sorted({r.value for r in pt_recs})
    payment_terms: Optional[str] = None
    if len(pt_values) > 1:
        intake.mismatches.append(f"payment_terms conflicts between documents: {', '.join(pt_values)}")
    elif not pt_values:
        intake.clarifications.append("payment_terms not stated in any document (no default applied)")
    elif pt_values[0] not in PAYMENT_TERMS:
        intake.clarifications.append(
            f"payment_terms '{pt_values[0]}' is not supported (supported: {', '.join(PAYMENT_TERMS)})")
    else:
        payment_terms = pt_values[0]
    sla_tier = single("sla_tier", policy["default_sla_tier"], "sla_tier")
    fee_recs = by("implementation_fee_list")
    fee_values = sorted({r.value for r in fee_recs})
    if len(fee_values) > 1:
        intake.mismatches.append(f"implementation_fee_list conflicts between documents: {', '.join(fee_values)}")
    onboarding_fee = to_decimal(fee_values[0]) if fee_values else Decimal(0)
    if not fee_values:
        intake.notes.append("implementation_fee_list not stated in documents: 0 (prototype default) applied")
    waived = any(r.value == "yes" for r in by("implementation_fee_waived"))
    if waived and not fee_values:
        intake.notes.append("implementation fee waived but no list fee stated: waiver has no monetary effect")

    # Partner commission
    commission_recs = by("partner_commission_pct")
    partner_id = crm.get("partner_id", "").strip()
    commission = Decimal(0)
    # Every document must state the same commission; a conflicting amendment blocks the deal
    # (same rule as list value and headline discount) instead of being silently ignored.
    commission_values = sorted({r.value for r in commission_recs})
    if len(commission_values) > 1:
        intake.mismatches.append(
            "partner_commission_pct conflicts between documents: " + ", ".join(commission_values))
    if partner_id:
        if not commission_recs:
            intake.missing.append(f"partner_commission_pct (partner agreement for {partner_id})")
        elif len(commission_values) == 1:
            commission = to_decimal(commission_values[0])
    elif commission_recs:
        intake.mismatches.append("partner agreement present but CRM has no partner_id")

    intake.legal_clauses = tuple(r.value for r in by("legal_clause"))

    if not intake.missing and not intake.mismatches and not intake.clarifications and term_months and fractions is not None:
        try:
            intake.terms = DealTerms(
                deal_id=deal_id,
                term_months=term_months,
                list_value=to_decimal(list_recs[0].value),
                headline_discount_pct=to_decimal(crm["headline_discount_pct"]),
                paid_month_fractions=tuple(fractions),
                partner_commission_pct=commission,
                direct_delivery_cost=to_decimal(crm["direct_delivery_cost_usd"]),
                onboarding_fee_list=onboarding_fee,
                waived_implementation_fee=waived,
                sla_tier=sla_tier,
                payment_terms=payment_terms,
            )
            intake.terms.validate()
        except InvalidTermsError as exc:
            intake.mismatches.append(f"invalid terms: {exc}")
            intake.terms = None
    return intake


# --------------------------------------------------------------------------- CLI

def _main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Extract and reconcile terms for one deal.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--mock", action="store_true", help="use deterministic mock extraction")
    mode.add_argument("--live", action="store_true", help="use configured live LLM provider (no fallback)")
    parser.add_argument("deal_id")
    parser.add_argument("--data-dir", default=str(REPO_ROOT / "data"))
    args = parser.parse_args(argv)

    crm = load_crm_rows(Path(args.data_dir) / "crm_accounts.csv")
    if args.deal_id not in crm:
        print(f"unknown deal {args.deal_id}", file=sys.stderr)
        return 2
    try:
        extractor = MockExtractor() if args.mock else ProseAssistedExtractor(adapter_from_env())
        intake = load_intake(args.deal_id, Path(args.data_dir), crm[args.deal_id], extractor)
    except ExtractionError as exc:
        print(f"EXTRACTION FAILED: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({
        "deal_id": intake.deal_id,
        "status": intake.status,
        "missing": intake.missing,
        "mismatches": intake.mismatches,
        "notes": intake.notes,
        "records": [r.__dict__ for r in intake.records],
    }, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
