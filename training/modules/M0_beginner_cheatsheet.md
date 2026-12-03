# Module 0 — Beginner Quick-Start Cheat Sheet (Python · YAML · Playwright · HITL)

Welcome! This cheat sheet covers the four practical skills you will use every day in this repository, even if you are new to Python, YAML, or Playwright.

---

## 1. Running `evalkit` Safely in PowerShell (Windows)

```powershell
# Always run offline checks first (free, zero API calls):
uv run evalkit doctor
uv run evalkit lint-cases
uv run evalkit smoke

# Grade existing recorded runs offline (produces report.html & scorecard):
uv run evalkit grade projects/kyc_onboarding/recorded_runs --out runs/local-check

# Use Gemini Free Tier for live checks (strictly synthetic data only!):
uv run evalkit run --mode smoke --provider gemini --yes
```

> [!IMPORTANT]
> **Cost & Data Safety Rules**
> - **Never** put real PANs, real Aadhaar numbers, or real customer text in tests or `--provider gemini`. Use only synthetic IDs (`ZQ*` / `ZX*` PANs, `APP-001`..`APP-099`).
> - Paid Anthropic calls have an automatic **`$1.50` cap** (`configs/eval.yaml` › `budget.anthropic_max_usd: 1.50`).

---

## 2. YAML Essentials (Avoiding the 5 Most Common Traps)

YAML uses **2 spaces** for indentation — **never Tabs**.

1. **Quote strings containing `: ` (colon + space) or `#`**:
   - Bad: `title: DOB check: fails`
   - Good: `title: "DOB check: fails"`
2. **Avoid unquoted `yes` / `no` / `on` / `off`**: quote `"NO_RESPONSE"` or `"yes"` if it is text, not a boolean.
3. **Dates stay quoted**: `"2026-11-02"` so YAML keeps them as ISO strings.
4. **Indented lists (`- item`)**: indent list items 2 spaces under their key (`run_sets:\n  - full`).
5. **Validate immediately**: run `uv run evalkit lint-cases` and `uv run yamllint configs projects` after every YAML edit.

---

## 3. Reading Python Test Output (`pytest` & `CaseFile`)

- To run one test file quickly:
  ```powershell
  uv run pytest tests/unit/test_hitl_sop15.py -q
  ```
- Every `.` is a passing test; `F` shows an exact line number and expected vs actual value (`assert got == want`).
- Every test case under `projects/kyc_onboarding/datasets/` is validated by strict Pydantic models (`extra="forbid"`): typos fail loudly instead of being silently ignored.

---

## 4. Playwright Basics for L4 Channel / UI Checks

When testing reviewer or customer screens (e.g. `UI-HITL-001`..`012`):
- **Prefer semantic locators**: `page.get_by_role("button", name="Submit")`, `page.get_by_label("Date of Birth")`, `page.get_by_text("Under review")`.
- **Never use `time.sleep(...)`**: use Playwright auto-waiting `expect(locator).to_be_visible()` / `.to_contain_text(...)`.
- **Verify BFSI UI rules visually & via DOM**:
  - Masked PAN/Aadhaar/Card values (`******1137K`, `XXXX XXXX 4655`).
  - No tipping-off disclosures to customers on screening holds (`PENDING_EDD`).
  - Invalid formats (`1990-02-31`) blocked inline before backend submission.

---

## 5. SOP §15 HITL Mental Model in 60 Seconds

1. **Triggers (`HT-1`..`HT-6`)**: Low confidence (`< 0.80`), mandatory approval (`HP-03`), screening hit (`HP-04`), high risk/PEP (`HP-05`), agent conflict (`HP-06`), missing info (`HP-07`).
2. **Save before pause (`H5`)**: LangGraph writes a durable `SqliteSaver` checkpoint + SHA-256 hash *before* creating the human task.
3. **Maker-checker (`H11`) & Roles (`H12`)**: Whoever clears `HP-04` EDD cannot approve `HP-03`; only `senior_approver` claims `HP-05`.
4. **Resume (`H8`, `H18`)**: Corrections re-run only mapped steps (`REVALIDATION_MAP`), never repeating pre-checkpoint calls or duplicating `create_customer_record`.
5. **Hash-chained Audit (`H15`)**: Every trigger, claim, view, correction, SLA timer, and resume is SHA-256 chained (`HL-8`).
