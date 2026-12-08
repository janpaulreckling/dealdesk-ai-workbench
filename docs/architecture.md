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
4. **Playbook §1.1–§4.3** is a synthetic v1.0.0 text I wrote to match the config. It is not a company policy.
5. **Ramp** = paid months use more than one distinct non-zero fraction. Minimum tier: Deal Desk Analyst.
6. **DCM base** is realized revenue (after free months and ramps). Partner commission is on realized revenue (playbook §3.1).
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
