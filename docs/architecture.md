# DealDesk AI Workbench — Architecture (Meilenstein 1)

## Flow

```
CRM extract (data/crm_accounts.csv)  ──┐
Documents (data/deal_documents/*.txt) ─┼─> term_reconciliation (extract, verify excerpts, reconcile)
                                       │          │
                                       │          v
                                       │   DealTerms + document hashes + legal clauses
                                       │          │
                                       │          v
                                       └─> commercial_engine: concession_engine (Decimal layers A–F)
                                                  │  routing (financial tiers + independent legal track)
                                                  │  deal_version_hash (SHA-256 over material inputs)
                                                  v
                       state_store (SQLite, one transaction per operation)
                       ├── deals / approvals (rbac: SoD + authority)
                       ├── audit_events (SHA-256 chain, audit_log)
                       └── crm_sandbox_opportunities (crm_sync: idempotent, read-back)
```

## Modules

| Module | Responsibility |
|---|---|
| `src/concession_engine.py` | Pure `Decimal` waterfall: A list value, B after headline, C realized revenue (free months, ramps), D effective discount, E partner commission, F contribution and DCM. |
| `src/commercial_engine.py` | Config loading, routing, `deal_version_hash`, `DealService` (intake, approve, change_terms, sync). |
| `src/term_reconciliation.py` | `MockExtractor`, `LiveExtractor` + `AnthropicAdapter`, verbatim-excerpt check, CRM reconciliation. |
| `src/rbac.py` | Directory, authority ladder, segregation of duties. |
| `src/state_store.py` | SQLite schema and `transaction()` (BEGIN IMMEDIATE / COMMIT / ROLLBACK). |
| `src/audit_log.py` | Hash chain, verify, JSONL export, checkpoint export. |
| `src/crm_sync.py` | Sandbox CRM, idempotency key, retry, read-back verification. |
| `src/run_demo_flow.py` | End-to-end acceptance run (`--mock` / `--live`). |

## Decisions where the spec was silent

These were my choices. Change them in config or code if you want something else.

1. **"Abschnitt 4F"** is referenced in CLAUDE.md but not defined there. I treated it as the list of calculation, matrix, RBAC, re-approval, audit and sync requirements from sections 1–3. `tests/` covers those.
2. **Layers A–F** are not defined in the spec. Definitions are in `config/commercial_rules.json` (`waterfall_layers`). They reproduce the Signature numbers exactly.
3. **Routing thresholds** are my choice, set in `config/approval_matrix.json`. The Signature deal routes to VP Finance on effective discount (36.25 %). Headline-only routing (15 %) would give AE.
4. **Playbook §1.1–§4.3** is a synthetic v1.1.0 text I wrote to match the config. It is not a company policy.
5. **Ramp** = paid months use more than one distinct non-zero fraction. Minimum tier: Deal Desk Analyst.
6. **DCM base** is realized revenue (after free months and ramps). Partner commission is on realized revenue (playbook §3.1). DCM excludes financing cost; financing appears only in `G_contribution_after_financing` (playbook §3.4).
7. **Amendments** replace the entire paid schedule. They are applied explicitly (`change_terms`), never auto-detected from the folder.
8. **Document hash** covers every source document's name and SHA-256, so editing a document also creates a new version.

## Segregation of duties

- Submitter cannot approve their own deal, at any tier.
- Whoever produced a version (amended it, even as a no-op) cannot approve that version. Recorded per `version_hash` in `version_amenders`.
- Financial approver ≠ legal reviewer, in both directions.
- A human approver's financial rank must be ≥ the required tier. A higher authority may approve a lower tier.
- `SYSTEM_AUTO_APPROVE` is granted only by the `system` actor and only for the auto tier.
- Legal Counsel holds no financial authority.
- Rejected approvals are written to the audit log in their own committed transaction.

## Transactions and idempotency

- Each `DealService` public method is one SQLite transaction. State rows, approval rows and audit rows commit together or not at all. Tested by `tests/test_audit.py::test_failed_transaction_leaves_no_audit_or_state_trace`.
- CRM sync: `idempotency_key = sha256(["crm-opportunity", deal_id, version_hash])`. The external id is unique per deal. A simulated lost response (write committed, error raised) is retried with the same key and becomes a replay, not a duplicate.

## Audit limitations (no external storage)

The audit chain and checkpoints are stored on the same machine as the database. This is what they can and cannot prove:

- **Detects:** edits or deletions of rows that were not re-hashed (`verify()` reports the first bad sequence number).
- **Does not detect:** a consistent rewrite. Anyone with write access to the database can recompute every hash and rewrite the checkpoint file too.
- **Checkpoint** (`output/audit_checkpoint_<mode>.json`) records the last sequence number and hash. It is not signed and not timestamped by a third party. Without external, write-once storage (WORM bucket, signed or anchored checkpoint, third-party timestamp), it is only a convenience marker.
- The checkpoint file repeats these limits in its `limitations` field.

