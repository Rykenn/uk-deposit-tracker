# Feature Specifications & Roadmap

This directory holds implementation specs for evolving **`uk-deposit-tracker`** from a deposit tracker into a personal Mint-style UK finance app built on a **Hybrid OLAP (DuckDB + dbt 2.0) + OLTP (SQLite) + PyHAT** architecture.

Each spec is scoped to be implemented on its own feature branch, verified by GitHub Actions CI (`dbt test` + `scripts/ci_smoke_test.py`), and merged via Pull Request.

---

## Implementation Order

| # | Spec | Branch Name | Primary Layers | Status |
| :- | :--- | :--- | :--- | :--- |
| 01 | [Sidebar Layout & Page Context Headers](01-sidebar-layout-and-page-headers.md) | `feat/sidebar-layout` | PyHAT UI | Implemented |
| 02 | [Transactions Ledger & Per-Transaction Overrides](02-transactions-ledger-and-overrides.md) | `feat/transactions-ledger` | OLTP + Serving + PyHAT | Implemented |
| 03 | [Rollover Budgets & Monthly Pacing](03-rollover-budgets-and-monthly-pacing.md) | `feat/rollover-budgets` | OLTP + Serving + PyHAT | Implemented |
| 04 | [Recurring Bills & Spending Alerts](04-recurring-bills-and-spending-alerts.md) | `feat/recurring-bills-alerts` | OLAP (dbt Gold) + PyHAT | Implemented |
| 05 | [Flexible Accounts & Full Net Worth Registry](05-flexible-accounts-and-net-worth.md) | `feat/flexible-accounts` | OLTP + OLAP (dbt) + PyHAT | Implemented |

### Future Options (Backlog)
- **Live Balance Sync (`Starling Spaces` + `Trading 212 S&S ISA Personal API`)**: Auto-populate Starling current account/Savings Space balances using the existing Starling token and Trading 212 S&S ISA balance via `GET /api/v0/equity/account/summary` (HTTP Basic Auth).

---

## Git Branching & PR Workflow

1. Start every spec from an up-to-date `main`:
   ```bash
   git checkout main
   git pull origin main
   git checkout -b feat/<spec-branch-name>
   ```
2. Keep commits focused and verify **zero private data** is staged (`git status --short --ignored`).
3. Run the local pre-PR verification checklist before pushing:
   ```bash
   # Demo mode dbt pipeline (matches GitHub Actions CI)
   cd dbt_project
   DBT_DATA_DIR=../data/demo uv run dbt seed --profiles-dir .
   DBT_DATA_DIR=../data/demo uv run dbt run --profiles-dir .
   DBT_DATA_DIR=../data/demo uv run dbt test --profiles-dir .
   cd ..
   uv run python scripts/ci_smoke_test.py
   ```
4. Push the branch, open a Pull Request referencing the spec number, verify GitHub Actions CI turns green, and squash/merge into `main`.
