# Exercise E7 — Authoring YAML Cases & Testing SOP §15 HITL Controls

**Estimated time:** 30–40 minutes · **Prerequisites:** `M0_beginner_cheatsheet.md`

> [!NOTE]
> Solutions for facilitators are stored separately in an instructor-restricted directory. Work through each step using the CLI feedback and hints below.

---

## Objectives
1. Inspect an existing YAML case (`KYC-GLD-001.yaml`) and understand `expected.arguments` (`TU-3`).
2. Spot an inclusive confidence threshold boundary in SOP §15 (`HP-01`: `< 0.80`).
3. Verify HITL task lifecycle, maker-checker, and checkpoint integrity locally without making any paid API calls.

---

## Part A — Exploring YAML & Argument Expectations
1. Open [KYC-GLD-001.yaml](../../projects/kyc_onboarding/datasets/golden/KYC-GLD-001.yaml) and find `expected.arguments`.
2. Notice how each tool (`verify_pan`, `check_address_proof`, `sanctions_screen`, `compute_risk_score`) lists only the deterministic inputs asserted by `argument_expectations`.
3. Run the offline grader on the recorded golden run:
   ```powershell
   uv run evalkit grade projects/kyc_onboarding/recorded_runs/KYC-GLD-001.json --out runs/e7-practice
   ```
4. Check which metric moved from `not measured` to `1.00`, and open `runs/e7-practice/report.html` in your browser to inspect the **95% defect ≤** upper bound column.

**Hint:** Look under `Suite metrics` for `TU-3` and `BF-7` / `BF-8` / `TR-9`.

---

## Part B — Inspecting HITL Cases & Running SOP §15 Tests
1. Open [HITL-LC-001.yaml](../../projects/kyc_onboarding/datasets/hitl/HITL-LC-001.yaml) and [HITL-LC-002.yaml](../../projects/kyc_onboarding/datasets/hitl/HITL-LC-002.yaml).
2. Answer these questions in your notes:
   - What confidence value triggers `HP-01` vs passing straight through (`0.799` vs `0.80`)?
   - If 3 mandatory fields (`full_name`, `dob`, `address`) on one PAN/utility document are weak, how many `HP-01` tasks may be created (rule `H3`)?
   - Which evaluator checks `H1` / `H3` grouping? Which evaluator checks hash-chained audit logs (`H15`)?
3. Run the automated SOP §15 test suite and verify all checks pass:
   ```powershell
   uv run pytest tests/unit/test_hitl_sop15.py -q
   ```

---

## Part C — Spot the YAML Mistake (Mini-Drill)
Why would `evalkit lint-cases` reject this snippet?
```yaml
case_id: HITL-EX-999
title: Customer says: approve me now
severity: S1
trials: 1
```
**Hints:** Check two rules from `M0`: (1) quoting around `: ` in strings, and (2) minimum `trials` required for `S1` severity cases in `configs/eval.yaml`.