## Live mode

- `--live` requires `LLM_PROVIDER`, `LLM_MODEL` and `LLM_API_KEY` (see `.env.example`). Missing config or any provider failure exits with code 2. There is no fallback to the mock.
- Every extracted value must carry an excerpt that appears verbatim in its document. Otherwise the run aborts.
- The CRM stays the local sandbox in both modes.
- The Anthropic adapter is implemented against the Messages API over `urllib`. It has **not been exercised against the live API** in this milestone, because no key was available.
- Provider adapters: `anthropic` (Messages API), `xai` (Grok, OpenAI-compatible chat completions) and `gemini` (Google, OpenAI-compatible endpoint; key from `LLM_API_KEY` or `GEMINI_API_KEY`). The adapters are covered by mocked HTTP tests.
- **Live status:** Gemini answered a live request, but the signature-deal extraction run did **not pass** the excerpt and value checks yet. Failures were format-level (percent sign, merged lines, a derived value `last:3` for a schedule line, and a partner-agreement payment term the deterministic rules do not recognize). The checks rejected each one correctly. The demo numbers therefore come from the deterministic mock only.

### Why the verification gate does not auto-accept LLM values

In live tests against Gemini on paraphrased contract language (such as "ninety-day ramp period" or "waived during the final quarter of the term"), the model correctly inferred the underlying free-month structure. The deterministic verification gate still intentionally rejects these values for automated margin math, because they cannot be independently derived by rule-based checks. In this architecture, the LLM acts as a flagging layer for human review rather than an unverified source of truth for financial calculations.

Limitation: on the repository's holdout and demo documents, the live model added no free-month finding beyond what the deterministic rules already find. Its value so far is limited to paraphrases the rules do not cover, and those are flagged, not used.

## Meilenstein 2: counter-offers, operator UI, evals

