# Spec 05: Flexible Account Registry & Full Net Worth Tracker

- **Branch:** `feat/flexible-accounts`
- **Depends on:** Spec 01 (`feat/sidebar-layout`)
- **Layers touched:** SQLite OLTP (`app/oltp.py`), OLAP dbt (`stg_account_snapshots`, `mrt_house_deposit_tracker`, `mrt_total_net_worth`), Serving (`app/services.py`), PyHAT (`app/main.py`, templates)

---

## 1. Problem & Goal

Right now, account snapshots are hardcoded to three specific UK accounts (`tembo_lisa`, `t212_cash_isa`, `t212_stocks_isa`). While that's ideal for the initial deposit tracker, a true Mint-style net worth view — and a truly generalizable open-source repo — should let anyone add or manage **any** accounts:
- Additional deposit-eligible accounts (e.g., **Starling Safe Space**, **NS&I Premium Bonds**, **Easy-Access Cash Savings**)
- Long-term assets (e.g., **Workplace Pension**, **SIPP**, **General Investment Account**)
- Liabilities (e.g., **UK Student Loan**, **0% Credit Card Balance**, **Car Finance**)

**Goal:** Introduce a dynamic `app_accounts` registry in SQLite OLTP and generalize the dbt snapshots & net worth marts so **Net Worth = Total Assets − Total Liabilities**, while **House Deposit Fund** still strictly tracks only `is_house_deposit_eligible = true` accounts.

---

## 2. Scope

### In Scope
1. **SQLite OLTP Table (`app_accounts`)**:
   ```sql
   CREATE TABLE IF NOT EXISTS app_accounts (
       account_name TEXT PRIMARY KEY,           -- slug, e.g. 'tembo_lisa', 'workplace_pension'
       display_name TEXT NOT NULL,              -- e.g. 'Tembo LISA', 'Workplace Pension'
       account_type TEXT NOT NULL,              -- 'LISA', 'Cash ISA', 'Stocks & Shares ISA', 'Savings', 'Pension', 'Liability'
       asset_class TEXT NOT NULL DEFAULT 'asset', -- 'asset' | 'liability'
       is_house_deposit_eligible INTEGER NOT NULL DEFAULT 0,
       is_active INTEGER NOT NULL DEFAULT 1,
       created_at TEXT NOT NULL
   );
   ```
   - Pre-seeded automatically with the 3 default accounts (`tembo_lisa`, `t212_cash_isa`, `t212_stocks_isa`) so existing setups work identically out of the box.
2. **Dynamic Balance Snapshot Logger (`partials/snapshots_table.html`)**:
   - Dynamically renders an input field for **every active account** in `app_accounts` (grouped cleanly into *House Deposit Eligible*, *Long-Term Assets*, and *Liabilities*).
   - Includes an inline **"Add account"** form (`POST /accounts/add`) and archive toggle (`POST /accounts/{name}/toggle`).
3. **Generalized dbt Models (`dbt_project/models/`)**:
   - Add optional `asset_class` column (`'asset'` default, `'liability'` for debts) to `stg_account_snapshots.sql`.
   - `mrt_house_deposit_tracker.sql`: continues summing **only** `is_house_deposit_eligible = true and asset_class = 'asset'`, keeping `tembo_lisa_balance_gbp` and `t212_cash_isa_balance_gbp` plus `other_deposit_eligible_gbp` so existing downstream models & tests stay backwards-compatible.
   - `mrt_total_net_worth.sql`: reports `house_deposit_fund_gbp`, `long_term_investments_gbp` (all non-deposit assets), `total_assets_gbp`, `total_liabilities_gbp`, and `total_net_worth_gbp = total_assets_gbp - total_liabilities_gbp`.
   - Update `seeds/_seeds__models.yml` `accepted_values` tests so the demo seed stays strictly validated while private custom accounts flow freely through `stg_account_snapshots`.
4. **Overview & Net Worth Card Updates**:
   - Net Worth KPI card shows Assets vs. Liabilities when liabilities > £0 (stays clean and minimal when liabilities = £0).

### Out of Scope
- Automated API connectors for pensions or brokers (manual monthly snapshot entry in the UI covers all non-Starling accounts cleanly).

---

## 3. API & HTMX Endpoints

| Method & Path | Purpose | HTMX Target |
| :--- | :--- | :--- |
| `POST /accounts/add` | Register a new asset or liability account in SQLite OLTP | `#snapshots-section` |
| `POST /accounts/{account_name}/archive` | Hide an account from future snapshot forms while preserving historical rows | `#snapshots-section` |
| `POST /actions/snapshots` | Updated to dynamically accept `balance_<account_name>` for all active accounts | `#snapshots-section` + `HX-Trigger: refreshKpis` |

---

## 4. Acceptance Criteria & Test Plan

- [ ] Existing 3-account `data/private/app_oltp.db` migrates seamlessly with zero data loss.
- [ ] Adding a custom asset (e.g. `Workplace Pension`) increases `long_term_investments_gbp` and `total_net_worth_gbp` without affecting `house_deposit_balance_gbp`.
- [ ] Adding a liability (e.g. `Car Finance`) reduces `total_net_worth_gbp` (`assets - liabilities`) without affecting `house_deposit_balance_gbp`.
- [ ] `assert_deposit_tracker_excludes_ineligible_accounts.sql` and all dbt tests continue to pass on both Demo and Private datasets.
- [ ] `scripts/ci_smoke_test.py` tests custom account creation, snapshot logging, and net worth arithmetic.
