# Spec 04: Recurring Bills Detector & Proactive Spending Alerts (dbt Gold Marts)

- **Branch:** `feat/recurring-bills-alerts`
- **Depends on:** Spec 01 (`feat/sidebar-layout`)
- **Layers touched:** OLAP dbt 2.0 Gold models & tests (`dbt_project/models/gold/`, `dbt_project/tests/`), Serving (`app/services.py`), PyHAT (`app/templates/`)

---

## 1. Problem & Goal

Two of Mint's most loved analytical features — **Recurring Bills & Subscriptions** and **Weekly Spending Alerts** — are pure analytical SQL problems. Building them as **dbt 2.0 Gold marts** using DuckDB window functions turns them into standout Analytics Engineering showcase pieces for a public GitHub portfolio.

**Goal:** Add two new Gold models (`gold.mrt_recurring_bills` and `gold.mrt_spending_alerts`) with full dbt data quality tests, and surface them cleanly in a **Recurring** tab + quiet **Insights** strip on Overview.

---

## 2. Scope

### In Scope
1. **New dbt Gold Model: `gold.mrt_recurring_bills`**
   - Built from `silver.int_unified_transactions` (expenses only).
   - Groups by normalized `merchant_name` (and `source_system`), using DuckDB window functions (`lag(transaction_date)`, `datediff('day', ...)`, `median(...)`, `stddev_pop(...)`) to identify recurring charges:
     - Appears in **>= 3 distinct months** (or >= 2 for quarterly/annual patterns) with median gap between **25 and 35 days** (monthly) or **6–8 days** (weekly).
   - Output columns:
     - `merchant_name`, `source_system`, `category`, `cadence` (`monthly`, `weekly`)
     - `occurrence_count`, `first_seen_date`, `last_seen_date`, `next_expected_date`
     - `latest_amount_gbp`, `avg_amount_gbp`, `min_amount_gbp`, `max_amount_gbp`
     - `estimated_monthly_cost_gbp`, `estimated_annual_cost_gbp`
     - `price_change_gbp` (`latest_amount_gbp - previous_amount_gbp`), `has_price_increase` (boolean when latest > prior by >= £0.50 and <= 50%)
   - Summary KPI derived in UI: **Committed Monthly Burn Rate** (sum of recurring bills) vs. **Truly Discretionary Income** (`avg monthly income - committed monthly burn`).

2. **New dbt Gold Model: `gold.mrt_spending_alerts`**
   - Unions clean, deterministic SQL-generated insights with columns `(alert_id, alert_type, severity, title, detail, metric_value, reference_date)`:
     - **`category_spike`**: Latest complete month spend in a category exceeds its prior 6-month average by **>= 25%** and **>= £50**.
     - **`possible_duplicate`**: Two expenses with the same `merchant_name`, `source_system`, and exact `amount_gbp` within **2 days** of each other (excluding known multi-tap transport like `TFL`).
     - **`price_creep`**: Surfaced directly from `mrt_recurring_bills` where `has_price_increase = true`.
     - **`isa_tax_year_countdown`**: Days remaining until **5 April** UK tax-year cutoff alongside remaining £4,000 LISA and £20,000 ISA allowances from `mrt_house_deposit_tracker`.

3. **dbt Data Quality Tests**:
   - Schema tests (`unique`, `not_null`, `accepted_values` on `cadence`, `alert_type`, `severity`) in `_gold__models.yml`.
   - Singular test `assert_recurring_bills_positive_costs.sql` verifying `estimated_monthly_cost_gbp > 0` and `estimated_annual_cost_gbp >= estimated_monthly_cost_gbp`.

4. **PyHAT UI Surfaces**:
   - **Overview Insights Strip**: Compact, dismissible/collapsible 1-to-3 line editorial alert bar above the cashflow charts (zero flashy banner clutter).
   - **Recurring Tab**: Clean summary cards (`Committed monthly bills`, `Annualized total`, `Active recurring merchants`, `Price increases flagged`) + sortable table of detected recurring commitments with next expected charge date.

### Out of Scope
- Push notifications / email alerts (can be added later via cron/automation).
- Manual calendar editing of expected bill due dates.

---

## 3. Acceptance Criteria & Test Plan

- [ ] `dbt run` builds `gold.mrt_recurring_bills` and `gold.mrt_spending_alerts` cleanly in `<1s` on both Demo and Private datasets.
- [ ] All existing 83 dbt tests + new schema/singular tests pass with 0 warnings in both Demo and Private modes.
- [ ] Demo data reliably detects recurring subscriptions/bills (`PUREGYM`, `SPOTIFY`, `NETFLIX`, `OPENRENT`, `COUNCIL TAX`, `HYPEROPTIC`, `VOXI`) and produces at least the `isa_tax_year_countdown` alert.
- [ ] Recurring tab and Overview insights strip render cleanly with zero console errors and pass `scripts/ci_smoke_test.py`.
