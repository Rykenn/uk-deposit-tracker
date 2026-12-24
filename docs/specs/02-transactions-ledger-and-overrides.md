# Spec 02: Searchable Transactions Ledger & Per-Transaction OLTP Overrides

- **Branch:** `feat/transactions-ledger`
- **Depends on:** Spec 01 (`feat/sidebar-layout`)
- **Layers touched:** Bronze/Silver metadata (`raw_amex_transactions`, `stg_amex`), SQLite OLTP (`app/oltp.py`), Hybrid Serving (`app/services.py`), PyHAT (`app/main.py`, templates)

---

## 1. Problem & Goal

Mint's daily workhorse screen is a fast, searchable transaction ledger where you can inspect any transaction and handle one-off exceptions cleanly. Currently:
- Overview only shows the latest 30 transactions with no search or filters.
- Classification works solely via keyword rules, which breaks for multi-purpose merchants (e.g., an Amazon purchase that was a birthday gift vs. household supplies, or a one-off work expense that was reimbursed and shouldn't count against your budget).
- Raw Amex `Extended Details` (useful for foreign currency spend or merchant details) isn't exposed in the UI.

**Goal:** Build a dedicated **Transactions** view with live HTMX search/filtering and a right-hand slide-over drawer backed by a new SQLite OLTP `app_tx_overrides` table for single-transaction overrides, notes, tags, and budget exclusions.

---

## 2. Scope

### In Scope
1. **OLAP Metadata Enrichment (optional raw detail carry-through)**:
   - Carry `raw_extended_details` (optional, blank in demo CSV) through `raw_amex_transactions` → `stg_amex` → `int_unified_transactions` (as `merchant_details`).
2. **SQLite OLTP Table (`app_tx_overrides`)**:
   ```sql
   CREATE TABLE IF NOT EXISTS app_tx_overrides (
       transaction_id TEXT PRIMARY KEY,
       category_override TEXT,            -- NULL means inherit rule/default category
       note TEXT NOT NULL DEFAULT '',
       tags TEXT NOT NULL DEFAULT '',     -- comma-separated tags, e.g. 'holiday,reimbursable'
       exclude_from_budget INTEGER NOT NULL DEFAULT 0,
       updated_at TEXT NOT NULL
   );
   ```
3. **Hybrid Serving Precedence (`v_live_transactions` in `app/services.py`)**:
   - Hydrate `oltp_tx_overrides` into the in-memory DuckDB serving session (`<5ms`).
   - Category precedence becomes:
     1. **Per-transaction OLTP override** (`app_tx_overrides.category_override`) — highest priority!
     2. Income detection (`DIRECT_CREDIT`, `NOSTRO_DEPOSIT`, Starling `INCOME`, `income` rule)
     3. Amex `Fuel` / `Parking` → `transport`
     4. Keyword rules (`app_category_rules` + `seeds.category_rules`, with blanket `paypal` demoted to fallback `9000`)
     5. Amex source category fallbacks (`Groceries`, `Restaurants`, `Bars & Cafés`, `Travel-*`)
     6. `uncategorised`
   - Transactions with `exclude_from_budget = 1` remain visible in the ledger (clearly muted/badged `Excluded`), and are omitted from category budget totals and active spend calculations.
4. **Transactions View & Slide-Over Drawer (HTMX + Alpine)**:
   - Live search input (`hx-get="/partials/transactions"`, `hx-trigger="input changed delay:250ms, change"`).
   - Filters: **Month** (`All` or `YYYY-MM`), **Account** (`All`, `Starling`, `Amex`), **Category** (all built-in + custom + `uncategorised`), **Status** (`All`, `Uncategorised only`, `Overridden`, `Excluded`).
   - Pagination / "Load more" (`limit=50`, `offset`).
   - Clicking any row opens a right-hand **Slide-Over Detail Drawer** (`GET /partials/transactions/{transaction_id}`) showing:
     - Clean merchant name, date, amount, account, payment type, raw `reference`, `source_category`, and `merchant_details`.
     - **Option A — Override this transaction only** (`POST /transactions/{transaction_id}/override`): change category, add note/tags, toggle `Exclude from budget`. Commits to SQLite OLTP in `<10ms` and refreshes both the table row and KPIs.
     - **Option B — Create keyword rule for all matching** (`POST /rules/add`): quick keyword rule form pre-filled with the merchant keyword.
   - Clicking a category in **Overview** or **Budgeting** cross-filters directly into `#transactions` for that category.

### Out of Scope
- Splitting a single transaction into multiple line items (can be a future Spec 02b).
- Modifying raw Starling/Amex source files.

---

## 3. API & HTMX Endpoints

| Method & Path | Purpose | HTMX Target / Trigger |
| :--- | :--- | :--- |
| `GET /partials/transactions` | Filtered, paginated transaction table (`q`, `month`, `source`, `category`, `only_uncategorised`, `page`) | `#transactions-table` |
| `GET /partials/transactions/{tx_id}` | Slide-over detail drawer for one transaction | `#tx-drawer-body` |
| `POST /transactions/{tx_id}/override` | Upsert single-tx category, note, tags, `exclude_from_budget` in SQLite OLTP | Swaps drawer + `HX-Trigger: refreshTransactions, refreshKpis` |
| `POST /transactions/{tx_id}/override/clear` | Reset transaction back to rule-based classification | Swaps drawer + `HX-Trigger: refreshTransactions, refreshKpis` |

---

## 4. Acceptance Criteria & Test Plan

- [ ] Search and filter combinations return accurate rows from `v_live_transactions` in `<100ms`.
- [ ] Overriding a single transaction's category overrides *only* that `transaction_id` without altering other transactions from the same merchant.
- [ ] Marking a transaction `exclude_from_budget = true` removes its amount from Budgeting actuals while keeping it inspectable in the ledger.
- [ ] All overrides persist across `uvicorn` restarts in git-ignored `data/private/app_oltp.db`.
- [ ] Add assertions to `scripts/ci_smoke_test.py` testing `GET /partials/transactions`, single-tx override CRUD, and budget exclusion math.
- [ ] `dbt run` + `dbt test` pass cleanly on both Demo and Private modes.