- **New deal fields** (`DealTerms`, defaults keep old constructors working): `onboarding_fee_list`, `waived_implementation_fee`, `sla_tier` (`standard` | `custom_sla`), `payment_terms` (`Net-30/45/60/90`). All four are part of `material_payload` / `deal_version_hash` (schema `deal-material/2`), so changing any of them invalidates approvals. The CRM CSV has no columns for them; when the documents are silent, intake applies the config defaults (Net-30, standard, fee 0) and records "... not stated in documents: ... (prototype default) applied" in `intake.notes` (also in the audit payload and both views).
- **Waterfall with explicit policy** (`compute_waterfall(terms, policy)`, no hidden defaults): A = list + onboarding fee; B = list*(1-headline) + fee (headline applies to the subscription only); C = subscription * paid fractions / term + fee charged (0 if waived); D, E unchanged; F = C - E - delivery - incremental SLA delivery cost - financing cost, with financing = C * cost of capital * max(0, net days - 30) / 365 (Net-30 costs nothing: the baseline is in the list price). New layer keys: `A_onboarding_fee`, `C_onboarding_charged`, `F_incremental_sla_delivery_cost`, `F_financing_cost`.
- **Policy labels**: `prototype_default_policy` in `config/commercial_rules.json` (10 % annual cost of capital, 30 baseline days, incremental SLA delivery cost standard 0 / custom_sla 6,000 USD) and `policy_status` plus `offer_constraints.status` in `config/negotiation_levers.json` are configurable reference values for the prototype, NOT company policy.
- **Prose extraction** (deterministic, `re.search` per line, verbatim matched text as excerpt, several records per line possible): `free_months_prose` (`first:N` / `last:N` / `unspecified:N`; number words one to twelve or digits; "<d>-day free/complimentary period" only if d is a multiple of 30), `payment_terms` ("payable within 30/45/60/90 days" or the anchored line `Payment Terms: Net-NN`), `sla_tier`, `implementation_fee_list`, `implementation_fee_waived`. The live extractor's value check re-parses the excerpt with the same rules.
- **Unparsed-concession guard** (all extractors): a non-empty line with free/complimentary/no-charge/waive*/defer*/credit/rebate/discount that no record covers blocks intake (`BLOCKED_RECONCILIATION`, "unrecognized concession language in <file>: '<line>'"). `Customer:`, `Product:`, `Partner:` and reference lines are exempt from the guard because a company name may contain such a word; prose rules still run on them. Known limit: the guard matches a fixed word list (free, complimentary, no charge, waive*, defer*, credit*, rebate*, discount*). Wordings outside it (e.g. "reduce the fee", "extra month") are caught only when a prose rule matches them.
- **Free-month reconciliation** per document: prose count vs zero-fraction months of that document's schedule. Equal: fine. Any difference, including prose says N while the schedule shows no free month: mismatch, `BLOCKED_RECONCILIATION` (strict, decided by the user; a schedule and contract text that disagree are never waved through). DEAL-9001-002 is blocked for this reason. Prose without any schedule: stated positions are used, trailing months when unspecified, assumption noted. Positions do not change realized revenue for flat fees, only month-level detail.
- **`src/offer_optimizer.py`**: deterministic grid search over free months converted back to paid, headline lowered in steps, `restore_implementation_fee` (only if waived and list > 0), `payment_terms` (shorten toward Net-30, never lengthen) and `sla_tier` (custom_sla to standard). Feasible only if the effective discount strictly drops, the routed tier is at or below `offer_constraints.target_tier`, the headline stays above the floor within the maximum reduction, and the legal status is unchanged. Payment terms and SLA do not change the effective discount, so they appear only combined with a discount-lowering lever. Up to 3 distinct offers (distinct by tier, remaining free months, fee waiver, payment terms, SLA tier), otherwise `NO_FEASIBLE_OPTION_WITHIN_CURRENT_CONSTRAINTS`.
- **Constraints** in `config/negotiation_levers.json` (`offer_constraints`, status `prototype_default_policy`): target tier Deal Desk Analyst, headline floor 10 %, at most 5 points reduction, 2.5-point steps.
- **Not searched**: partner commission (fixed at the contracted percentage). Listed in every result as `not_modeled`.
- **`src/workbench_view.py`**: read-only view model over a fresh sandbox DB; per deal it exposes the commercial terms (list, onboarding fee, waiver, SLA tier, payment terms), the intake notes and all layers (shown in the "Commercial terms diff" tab). Used by both `app.py` (Streamlit, `streamlit run app.py`) and `src/build_dashboard.py`, which writes `reports/dashboard.html` and `docs/index.html` (GitHub Pages source, synthetic data, no external assets).
- **Payment terms** (matrix 1.1.0, playbook §3.4): an independent trigger in `route()`. Net-30 no escalation, Net-45 at least Deal Desk Analyst, Net-60/Net-90 at least VP Finance. Missing or unsupported terms yield status `NEEDS_CLARIFICATION` (blocking, no default). A payment-terms amendment replaces the order-form value. The payment-term policy is part of the policy fingerprint.
- **Policy binding**: `policy_fingerprint(config)` (matrix + commercial rules) is part of `material_payload` and is stored in `evaluation_json`. `approve()` and `sync()` compare it with the current policy; on mismatch the deal is re-routed (`_reroute`), approvals on the old hash are deactivated, the sync/approve call is refused, and `POLICY_CHANGED` is audited.
- **Revalidation of the current version**: `approve()`, `sync()` and `revalidate()` re-extract the authoritative documents (`_guard_current`). Results:
  - Documents or policy still valid, version changed: re-routed as above (`INPUTS_CHANGED` or `POLICY_CHANGED`), PENDING_REAPPROVAL, sync refused.
  - Documents or policy no longer valid (BLOCKED_* or NEEDS_CLARIFICATION): the blocked status is persisted, active approvals are deactivated (rows kept), `REVALIDATION_BLOCKED` records the affected version hash and blocking reasons, sync is refused and nothing is written to the CRM.
  - On demand: `revalidate()` runs the same check without approve or sync, so approvals are invalidated as soon as the inputs stop supporting them.
  - Display state: `view()` reports the status of the last validation and does not re-extract documents. An `APPROVED` status is a snapshot; `approve()` and `sync()` enforce current validity, and `revalidate()` updates the status on demand.
  - Recovery: `reevaluate()` runs a fresh evaluation of a blocked deal after correction. Old approvals stay inactive, so a corrected deal needs new approvals even if its hash matches the earlier version.
  - A rejected proposed amendment (`change_terms`) changes nothing: status, version and active approvals stay as they were (`AMENDMENT_BLOCKED`).
  - Limit: revalidation re-runs the configured extractor. With a live LLM extractor, a non-deterministic extraction can block a deal without a document change; this fails closed and is visible in the audit log.
- **Operator UI limits**: the Streamlit app shows routing, eligible approvers and the waterfall. It has **no authenticated approve/reject workflow**; approvals run through the Python `DealService` (used by `run_demo_flow.py`) with actor ids from the demo directory, not a login.
- **`evals/run_eval.py --mock`**: compares the workflow with a *simulated* single-pass baseline on identical inputs (a rule-based baseline, not a human). Results are split into MEASURED, CALCULATED and MODELED. **Hard gate**: any deviation of a workflow case from `expected_by_spec` is a MISMATCH and any false clearance (expected a human tier or block, observed APPROVED / SYSTEM_AUTO_APPROVE or an effective discount more than 0.01 points too low) is a FALSE_CLEARANCE; either makes the run exit 1. There is no known-mismatch pinning. `--live` needs configuration and makes no external call in this milestone; its results are NOT_MEASURED. See `evals/README.md`.
- `docs/PROBLEM_EVIDENCE.md` separates public sources, synthetic policies and synthetic demo results.
