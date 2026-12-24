# uk-deposit-tracker

[![CI](https://github.com/Rykenn/uk-deposit-tracker/actions/workflows/ci.yml/badge.svg)](https://github.com/Rykenn/uk-deposit-tracker/actions/workflows/ci.yml)

A local-first **Personal Finance Lakehouse** built with **Python 3.14**, **uv**, **DuckDB**, and **dbt 2.0 (`dbt-oss`)** to track UK active spending, ISA/LISA tax-year allowances, total net worth, and house deposit velocity — designed to be showcased publicly with **zero real personal data**.

> **dbt 2.0 Note:** dbt 2.0 (`dbt-oss`, the Apache 2.0 open-source Rust engine succeeding legacy `dbt-core` 1.x) ships with a **built-in DuckDB adapter** via ADBC, so no separate `dbt-duckdb` plugin is required.

---

## Architecture (Hybrid OLAP Lakehouse + OLTP Operational Store)

Designed as a local-first mirror of a production **Databricks Apps + Lakebase (OLTP) on top of Lakehouse (OLAP)** architecture:

```text
  BATCH ELT (OLAP — DuckDB + dbt 2.0)                  INTERACTIVE APP STATE (OLTP — SQLite)
  ───────────────────────────────────                  ─────────────────────────────────────
  Starling Bank API v2 (JSON)  +  UK Amex CSV          Budgets, Custom Categories, Multi-Property
  [scripts/fetch_starling.py]     [data/private/]      Goals, Merchant Rules, Live Balance Snapshots
               │                         │                               │
               ▼                         ▼                               ▼
  ┌───────────────────────────────────────────────┐    ┌─────────────────────────────────────────┐
  │ BRONZE  raw_starling_transactions             │    │ SQLite OLTP Store                       │
  │         raw_amex_transactions                 │    │ data/{mode}/app_oltp.db (WAL mode)      │
  ├───────────────────────────────────────────────┤    │   app_categories   app_budgets          │
  │ SILVER  stg_starling, stg_amex (sign-flipped) │    │   app_goals        app_category_rules   │
  │         stg_account_snapshots, int_transfers  │    │   app_account_snapshots                 │
  │         int_unified_transactions              │    └────────────────────┬────────────────────┘
  ├───────────────────────────────────────────────┤                         │
  │ GOLD    fct_monthly_cashflow                  │                         │ (<5ms ACID writes;
  │         fct_monthly_transfers                 │                         │  flushed to dbt on
  │         mrt_house_deposit_tracker / _velocity │                         │  batch ELT runs)
  │         mrt_total_net_worth                   │                         │
  └──────────────────────┬────────────────────────┘                         │
                         │ (READ_ONLY attach)                               │ (live temp-table overlay)
                         └────────────────────────┬─────────────────────────┘
                                                  ▼
                         ┌──────────────────────────────────────────────────┐
                         │ PyHAT Serving App (FastAPI + HTMX + Alpine.js)   │
                         │ Hybrid DuckDB in-memory serving query (<10ms)    │
                         └──────────────────────────────────────────────────┘
```

### Key Design Principles

0. **Clean OLTP vs. OLAP Separation**: Interactive UI writes (editing budgets, creating custom categories, adding property goals, mapping merchant rules, logging live balances) commit in `<5ms` to **SQLite (`app_oltp.db`)** and overlay the read-only DuckDB Lakehouse live at query time — never blocking UI clicks on a batch dbt subprocess. **dbt 2.0** runs strictly at the batch ELT boundary (Starling API sync, Amex CSV upload, CLI, or explicit batch materialization) to build canonical Bronze/Silver/Gold tables and enforce all 83 data quality contracts.

1. **Privacy by Default**: Real Starling/Amex files live in `data/private/`, which is git-ignored (`data/private/*`). Local DuckDB files (`*.duckdb`) and `.env` secrets are also git-ignored. By default, dbt reads from deterministic synthetic data in `data/demo/`.
2. **Sign Normalization**: UK American Express CSV exports record charges as positive numbers and payments/refunds as negative numbers. `silver.stg_amex` flips Amex signs (`-1 * raw_amount_gbp`) so expenses are consistently negative across Starling and Amex, verified by both schema (`accepted_values`) and singular dbt tests.
3. **Transfer Isolation (Zero Double-Counting)**: `silver.int_unified_transactions` explicitly tags and excludes:
   - Starling → **Amex** bill repayments (plus the matching Amex `PAYMENT RECEIVED` credit leg)
   - Starling internal **Savings Space** transfers
   - Starling → **Tembo** (Lifetime ISA contributions)
   - Starling → **Trading 212** (Cash ISA & Stocks & Shares ISA contributions)

   Instead of inflating monthly spending in `gold.fct_monthly_cashflow`, those movements are routed to `gold.fct_monthly_transfers`.
4. **House Deposit vs. Long-Term Investments Separation**: Monthly balance snapshots (`dbt_project/seeds/account_snapshots.csv`) tag each account with `is_house_deposit_eligible`:
   - `tembo_lisa` (`LISA`, eligible = `true`)
   - `t212_cash_isa` (`Cash ISA`, eligible = `true`)
   - `t212_stocks_isa` (`Stocks & Shares ISA`, eligible = `false`)

   `gold.mrt_house_deposit_tracker` and `gold.mrt_house_deposit_velocity` only count eligible deposit funds against the **£35,000** and **£63,750** targets, while `gold.mrt_total_net_worth` reports the full split between `house_deposit_fund_gbp` and `long_term_investments_gbp`.
5. **UK Tax-Year Allowance Tracking (6 April – 5 April)**: A reusable macro (`uk_tax_year`) assigns exact UK tax years (`YYYY/YY`) down to the transaction date, tracking remaining **£4,000 LISA** and **£20,000 total ISA** allowances for each snapshot.

---

## Project Structure

```text
uk-deposit-tracker/
├── .env.example                           # Environment variable template (STARLING_PAT, DBT_DATA_DIR)
├── .gitignore                             # Ignores data/private/*, *.duckdb, .env, dbt target/
├── .python-version                        # Pinned Python 3.14 managed automatically by uv
├── pyproject.toml                         # uv project configuration (dbt-oss 2.0, duckdb, requests)
├── uv.lock                                # Reproducible uv dependency lockfile
├── data/
│   ├── demo/                              # Synthetic UK demo data (safe for public showcase)
│   └── private/                           # Git-ignored folder for real Starling/Amex exports
├── scripts/
│   ├── generate_demo_data.py              # Generates 12 months of synthetic UK Starling + Amex data
│   └── fetch_starling.py                  # Read-only Starling API v2 client using STARLING_PAT
└── dbt_project/
    ├── dbt_project.yml                    # dbt 2.0 medallion configuration & target variables
    ├── profiles.yml                       # Local DuckDB connection profile (native dbt 2.0 adapter)
    ├── macros/
    │   ├── classify_transfer.sql          # Single-source-of-truth transfer tagging rules
    │   ├── generate_schema_name.sql       # Clean bronze / silver / gold / seeds schema naming
    │   └── uk_tax_year.sql                # Exact UK tax year (6 Apr - 5 Apr) macro
    ├── seeds/
    │   ├── category_rules.csv             # UK merchant keyword-to-category mapping
    │   ├── account_snapshots.csv          # Monthly ISA/LISA balance snapshots
    │   └── _seeds__models.yml             # Seed schema types & data quality tests
    ├── models/
    │   ├── bronze/                        # Raw CSV/JSON ingestion into DuckDB tables
    │   ├── silver/                        # Staging, sign normalization, transfer & cashflow models
    │   └── gold/                          # Monthly facts & house deposit / net worth marts
    └── tests/                             # Singular data quality assertions
```

---

## Quickstart (Demo Mode — Zero Personal Data)

### 1. Provision Python 3.14 and install dependencies with `uv`

Install [`uv`](https://docs.astral.sh/uv/getting-started/installation/) if you don't already have it, then sync the environment (this automatically downloads Python 3.14 per `.python-version`, creates `.venv`, and installs `dbt-oss` 2.0 and `duckdb`):

```bash
uv sync
```

### 2. Generate 12 months of synthetic UK transactions

```bash
uv run python scripts/generate_demo_data.py
```

This creates deterministic synthetic files in `data/demo/`:
- `data/demo/starling_transactions.json`
- `data/demo/amex_transactions.csv`

### 3. Run the dbt 2.0 + DuckDB medallion pipeline

```bash
cd dbt_project
uv run dbt seed --profiles-dir .
uv run dbt run --profiles-dir .
uv run dbt test --profiles-dir .
```

### 4. Launch the PyHAT Web Dashboard (FastAPI + HTMX + Alpine.js + Tailwind + Chart.js)

```bash
uv run uvicorn app.main:app --reload
```

Open `http://127.0.0.1:8000` to view:
- **Overview**: Eligible deposit fund vs. net worth split, UK ISA/LISA allowances, active monthly cashflow, category mix, and excluded transfers.
- **Goals & Forecast**: Multi-property house goal matrix (10% & 15% deposit tiers + buying fees + UK FTB Stamp Duty + post-exchange cash cushion) and a goal-independent compounding time-horizon forecaster.
- **Budgeting & Rules**: Editable monthly category budgets and one-click triage for uncategorised merchants (saved to git-ignored `data/private/custom_category_rules.csv` in Private Mode).
- **Data & Sync**: Live account balance snapshot form, Amex CSV upload, Demo/Private toggle, and an on-demand Starling API + dbt 2.0 rebuild button.

---

## Switching to Your Real Private Data

1. Copy `.env.example` to `.env` and set a **read-only** Starling Bank Personal Access Token (`STARLING_PAT`) from [developer.starlingbank.com](https://developer.starlingbank.com/) with scopes `account:read`, `balance:read`, `transaction:read`, and `savings-goal:read`.
2. Pull your settled Starling transactions into the git-ignored `data/private/` directory:
   ```bash
   uv run python scripts/fetch_starling.py --from-date 2026-01-01 --to-date 2026-12-31
   ```
3. Export your UK Amex CSV statement(s) to `data/private/*amex*.csv` (e.g. `data/private/2026_amex_transactions.csv`) and record your real ISA/LISA balances in `data/private/account_snapshots.csv`.
4. Run dbt pointed at `data/private`:
   ```bash
   cd dbt_project
   uv run dbt run --profiles-dir . --vars '{"data_dir": "../data/private"}'
   uv run dbt test --profiles-dir . --vars '{"data_dir": "../data/private"}'
   ```

---

## Data Quality Tests

Running `dbt test --profiles-dir .` executes schema and singular tests across all layers:

- **Uniqueness & Completeness**: `unique` and `not_null` on `transaction_id`, `snapshot_date`, `month_start`, and `amount_gbp` across bronze, silver, and gold models.
- **Amex Sign-Flip Verification**:
  - Schema test: `accepted_values` on `stg_amex.amex_sign_check` (`["valid"]`).
  - Singular test: `assert_amex_charges_are_negative.sql` confirms every positive raw Amex charge becomes negative (`amount_gbp = -1 * raw_amount_gbp`).
- **Transfer Leakage Protection**: `assert_no_excluded_transfers_in_unified.sql` verifies zero Amex repayments, internal Savings Space transfers, Tembo transfers, or Trading 212 transfers enter `silver.int_unified_transactions`.
- **Deposit Eligibility Integrity**: `assert_deposit_tracker_excludes_ineligible_accounts.sql` ensures `gold.mrt_house_deposit_tracker` strictly sums `is_house_deposit_eligible = true` accounts.
- **UK ISA/LISA Allowance Bounds**: `assert_isa_allowances_within_bounds.sql` verifies remaining £4,000 LISA and £20,000 ISA allowances remain within valid statutory limits.

---

## Example DuckDB Queries

```sql
-- Latest House Deposit Progress & Remaining UK Tax-Year Allowances
select
    snapshot_date,
    uk_tax_year,
    house_deposit_balance_gbp,
    pct_to_35k,
    pct_to_63750,
    lisa_allowance_remaining_gbp,
    total_isa_allowance_remaining_gbp
from gold.mrt_house_deposit_tracker
order by snapshot_date desc
limit 3;

-- Total Net Worth Split: House Deposit Fund vs. Long-Term Investments
select
    snapshot_date,
    house_deposit_fund_gbp,
    long_term_investments_gbp,
    total_net_worth_gbp,
    house_deposit_share_pct,
    long_term_investments_share_pct
from gold.mrt_total_net_worth
order by snapshot_date desc
limit 3;
```

---

## Roadmap & Feature Specs

Planned Mint-inspired features are documented as branch-ready specs in [`docs/specs/`](docs/specs/README.md):

1. [Spec 01 — Sidebar Layout & Page Context Headers](docs/specs/01-sidebar-layout-and-page-headers.md) (`feat/sidebar-layout`)
2. [Spec 02 — Searchable Transactions Ledger & Per-Transaction OLTP Overrides](docs/specs/02-transactions-ledger-and-overrides.md) (`feat/transactions-ledger`)
3. [Spec 03 — Rollover Budgets (Sinking Funds) & Monthly Pacing](docs/specs/03-rollover-budgets-and-monthly-pacing.md) (`feat/rollover-budgets`)
4. [Spec 04 — Recurring Bills Detector & Spending Alerts (dbt Gold Marts)](docs/specs/04-recurring-bills-and-spending-alerts.md) (`feat/recurring-bills-alerts`)
5. [Spec 05 — Flexible Account Registry & Full Net Worth Tracker](docs/specs/05-flexible-accounts-and-net-worth.md) (`feat/flexible-accounts`)

