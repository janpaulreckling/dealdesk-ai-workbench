# Problem evidence

Three sections, kept separate. Section 1 is public evidence, section 2 is fictional policy, section 3 is synthetic results. Sections 2 and 3 are NOT evidence about the market.

Verification method for section 1: web search (standard mode) on 2026-12-08. Every claim below rests on a SEARCH-RESULT SUMMARY. No page was read in full, so none is marked "full page read". Each row states its basis explicitly. No percentage, rate or other statistic from a public source is used anywhere in this document: no public statistic found.

## 1. Public industry evidence

Checked 2026-12-08.

| Source | Claim supported | Basis | URL |
|---|---|---|---|
| GitLab Handbook | Deal Desk handles the opportunity approval and booking process. | search-result summary (page not read in full) | https://handbook.gitlab.com/handbook/sales/field-operations/sales-operations/deal-desk/ |
| GitLab Handbook | Quote discounts are approved by different management levels depending on discount percentage and term length (tiered approval by level). | search-result summary (page not read in full) | https://handbook.gitlab.com/handbook/sales/field-operations/sales-systems/gtm-technical-documentation |
| GitLab Handbook | Reps can request pre-approval support through a "Request Support" workflow before submitting for approval; submitted quotes land in an approval queue. | search-result summary (page not read in full) | https://handbook.gitlab.com/handbook/sales/field-operations/sales-operations/order-management |
| Numeric (blog) | Numeric's Billing + Revenue module is described as giving Deal Desk and Finance one contract record from signed quote through every amendment, and checking the signed contract against the quote. This is vendor marketing, not an independent finding. | search-result summary (page not read in full) | https://www.numeric.io/blog/revenue-automation-deal-desk |
| Salesforce | Advanced Approvals (Revenue Lifecycle Management) automates parallel or sequential approval chains with audit trails. | search-result summary (page not read in full) | https://developer.salesforce.com/docs/atlas.en-us.260.0.revenue_lifecycle_management_dev_guide.meta/revenue_lifecycle_management_dev_guide/advanced_approvals_overview.htm |
| Salesforce Trailhead | A sample discount approval workflow runs a Legal review step in parallel with the sales approval chain when a quote carries a discount. | search-result summary (page not read in full) | https://trailhead.salesforce.com/content/learn/modules/workflow-optimization-with-advanced-approvals/build-a-discount-approval-workflow |

Not found (no public source found for these; no claim is made):
- A Salesforce product or feature named "Smart Approvals": no public source found. The closest documented feature is Advanced Approvals (above). The brief's name was not verified.
- A standalone Numeric "deal desk product": no public source found; only the blog post above.
- Any percentage or other statistic (no public statistic found) on how often free months or ramps are mis-stated as headline discounts, or on time or error rates of manual deal-desk review: no public source found. This repo makes no such claim (see `evals/human_baseline.json`, all NOT_MEASURED).
- GitLab's actual discount thresholds per approval level: not located; none are used here.

## 2. Fictional company policies used in this repo (SYNTHETIC)

All thresholds, roles and rules below are invented for this demo. They are not GitLab, Numeric, Salesforce or any real company's policy.

- `config/commercial_rules.json`: waterfall layers A-F, ramp rule, legal track, re-approval, segregation of duties, and `prototype_default_policy` (10 % annual cost of capital, 30-day baseline, custom-incremental SLA delivery cost 6,000 USD): configurable reference values, not company policy. SYNTHETIC.
- `config/approval_matrix.json`: independent triggers (effective discount, DCM, realized revenue, partner commission, ramp); highest financial tier wins; separate Legal Counsel track. SYNTHETIC.
- `config/negotiation_levers.json`: levers and offer constraints (labelled `prototype_default_policy`, not a company policy). SYNTHETIC.
- `data/commercial_playbooks.md`: playbook sections with version number. SYNTHETIC.
- `data/` CRM rows, org directory, pricing catalog and documents: SYNTHETIC.

## 3. Synthetic demo results (MEASURED in this repo; not market evidence)

Source: `python3 evals/run_eval.py --mock` (2026-12-08), report in `output/eval_report_mock.json`, 16 synthetic cases (10 CRM deals + 6 holdout_v2 deals, the holdout with payment terms stated).

- MEASURED: dealdesk_workflow (mock extractor + engine) matched expected_by_spec on 16 of 16 cases; 0 mismatches, 0 false clearances. There is no pinned known mismatch any more: DEAL-9001-002 (free months written only in prose) is now caught by a deterministic prose rule. Any future deviation or false clearance makes the run exit 1.
- MEASURED: SIMULATED_BASELINE (a deterministic naive extractor written for this repo, not an LLM) matched 8 of 16.
- CALCULATED (arithmetic on the counts above, not a public statistic): workflow 16/16, simulated baseline 8/16 on these synthetic cases.
- Signature deal (DEAL-2026-001), calculated from the spec and confirmed in the run: list 240,000.00, contract 204,000.00, realized 153,000.00, effective discount 36.25 %, commission 15,300.00, contribution 95,700.00, DCM 62.55 %.
- Limits: the baseline is intentionally naive and tuned by the author's design; the cases are synthetic; live LLM extraction is NOT_MEASURED. These numbers show the logic works on invented data, nothing about real-world accuracy.
