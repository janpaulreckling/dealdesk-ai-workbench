# DealDesk AI Workbench

> **Live preview:** https://janpaulreckling.github.io/dealdesk-ai-workbench/
> This is a **static demo built on synthetic data**. It contains no real customers, contracts or pricing.
>
> **Interactive app (Streamlit Community Cloud):** https://janpaulreckling-dealdesk-ai-workbench-app-ybhmeu.streamlit.app/

[![Signature deal in the live workbench: 15% headline, 36.25% effective discount, 62.55% DCM](docs/assets/workbench-preview.png)](https://janpaulreckling-dealdesk-ai-workbench-app-ybhmeu.streamlit.app/)

A deal-desk workbench that reconciles commercial terms from deal documents, computes the deal economics deterministically, and routes each deal to the right approval tier, with an audit trail and a CRM sync.

## The signature demo: "The 15% Discount That Was Really 36.25%"

Synthetic deal `DEAL-2026-001`, 12-month term:

| Item | Value |
|---|---|
| List value | $240,000 |
| Headline discount (CRM) | 15% |
| Free months (inside the 12-month term, from the order form) | 3 |
| Contract value after headline | $204,000 |
| Realized revenue | $153,000 |
| **Effective discount** | **36.25%** |
| Partner commission (10%) | $15,300 |
| Direct delivery cost | $42,000 |
| Deal contribution | $95,700 |
| **Deal contribution margin** | **62.55%** |

The 15% headline looks modest, but the three free months inside the term push the effective discount to 36.25%. The deal routes to **VP Finance**.

## Architecture: AI extraction vs. deterministic engine

- **Extraction (probabilistic, bounded):** an LLM adapter, or a deterministic mock, reads the deal documents and returns field values with verbatim excerpts. Every excerpt must appear verbatim in the source document, and every value must match its excerpt under the deterministic parsing rules. Anything else is rejected. Live errors never fall back silently to the mock.
- **Reconciliation gate (deterministic):** an unparsed-concession guard, prose free-month rules, and a strict schedule-vs-prose check. Any disagreement blocks the deal (`BLOCKED_RECONCILIATION`) before approval.
- **Engine (deterministic):** all money math uses `Decimal` with fixed quantization. Layers A–F compute list value, contract value, realized revenue, effective discount, partner commission, and contribution/DCM. Approval routing is independent of the legal track, and a version hash invalidates prior approvals when a material term changes.
- **Payment terms:** an independent trigger (Net-30 none, Net-45 Deal Desk Analyst, Net-60 and Net-90 VP Finance). Missing or unsupported terms yield `NEEDS_CLARIFICATION`, never a silent Net-30. Financing cost is shown as a separate metric and is not part of DCM.
- **Policy binding:** the approval policy (matrix + commercial rules) is a fingerprint inside every version hash. If the policy changes after a deal was routed, approve and sync refuse, the deal is re-routed under the current policy, and old approvals are invalidated (`PENDING_REAPPROVAL`). No CRM write happens in that case.
- **Audit and sync:** SQLite transactions, a SHA-256 hash-chained audit log with JSONL export, segregation-of-duties checks (no self-approval), and an idempotent CRM-sandbox sync with read-back verification.

Details: [`docs/architecture.md`](docs/architecture.md).

## Tests and evals

- **262 tests passing** (`python3 -m pytest`): arithmetic, approval matrix, RBAC, re-approval, payment terms, policy binding, revalidation of approved deals (incl. on-demand approval invalidation), audit chain, sync, holdout regressions, offer optimizer, dashboard.
- **Eval vs. a simulated single-pass rule baseline** (`python3 evals/run_eval.py --mock`): the baseline is a deterministic naive extractor written for this repo, **not a human and not an LLM**. No human was timed (`evals/human_baseline.json` is NOT_MEASURED). Exits non-zero on any mismatch or false clearance.
- **End-to-end demo** (`python3 src/run_demo_flow.py --mock`): intake through CRM sync, including a material change after approval, re-approval, a simulated sync failure with duplicate-free retry, and read-back.

## Try it yourself

The Streamlit app has a **Try it yourself** view: edit the order form, partner agreement or CRM values of a synthetic deal and see intake, the concession waterfall, routing and counter-offers update. Nothing is saved, and extraction is the deterministic rule set (unrecognized text is flagged, never guessed).

## Run it

```bash
python3 -m pytest                          # test suite
python3 src/run_demo_flow.py --mock        # full flow on synthetic data, no API calls
python3 evals/run_eval.py --mock           # evaluation against ground truth
python3 src/build_dashboard.py             # regenerates reports/dashboard.html and docs/index.html
```

`--live` uses an LLM for extraction. Copy `.env.example` to `.env` and set `LLM_API_KEY`. Never commit `.env`.

## Scope and limits

- All data is synthetic. This is a prototype, not a production approval system.
- The concession guard recognizes a fixed set of wordings. Unusual phrasing is caught only if a prose rule matches it, so it is a known limit.
- Partner commission is fixed at the contracted percentage and is not part of the offer search.
