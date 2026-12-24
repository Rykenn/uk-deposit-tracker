# Spec 03: Rollover Budgets (Sinking Funds) & Monthly Pacing Bar

- **Branch:** `feat/rollover-budgets`
- **Depends on:** Spec 01 (`feat/sidebar-layout`), optionally Spec 02 (`feat/transactions-ledger` for click-to-drill-down)
- **Layers touched:** SQLite OLTP (`app/oltp.py`), Hybrid Serving (`app/services.py`), PyHAT (`app/main.py`, templates)

---

## 1. Problem & Goal

Budgeting against a static 3-month average breaks down in two common personal finance scenarios:
1. **Irregular / Annualized UK Expenses (Sinking Funds)**: Setting a £650/mo Transport budget to cover petrol *plus* annual car insurance, MOT, and servicing means winter months look artificially "£400 under budget" while the month insurance hits looks "£900 over budget".
2. **In-Month Pacing**: During the current month, you want to know at a glance whether your spending pace is ahead of or behind the calendar (*"Day 24 of 31 — £380 safe-to-spend remaining"*), and be able to step back through prior months (`< Nov 2026 | Dec 2026 >`).

**Goal:** Add **Rollover (Sinking Fund) budgets** per category, a **Month Selector**, and a Mint-style **Monthly Pacing & Safe-to-Spend** strip on the Budgeting (and Overview) pages.

---

## 2. Scope

### In Scope
1. **SQLite OLTP Schema Evolution (`app_budgets`)**:
   - Add `is_rollover INTEGER NOT NULL DEFAULT 0` column to `app_budgets` (safe idempotent `ALTER TABLE app_budgets ADD COLUMN is_rollover INTEGER NOT NULL DEFAULT 0` migration in `app/oltp.py` for existing databases).
2. **Rollover / Sinking Fund Math (`app/services.py`)**:
   - For a selected month `M` (default: latest month with transactions):
     - **Standard monthly category (`is_rollover = 0`)**:
       - `available_gbp = monthly_budget_gbp`
       - `spent_gbp = actual_spend_in_month_M`
       - `remaining_gbp = monthly_budget_gbp - spent_gbp`
     - **Rollover / Sinking Fund category (`is_rollover = 1`)**:
       - `months_elapsed = number of months from start of year (or first active month) up to and including M`
       - `carry_in_gbp = (months_elapsed - 1) * monthly_budget_gbp - spend_in_prior_months`
       - `available_gbp = carry_in_gbp + monthly_budget_gbp`
       - `remaining_gbp = available_gbp - spent_gbp` (shows your running sinking fund reserve, e.g., **+£1,290 Transport reserve** ready for insurance/MOT!)
3. **Monthly Pacing & Safe-to-Spend Strip**:
   - Displays for the selected month `M`:
     - Month navigator: `< Prev` | **December 2026** | `Next >` (HTMX partial swap `GET /partials/budget?month=YYYY-MM`).
     - Calendar pace marker on the total monthly budget progress bar (vertical tick at `day_of_month / days_in_month` when viewing the current month).
     - Clear summary numbers: **Total Budget**, **Spent This Month**, **Safe-to-Spend Remaining** (with subtle pacing status: *On pace*, *Ahead of pace*, or *Over budget*).
4. **Budget Panel UX Enhancements**:
   - Per-category **Rollover** checkbox next to the `£/mo` budget input.
   - Rollover categories show a clean sub-line: `Carry-in +£840 · Available £1,490 · Reserve left £1,180`.
   - Clicking any category name drills into `#transactions` filtered to that category + selected month (when Spec 02 is present).

### Out of Scope
- Zero-based envelope transfers between categories (YNAB-style manual reallocation).
- Multi-year rollover beyond the loaded dataset window.

---

## 3. API & HTMX Endpoints

| Method & Path | Purpose | HTMX Target |
| :--- | :--- | :--- |
| `GET /partials/budget?month=YYYY-MM` | Re-render Budgeting panel & pacing strip for any selected month | `#budget-panel` |
| `POST /budgets/save` | Updated to save both `budget_<key>` and `rollover_<key>` flags + preserve selected `month` | `#budget-panel` |

---

## 4. Acceptance Criteria & Test Plan

- [ ] Existing `data/private/app_oltp.db` auto-migrates cleanly without data loss (retaining existing £650 transport budget and all rules/snapshots).
- [ ] Toggling **Rollover** on a category accurately computes `carry_in_gbp`, `available_gbp`, and `remaining_gbp` for every month in the dataset.
- [ ] Stepping `< Prev` / `Next >` across months updates both the pacing bar and per-category actuals via HTMX in `<100ms`.
- [ ] For the current month, the calendar-pace tick renders at the exact `day / days_in_month` percentage; for completed past months, it displays final month variance.
- [ ] Unit tests in `scripts/ci_smoke_test.py` validate rollover reserve math across a multi-month period and `GET /partials/budget` returns `200 OK`.
