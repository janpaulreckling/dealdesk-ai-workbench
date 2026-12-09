# Evals

Compares two systems on identical inputs (16 synthetic cases: 10 CRM deals in `data/`, 6 holdout deals). Two document sets: `evals/holdout/documents` is the ORIGINAL holdout and states no customer payment terms, so it is a regression for NEEDS_CLARIFICATION (see `tests/test_holdout_regressions.py`). `evals/holdout_v2/documents` is an UPDATED copy with `Payment Terms: Net-30` added; `run_eval.py` uses it and reports it as `holdout_v2`. It is not an unchanged independent holdout.

- `dealdesk_workflow`: the real pipeline in mock mode (`load_intake` + `evaluate` + `optimize`). MEASURED.
- `SIMULATED_BASELINE`: a deterministic stand-in inside `run_eval.py` (first number after "Headline"/"Term"/"List Value", ignores schedule and prose, all months paid, no CRM check). It is NOT an LLM and says nothing about real LLM accuracy.
- Report sections: MEASURED (counted), CALCULATED (arithmetic on measured), MODELED (none in this milestone).
- Expected values: `ground_truth.json` (statuses observed from code; Signature numbers calculated from the spec), `holdout_cases.json` (calculated from the spec). There is no pinning of known mismatches: any deviation of a workflow case from `expected_by_spec` is a MISMATCH, any case cleared (APPROVED / SYSTEM_AUTO_APPROVE, or an effective discount more than 0.01 points below the expected one) although the spec expects a human tier or a block is a FALSE_CLEARANCE. Either makes `run_eval.py --mock` exit 1.
- `human_baseline.json`: all NOT_MEASURED. No humans were timed.
- Holdout deals are not in the CRM and were not used for tuning.

```
python3 evals/run_eval.py --mock   # writes output/eval_report_mock.json; exit 0 pass, 1 failing cases
python3 evals/run_eval.py --live   # needs LLM_PROVIDER, LLM_MODEL, LLM_API_KEY; exit 2 "no fallback" if missing;
                                   # otherwise NOT_MEASURED (exit 3), no external call is made in this milestone
```
