# Commercial Playbook — DealDesk AI Workbench

**Version:** 1.0.0 · **Status:** synthetic demo playbook (Meilenstein 1) · **Currency:** USD

This playbook is the policy text the engine applies. The machine-readable thresholds live in `config/approval_matrix.json`; the calculation rules live in `config/commercial_rules.json`. If the two disagree, the config files win and this document must be updated.

---

## §1 Pricing and Discounting

### §1.1 Headline discount
The headline discount is the percentage recorded in the CRM opportunity. It is a *negotiation label*, not the economic outcome. Approvers must never base a decision on the headline discount alone.

### §1.2 Effective discount
Effective discount = 1 − realized_revenue / list_value. Realized revenue includes free months and ramp concessions inside the term (see §2.1). Any concession that reduces cash received counts fully in the effective discount.
*Signature case:* a 15 % headline discount with 3 free months inside a 12-month term yields a 36.25 % effective discount.

### §1.3 Discount bands
Approval tiers are set by effective discount, with inclusive upper bounds: ≤ 10.00 % → SYSTEM_AUTO_APPROVE; ≤ 15.00 % → AE; ≤ 25.00 % → Deal Desk Analyst; ≤ 40.00 % → VP Finance; > 40.00 % → CFO / Executive Approver.

---

## §2 Term Structure: Free Months and Ramps

### §2.1 Free months and paid-month fractions
Each month of the term has a paid-month fraction (1.0 = full fee, 0.0 = free). Realized revenue = contract value × sum(paid-month fractions) / term months. Free months must sit inside the contracted term; a term extension to "pay for" free months is not a free month.

### §2.2 Ramp deals
A deal is a ramp if its paid months use more than one distinct non-zero fraction. Ramp deals require at least Deal Desk Analyst approval, regardless of the discount band.

### §2.3 Required deal data
Before routing, the following must be present and reconciled against the documents: deal ID, term in months, list value, headline discount, direct delivery cost, paid-month fractions, partner commission percentage. Missing mandatory data blocks routing (state BLOCKED_MISSING_DATA). No defaults are assumed.

---

## §3 Partner Commissions and Contribution

### §3.1 Commission base
Partner commission = commission % × realized revenue (not list value). A partner paid on list value while the customer pays less is a margin leak and must be reviewed.

### §3.2 Deal Contribution Margin (DCM)
DCM = (realized revenue − partner commission − direct delivery cost) / realized revenue. Bands are in `approval_matrix.json`. DCM below 35 % goes to the CFO / Executive Approver.

### §3.3 Partner commission bands
Commission ≤ 10 % → SYSTEM_AUTO_APPROVE; ≤ 15 % → AE; ≤ 20 % → Deal Desk Analyst; > 20 % → VP Finance. Any change to the commission percentage is a material change (§4.3).

---

## §4 Approval, Segregation of Duties and Legal

### §4.1 Independent triggers and highest-tier rule
Each trigger (effective discount, DCM, realized revenue, partner commission, ramp) yields its own required tier. The deal's financial tier is the **highest** of these. A deal with a low discount but a large realized revenue is routed by the revenue trigger.

### §4.2 Segregation of duties
The submitter (usually the AE) can never approve their own deal. The legal reviewer must differ from the submitter, and the financial approver must differ from the legal reviewer. A human approver's authority must be ≥ the required tier; a higher authority may approve a lower tier.

### §4.3 Legal track, material changes and re-approval
Legal clauses (liability caps, termination for convenience, MFN, non-standard data terms) open an independent Legal Counsel review. Legal review never changes the financial tier and is never auto-approved.
A **material term** is any term that feeds `deal_version_hash`: term, list value, headline discount, paid-month fractions, commission %, delivery cost, legal clauses, or any source document. After approval, a change to a material term invalidates the approval; the deal moves to PENDING_REAPPROVAL and is routed again from scratch.
