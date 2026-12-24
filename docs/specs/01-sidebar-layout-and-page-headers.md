# Spec 01: Slim Left Sidebar Navigation & Page-Specific Context Headers

- **Branch:** `feat/sidebar-layout`
- **Depends on:** None (foundation for Specs 02–05)
- **Layers touched:** PyHAT UI (`app/templates/`, minor route support in `app/main.py`)

---

## 1. Problem & Goal

Currently, the app uses a top horizontal tab bar and renders the 4 Overview KPI cards identically at the top of every tab (`Overview`, `Goals & Forecast`, `Budgeting`, `Data & Sync`). As we add **Transactions** and **Recurring** views, top tabs will crowd horizontally and repeating the 4 KPI cards on every screen wastes vertical space.

**Goal:** Move to a calm, understated left-sidebar application shell (inspired by Monarch Money / Linear light mode) with focused, page-specific context headers while preserving our flat warm-neutral (`#F8F8F6` / `#FFFFFF` / `#14532D`) editorial aesthetic.

---

## 2. Scope

### In Scope
- Fixed `224px` (`w-56`) left sidebar on desktop (`md:flex`), collapsing cleanly into a top mobile bar + slide-out Alpine.js drawer on small screens.
- Sidebar sections:
  - **Brand header**: Quiet wordmark (`Deposit Tracker`) + active tax year subtitle (`UK FY 2026/27`).
  - **Primary nav items** with clean 16px inline SVG outline icons (no emoji):
    - `Overview`
    - `Transactions` *(placeholder route/section ready for Spec 02, or shows current recent transactions until Spec 02 lands)*
    - `Budgeting`
    - `Goals & Forecast`
    - `Data & Sync`
  - **Sidebar footer** (pinned to bottom):
    - Compact **Demo / Private** dataset switcher.
    - Live **OLTP sync status** (`partials/sync_badge.html`) showing either a subtle green dot (`Warehouse synced`) or amber pill (`N pending sync`) with one-click jump to `Data & Sync`.
- **Page-specific headers**:
  - Render the 4 KPI cards (`partials/kpi_cards.html`) **only on Overview**.
  - On **Budgeting**, open with a compact header showing total monthly budget, 3m average spend, and remaining monthly headroom.
  - On **Goals & Forecast**, open with a compact header showing current eligible House Deposit Fund, Total Net Worth, and next milestone target.
  - On **Data & Sync**, open with a compact header showing last warehouse sync timestamp, active mode, and source date coverage.
- **URL hash persistence** (`#overview`, `#transactions`, `#budgeting`, `#goals`, `#data`) and clean active-state styling (`bg-neutral-100 text-ink font-medium` with subtle left accent indicator).

### Out of Scope
- Changing DuckDB/dbt schemas or SQLite OLTP tables.
- Full transaction search/filtering/override drawer (handled in Spec 02).

---

## 3. UI & Technical Specification

- **Shell Layout (`app/templates/index.html`)**:
  - Outer flex container: `min-h-screen flex bg-canvas`.
  - Desktop sidebar: `hidden md:flex md:w-56 md:flex-col md:fixed md:inset-y-0 bg-white border-r border-neutral-200`.
  - Main content column: `flex-1 md:pl-56 flex flex-col min-w-0`.
  - Inner page container: `max-w-6xl w-full mx-auto px-4 sm:px-6 lg:px-8 py-6`.
- **HTMX / Alpine Behavior**:
  - `mobileNavOpen: false` in `depositApp()` for mobile sidebar toggle; `setTab(name)` closes mobile drawer automatically.
  - Clicking a category slice in the Overview Spending Breakdown doughnut jumps to `#budgeting` (and in Spec 02, jumps to `#transactions` pre-filtered to that category).
  - `#oltp-sync-badge` remains triggered on `refreshKpis from:body` so batch dbt rebuilds auto-clear the sidebar indicator cleanly.

---

## 4. Acceptance Criteria & Test Plan

- [ ] Desktop (`>= 768px`) displays a fixed left sidebar with all nav items, bottom Dataset toggle, and live OLTP sync indicator.
- [ ] Mobile (`< 768px`) collapses sidebar behind a clean Menu button drawer with backdrop click-to-close.
- [ ] 4 KPI cards appear on **Overview** only; other tabs display focused page headers without redundant KPI clutter.
- [ ] Switching tabs updates the URL hash and resizes/renders Chart.js canvases cleanly with zero console errors.
- [ ] `scripts/ci_smoke_test.py` passes `200 OK` on `/`, `/partials/kpis`, `/partials/goals`, `/partials/sync-badge`, and `/api/forecast`.
- [ ] `dbt test` passes `83/83` in Demo Mode; zero private files tracked.
