"""Hybrid OLAP (DuckDB + dbt 2.0) + OLTP (SQLite) serving layer and batch ELT runner.

Architecture mirrors Databricks Apps + Lakebase (OLTP) over Lakehouse (OLAP):
- OLAP Warehouse (`data/uk_deposit_tracker.duckdb`): canonical Bronze/Silver/Gold
  tables built strictly by batch dbt 2.0 ELT runs with 83 data quality tests.
- OLTP Operational Store (`data/{mode}/app_oltp.db`): low-latency SQLite store
  for interactive app state (budgets, custom categories, property goal scenarios,
  merchant rule overrides, and live account balance snapshots).
- Serving Layer (`get_dashboard_data`): attaches the DuckDB warehouse read-only
  and overlays live SQLite OLTP rules & snapshots in <10ms at query time.
"""

from __future__ import annotations

import calendar
import csv
import io
import os
import re
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import duckdb

from app import oltp

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
DEMO_DATA_DIR = DATA_DIR / "demo"
PRIVATE_DATA_DIR = DATA_DIR / "private"
DBT_PROJECT_DIR = PROJECT_ROOT / "dbt_project"
DUCKDB_PATH = DATA_DIR / "uk_deposit_tracker.duckdb"


def has_private_data() -> bool:
    return (
        (PRIVATE_DATA_DIR / "starling_transactions.json").exists()
        and any(PRIVATE_DATA_DIR.glob("*amex*.csv"))
        and (
            (PRIVATE_DATA_DIR / "account_snapshots.csv").exists()
            or (PRIVATE_DATA_DIR / "app_oltp.db").exists()
        )
    )


def default_mode() -> str:
    return "private" if has_private_data() else "demo"


def mode_data_dir(mode: str) -> Path:
    return oltp.mode_data_dir(mode)


def dbt_data_dir_var(mode: str) -> str:
    return "../data/private" if mode == "private" else "../data/demo"


def _dbt_executable() -> str:
    venv_dbt = PROJECT_ROOT / ".venv" / "Scripts" / "dbt.exe"
    if venv_dbt.exists():
        return str(venv_dbt)
    venv_dbt_posix = PROJECT_ROOT / ".venv" / "bin" / "dbt"
    if venv_dbt_posix.exists():
        return str(venv_dbt_posix)
    return "dbt"


# ---------------------------------------------------------------------------
# Financial Domain Calculations (UK FTB SDLT, Compounding Forecaster, Goals)
# ---------------------------------------------------------------------------


def calculate_uk_ftb_sdlt(property_price_gbp: float) -> float:
    """Estimate England/NI First-Time Buyer Stamp Duty Land Tax (post-April 2025 rates)."""
    price = max(0.0, float(property_price_gbp))
    if price <= 300_000:
        return 0.0
    if price <= 500_000:
        return round((price - 300_000) * 0.05, 2)
    sdlt = 0.0
    bands = [
        (125_000, 0.00),
        (250_000, 0.02),
        (925_000, 0.05),
        (1_500_000, 0.10),
        (float("inf"), 0.12),
    ]
    prev = 0.0
    for cap, rate in bands:
        if price <= prev:
            break
        taxable = min(price, cap) - prev
        sdlt += taxable * rate
        prev = cap
    return round(sdlt, 2)


def add_months(start: date, months: int) -> date:
    month_index = (start.month - 1) + months
    year = start.year + month_index // 12
    month = (month_index % 12) + 1
    day = min(start.day, 28)
    return date(year, month, day)


def simulate_savings_projection(
    starting_balance: float,
    monthly_contribution: float,
    horizon_months: int,
    annual_aer_pct: float = 4.5,
    include_lisa_bonus: bool = True,
) -> dict[str, Any]:
    """Simulate compounding savings balance over a flexible time horizon."""
    horizon = max(1, min(120, int(horizon_months)))
    monthly_rate = max(0.0, float(annual_aer_pct)) / 100.0 / 12.0
    balance = max(0.0, float(starting_balance))
    monthly_add = max(0.0, float(monthly_contribution))
    today = date.today()

    labels: list[str] = [today.strftime("%b %Y")]
    balances: list[float] = [round(balance, 2)]
    total_contributed = 0.0
    total_interest = 0.0
    total_lisa_bonus = 0.0
    lisa_year_contrib = 0.0

    for m in range(1, horizon + 1):
        d = add_months(today, m)
        if d.month == 4:
            lisa_year_contrib = 0.0

        interest = balance * monthly_rate
        total_interest += interest
        balance += interest

        balance += monthly_add
        total_contributed += monthly_add

        if include_lisa_bonus and lisa_year_contrib < 4000.0:
            eligible_for_lisa = min(monthly_add, 4000.0 - lisa_year_contrib)
            bonus = eligible_for_lisa * 0.25
            lisa_year_contrib += eligible_for_lisa
            total_lisa_bonus += bonus
            balance += bonus

        labels.append(d.strftime("%b %Y"))
        balances.append(round(balance, 2))

    return {
        "labels": labels,
        "balances": balances,
        "ending_balance_gbp": round(balance, 2),
        "ending_date": add_months(today, horizon).strftime("%b %Y"),
        "total_contributed_gbp": round(total_contributed, 2),
        "total_interest_gbp": round(total_interest, 2),
        "total_lisa_bonus_gbp": round(total_lisa_bonus, 2),
        "total_growth_gbp": round(balance - starting_balance, 2),
    }


def months_to_reach_target(
    starting_balance: float,
    target_gbp: float,
    monthly_contribution: float,
    annual_aer_pct: float = 4.5,
    include_lisa_bonus: bool = True,
    max_months: int = 180,
) -> tuple[int | None, str | None]:
    if starting_balance >= target_gbp:
        return 0, "Reached"
    if monthly_contribution <= 0 and annual_aer_pct <= 0:
        return None, None

    sim = simulate_savings_projection(
        starting_balance=starting_balance,
        monthly_contribution=monthly_contribution,
        horizon_months=max_months,
        annual_aer_pct=annual_aer_pct,
        include_lisa_bonus=include_lisa_bonus,
    )
    for idx, bal in enumerate(sim["balances"]):
        if bal >= target_gbp:
            return idx, sim["labels"][idx]
    return None, f">{max_months // 12} yrs"


def evaluate_goals(
    goals: list[dict[str, Any]],
    current_deposit_gbp: float,
    monthly_savings_rate: float,
    annual_aer_pct: float = 4.5,
    include_lisa_bonus: bool = True,
) -> list[dict[str, Any]]:
    evaluated: list[dict[str, Any]] = []
    for g in goals:
        price = float(g.get("property_price_gbp", 0))
        base_fees = float(g.get("estimated_fees_gbp", 0))
        include_sdlt = bool(g.get("include_uk_ftb_sdlt", True))
        sdlt = calculate_uk_ftb_sdlt(price) if include_sdlt else 0.0
        buffer_gbp = float(g.get("post_exchange_buffer_gbp", 0))
        tiers_pct = g.get("deposit_tiers_pct") or [10.0, 15.0]
        lisa_eligible = price <= 450_000.0

        tier_results: list[dict[str, Any]] = []
        for pct in sorted(set(float(p) for p in tiers_pct if float(p) > 0)):
            deposit_amt = round(price * (pct / 100.0), 2)
            total_needed = round(deposit_amt + base_fees + sdlt + buffer_gbp, 2)
            remaining = round(max(0.0, total_needed - current_deposit_gbp), 2)
            pct_funded = round(min(100.0, (current_deposit_gbp / total_needed) * 100.0), 1) if total_needed > 0 else 100.0
            raw_pct_funded = round((current_deposit_gbp / total_needed) * 100.0, 1) if total_needed > 0 else 100.0
            months_needed, eta_label = months_to_reach_target(
                starting_balance=current_deposit_gbp,
                target_gbp=total_needed,
                monthly_contribution=monthly_savings_rate,
                annual_aer_pct=annual_aer_pct,
                include_lisa_bonus=include_lisa_bonus and lisa_eligible,
            )
            tier_results.append(
                {
                    "deposit_pct": pct,
                    "deposit_gbp": deposit_amt,
                    "total_cash_needed_gbp": total_needed,
                    "remaining_gbp": remaining,
                    "pct_funded": pct_funded,
                    "raw_pct_funded": raw_pct_funded,
                    "is_reached": remaining == 0.0,
                    "months_needed": months_needed,
                    "eta_label": eta_label,
                }
            )

        evaluated.append(
            {
                "id": g.get("id") or uuid.uuid4().hex[:8],
                "label": g.get("label", "Property Goal"),
                "property_price_gbp": price,
                "estimated_fees_gbp": base_fees,
                "include_uk_ftb_sdlt": include_sdlt,
                "sdlt_gbp": sdlt,
                "post_exchange_buffer_gbp": buffer_gbp,
                "lisa_eligible": lisa_eligible,
                "tiers": tier_results,
            }
        )
    return evaluated


# ---------------------------------------------------------------------------
# OLTP Facade (Instant <5ms SQLite operations — zero dbt subprocesses)
# ---------------------------------------------------------------------------


@dataclass
class ActionResult:
    ok: bool
    title: str
    detail: str = ""
    duration_s: float = 0.0


def load_categories(mode: str) -> list[dict[str, Any]]:
    return oltp.list_categories(mode)


def get_rule_categories(mode: str) -> list[dict[str, str]]:
    opts = [{"key": c["key"], "label": c["label"]} for c in oltp.list_categories(mode) if c["key"] != "uncategorised"]
    opts.append({"key": "income", "label": "Income"})
    return opts


def create_category(mode: str, name: str, monthly_budget: float = 0.0) -> ActionResult:
    ok, msg = oltp.add_category(mode, name=name, monthly_budget=monthly_budget)
    return ActionResult(ok=ok, title=msg)


def delete_category(mode: str, key: str) -> ActionResult:
    ok, msg = oltp.remove_category(mode, key=key)
    return ActionResult(ok=ok, title=msg)


def load_budgets(mode: str) -> dict[str, float]:
    return oltp.get_budgets(mode)


def load_budget_configs(mode: str) -> dict[str, dict[str, Any]]:
    return oltp.get_budget_configs(mode)


def save_budgets(
    mode: str,
    budgets: dict[str, float],
    rollover_flags: dict[str, bool] | None = None,
) -> None:
    oltp.save_budgets(mode, budgets, rollover_flags=rollover_flags)


def compute_budget_pacing(
    categories: list[dict[str, Any]],
    budget_configs: dict[str, dict[str, Any]],
    monthly_category_spend: list[dict[str, Any]],
    all_months_ym: list[str],
    selected_month: str | None = None,
    reference_today: date | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Compute per-category rollover/sinking-fund math and monthly pacing for any YYYY-MM."""
    today = reference_today or date.today()
    sorted_months = sorted(set(all_months_ym))

    if sorted_months:
        if selected_month and selected_month in sorted_months:
            selected_ym = selected_month
        else:
            selected_ym = sorted_months[-1]
        sel_idx = sorted_months.index(selected_ym)
        prev_month = sorted_months[sel_idx - 1] if sel_idx > 0 else None
        next_month = sorted_months[sel_idx + 1] if sel_idx < len(sorted_months) - 1 else None
        prior_months = sorted_months[:sel_idx]
        months_elapsed = sel_idx + 1
        latest_ym = sorted_months[-1]
        recent_3m_ym = set(sorted_months[-3:])
    else:
        selected_ym = (
            selected_month
            if (selected_month and re.match(r"^\d{4}-\d{2}$", selected_month))
            else today.strftime("%Y-%m")
        )
        prev_month = None
        next_month = None
        prior_months = []
        months_elapsed = 1
        latest_ym = selected_ym
        recent_3m_ym = {selected_ym}

    num_recent_months = max(1, len(recent_3m_ym))
    sel_year, sel_month_num = map(int, selected_ym.split("-"))
    days_in_month = calendar.monthrange(sel_year, sel_month_num)[1]
    selected_month_label = datetime(sel_year, sel_month_num, 1).strftime("%B %Y")

    is_current_month = (sel_year == today.year and sel_month_num == today.month)
    is_past_month = (sel_year, sel_month_num) < (today.year, today.month)
    if is_current_month:
        day_of_month = min(today.day, days_in_month)
        calendar_pace_pct = round((day_of_month / days_in_month) * 100.0, 1)
    elif is_past_month:
        day_of_month = days_in_month
        calendar_pace_pct = 100.0
    else:
        day_of_month = 0
        calendar_pace_pct = 0.0

    spend_by_month_cat: dict[tuple[str, str], float] = {}
    cat_3m: dict[str, float] = {}
    cat_ytd: dict[str, float] = {}
    cat_latest: dict[str, float] = {}

    for row in monthly_category_spend:
        ym = str(row["month_start"])[:7]
        cat_k = row["category"]
        amt = float(row["net_spend_gbp"] or 0.0)
        spend_by_month_cat[(ym, cat_k)] = round(spend_by_month_cat.get((ym, cat_k), 0.0) + amt, 2)
        cat_ytd[cat_k] = round(cat_ytd.get(cat_k, 0.0) + amt, 2)
        if ym in recent_3m_ym:
            cat_3m[cat_k] = round(cat_3m.get(cat_k, 0.0) + amt, 2)
        if ym == latest_ym:
            cat_latest[cat_k] = round(cat_latest.get(cat_k, 0.0) + amt, 2)

    budget_rows: list[dict[str, Any]] = []
    total_budget = 0.0
    total_avg_3m = 0.0
    total_latest_month = 0.0
    total_spent_month = 0.0
    rollover_reserve_total = 0.0
    rollover_count = 0

    for cat in categories:
        cat_key = cat["key"]
        cat_label = cat["label"]
        cfg = budget_configs.get(cat_key, {})
        budget_amt = float(cfg.get("monthly_budget_gbp", 0.0))
        is_rollover = bool(cfg.get("is_rollover", False))

        spent_amt = round(spend_by_month_cat.get((selected_ym, cat_key), 0.0), 2)
        latest_amt = round(cat_latest.get(cat_key, 0.0), 2)
        avg_3m_amt = round(cat_3m.get(cat_key, 0.0) / num_recent_months, 2)
        ytd_amt = round(cat_ytd.get(cat_key, 0.0), 2)

        if is_rollover:
            prior_spend = sum(spend_by_month_cat.get((m, cat_key), 0.0) for m in prior_months)
            carry_in_amt = round((months_elapsed - 1) * budget_amt - prior_spend, 2)
            available_amt = round(carry_in_amt + budget_amt, 2)
            remaining_amt = round(available_amt - spent_amt, 2)
            rollover_reserve_total += remaining_amt
            rollover_count += 1
        else:
            carry_in_amt = 0.0
            available_amt = round(budget_amt, 2)
            remaining_amt = round(budget_amt - spent_amt, 2)

        if available_amt > 0:
            pct_used = round((spent_amt / available_amt) * 100.0, 1)
        elif spent_amt > 0 or remaining_amt < 0:
            pct_used = 100.0
        else:
            pct_used = 0.0

        total_budget += budget_amt
        total_avg_3m += avg_3m_amt
        total_latest_month += latest_amt
        total_spent_month += spent_amt

        budget_rows.append(
            {
                "key": cat_key,
                "label": cat_label,
                "builtin": bool(cat.get("builtin", False)),
                "budget_gbp": budget_amt,
                "is_rollover": is_rollover,
                "spent_gbp": spent_amt,
                "latest_month_gbp": latest_amt,
                "avg_3m_gbp": avg_3m_amt,
                "ytd_gbp": ytd_amt,
                "carry_in_gbp": carry_in_amt,
                "available_gbp": available_amt,
                "remaining_gbp": remaining_amt,
                "variance_gbp": remaining_amt,
                "pct_used": pct_used,
                "is_over": remaining_amt < 0,
                "months_elapsed": months_elapsed,
            }
        )

    total_budget = round(total_budget, 2)
    total_avg_3m = round(total_avg_3m, 2)
    total_latest_month = round(total_latest_month, 2)
    total_spent_month = round(total_spent_month, 2)
    safe_to_spend = round(total_budget - total_spent_month, 2)
    pct_spent = (
        round((total_spent_month / total_budget) * 100.0, 1)
        if total_budget > 0
        else (100.0 if total_spent_month > 0 else 0.0)
    )

    if safe_to_spend < 0:
        pacing_status = "Over budget"
        pacing_tone = "danger"
    elif is_current_month:
        if pct_spent <= calendar_pace_pct + 5.0:
            pacing_status = "On pace"
            pacing_tone = "good"
        else:
            pacing_status = "Ahead of pace"
            pacing_tone = "warn"
    else:
        pacing_status = "Under budget"
        pacing_tone = "good"

    budget_totals = {
        "budget": total_budget,
        "avg_3m": total_avg_3m,
        "latest_month": total_latest_month,
        "spent_month": total_spent_month,
        "variance": round(total_budget - total_avg_3m, 2),
        "month_variance": safe_to_spend,
        "rollover_reserve_total": round(rollover_reserve_total, 2),
    }
    budget_pacing = {
        "selected_month": selected_ym,
        "selected_month_label": selected_month_label,
        "prev_month": prev_month,
        "next_month": next_month,
        "total_budget_gbp": total_budget,
        "total_spent_gbp": total_spent_month,
        "safe_to_spend_gbp": safe_to_spend,
        "pct_spent": pct_spent,
        "is_current_month": is_current_month,
        "is_past_month": is_past_month,
        "day_of_month": day_of_month,
        "days_in_month": days_in_month,
        "calendar_pace_pct": calendar_pace_pct,
        "pacing_status": pacing_status,
        "pacing_tone": pacing_tone,
        "rollover_count": rollover_count,
        "rollover_reserve_total_gbp": round(rollover_reserve_total, 2),
    }
    return budget_rows, budget_totals, budget_pacing


def load_goals(mode: str) -> list[dict[str, Any]]:
    return oltp.list_goals(mode)


def add_goal(mode: str, goal: dict[str, Any]) -> None:
    oltp.add_goal(mode, goal)


def delete_goal(mode: str, goal_id: str) -> None:
    oltp.delete_goal(mode, goal_id)


def add_category_rule(mode: str, keyword: str, category: str, priority: int = 5) -> ActionResult:
    t0 = time.perf_counter()
    ok, msg = oltp.upsert_rule(mode, keyword=keyword, category=category, priority=priority)
    return ActionResult(ok=ok, title=msg, duration_s=round(time.perf_counter() - t0, 4))


def delete_category_rule(mode: str, keyword: str) -> ActionResult:
    t0 = time.perf_counter()
    ok, msg = oltp.delete_rule(mode, keyword=keyword)
    return ActionResult(ok=ok, title=msg, duration_s=round(time.perf_counter() - t0, 4))


def list_accounts(mode: str, include_archived: bool = False) -> list[dict[str, Any]]:
    return oltp.list_accounts(mode, include_archived=include_archived)


def add_account(
    mode: str,
    display_name: str,
    account_type: str,
    asset_class: str = "asset",
    is_house_deposit_eligible: bool = False,
) -> ActionResult:
    ok, msg = oltp.add_account(
        mode=mode,
        display_name=display_name,
        account_type=account_type,
        asset_class=asset_class,
        is_house_deposit_eligible=is_house_deposit_eligible,
    )
    return ActionResult(ok=ok, title=msg)


def set_account_active(mode: str, account_name: str, is_active: bool) -> ActionResult:
    ok, msg = oltp.set_account_active(mode=mode, account_name=account_name, is_active=is_active)
    return ActionResult(ok=ok, title=msg)


def upsert_dynamic_snapshots(
    mode: str,
    snapshot_date: str,
    balances_by_account: dict[str, float],
) -> ActionResult:
    t0 = time.perf_counter()
    ok, msg = oltp.upsert_snapshot_balances(
        mode=mode,
        snapshot_date=snapshot_date,
        balances_by_account=balances_by_account,
    )
    return ActionResult(
        ok=ok,
        title=msg,
        detail="Live KPIs updated via OLTP overlay. Run Batch ELT anytime to materialize into the dbt warehouse." if ok else "",
        duration_s=round(time.perf_counter() - t0, 4),
    )


def upsert_account_snapshot(
    mode: str,
    snapshot_date: str,
    tembo_lisa: float,
    t212_cash_isa: float,
    t212_stocks_isa: float,
) -> ActionResult:
    return upsert_dynamic_snapshots(
        mode=mode,
        snapshot_date=snapshot_date,
        balances_by_account={
            "tembo_lisa": tembo_lisa,
            "t212_cash_isa": t212_cash_isa,
            "t212_stocks_isa": t212_stocks_isa,
        },
    )


# ---------------------------------------------------------------------------
# Hybrid OLAP + OLTP Serving Layer (DuckDB Read-Only Warehouse + SQLite Overlay)
# ---------------------------------------------------------------------------


def _rows_as_dicts(rel: duckdb.DuckDBPyRelation) -> list[dict[str, Any]]:
    cols = rel.columns
    rows = []
    for raw in rel.fetchall():
        item: dict[str, Any] = {}
        for col, val in zip(cols, raw):
            if hasattr(val, "isoformat"):
                item[col] = val.isoformat()
            elif val is None:
                item[col] = None
            elif isinstance(val, (int, float, bool, str)):
                item[col] = val
            else:
                item[col] = float(val)
        rows.append(item)
    return rows


def _open_hybrid_session(mode: str) -> duckdb.DuckDBPyConnection:
    """Create an in-memory DuckDB serving session attaching the dbt warehouse (OLAP)
    and hydrating live SQLite OLTP overrides (rules & snapshots) into temp tables."""
    if not DUCKDB_PATH.exists():
        raise FileNotFoundError(f"DuckDB warehouse not found at {DUCKDB_PATH}. Run dbt first.")

    con = duckdb.connect(":memory:")
    escaped_path = str(DUCKDB_PATH).replace("'", "''")
    con.execute(f"ATTACH '{escaped_path}' AS warehouse (READ_ONLY)")

    # Hydrate OLTP category rules into temp table
    con.execute("CREATE TEMP TABLE oltp_rules (keyword VARCHAR, category VARCHAR, priority INTEGER)")
    rules = oltp.list_rules(mode)
    if rules:
        con.executemany(
            "INSERT INTO oltp_rules VALUES (?, ?, ?)",
            [(r["keyword"], r["category"], r["priority"]) for r in rules],
        )

    # Hydrate OLTP account snapshots into temp table (falls back to warehouse if OLTP empty)
    con.execute(
        """
        CREATE TEMP TABLE oltp_snapshots (
            snapshot_date DATE,
            account_name VARCHAR,
            account_type VARCHAR,
            asset_class VARCHAR,
            is_house_deposit_eligible BOOLEAN,
            balance_gbp DECIMAL(12, 2)
        )
        """
    )
    snaps = oltp.list_snapshots(mode)
    if snaps:
        con.executemany(
            "INSERT INTO oltp_snapshots VALUES (CAST(? AS DATE), ?, ?, ?, ?, CAST(? AS DECIMAL(12, 2)))",
            [
                (
                    s["snapshot_date"],
                    s["account_name"],
                    s["account_type"],
                    s.get("asset_class") or "asset",
                    bool(s["is_house_deposit_eligible"]),
                    float(s["balance_gbp"]),
                )
                for s in snaps
            ],
        )
    else:
        snap_cols = {
            row[0]
            for row in con.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_catalog = 'warehouse'
                  AND table_schema = 'silver'
                  AND table_name = 'stg_account_snapshots'
                """
            ).fetchall()
        }
        asset_class_expr = "coalesce(asset_class, 'asset')" if "asset_class" in snap_cols else "'asset'"
        con.execute(
            f"""
            INSERT INTO oltp_snapshots
            SELECT snapshot_date, account_name, account_type, {asset_class_expr}, is_house_deposit_eligible, balance_gbp
            FROM warehouse.silver.stg_account_snapshots
            """
        )

    # Hydrate OLTP per-transaction overrides into temp table (<5ms)
    con.execute(
        """
        CREATE TEMP TABLE oltp_tx_overrides (
            transaction_id VARCHAR,
            category_override VARCHAR,
            note VARCHAR,
            tags VARCHAR,
            exclude_from_budget BOOLEAN
        )
        """
    )
    tx_overrides = oltp.list_tx_overrides(mode)
    if tx_overrides:
        con.executemany(
            "INSERT INTO oltp_tx_overrides VALUES (?, ?, ?, ?, ?)",
            [
                (
                    ov["transaction_id"],
                    ov["category_override"],
                    ov["note"],
                    ov["tags"],
                    bool(ov["exclude_from_budget"]),
                )
                for ov in tx_overrides
            ],
        )

    # Check if warehouse silver table includes merchant_details (backwards-compatible)
    silver_cols = {
        row[0]
        for row in con.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_catalog = 'warehouse'
              AND table_schema = 'silver'
              AND table_name = 'int_unified_transactions'
            """
        ).fetchall()
    }
    merchant_details_expr = "coalesce(tx.merchant_details, '')" if "merchant_details" in silver_cols else "''"

    # Create live-overlay view combining OLAP silver transactions with live OLTP overrides & rules
    con.execute(
        f"""
        CREATE TEMP VIEW v_live_transactions AS
        WITH combined_rules AS (
            SELECT lower(trim(keyword)) AS keyword, trim(category) AS category, cast(priority AS INTEGER) AS priority
            FROM warehouse.seeds.category_rules
            UNION ALL
            SELECT lower(trim(keyword)) AS keyword, trim(category) AS category, cast(priority AS INTEGER) AS priority
            FROM oltp_rules
        ),
        rule_matched AS (
            SELECT
                tx.transaction_id,
                tx.source_system,
                tx.transaction_date,
                tx.month_start,
                tx.uk_tax_year,
                tx.merchant_name,
                tx.reference,
                tx.payment_type,
                tx.direction,
                tx.amount_gbp,
                tx.source_category,
                {merchant_details_expr} AS merchant_details,
                CASE
                    WHEN tx.amount_gbp > 0
                         AND (
                             coalesce(r.category, 'uncategorised') = 'income'
                             OR tx.payment_type IN ('DIRECT_CREDIT', 'NOSTRO_DEPOSIT')
                             OR (tx.source_system = 'starling' AND tx.source_category = 'INCOME')
                         )
                        THEN 'income'
                    WHEN tx.source_system = 'amex'
                         AND (
                             lower(tx.source_category) LIKE '%fuel%'
                             OR lower(tx.source_category) LIKE '%parking%'
                         )
                        THEN 'transport'
                    WHEN r.category IS NOT NULL
                        THEN r.category
                    WHEN tx.source_system = 'amex' AND lower(tx.source_category) LIKE '%grocer%'
                        THEN 'groceries'
                    WHEN tx.source_system = 'amex'
                         AND (
                             lower(tx.source_category) LIKE '%restaurant%'
                             OR lower(tx.source_category) LIKE '%bars & caf%'
                         )
                        THEN 'dining'
                    WHEN tx.source_system = 'amex' AND lower(tx.source_category) LIKE 'travel-%'
                        THEN 'transport'
                    ELSE 'uncategorised'
                END AS rule_category,
                r.category AS matched_rule_category
            FROM warehouse.silver.int_unified_transactions AS tx
            LEFT JOIN combined_rules AS r
                ON lower(tx.merchant_name) LIKE '%' || r.keyword || '%'
                OR (
                    lower(tx.reference) LIKE '%' || r.keyword || '%'
                    AND r.keyword != 'paypal'
                )
            QUALIFY row_number() OVER (
                PARTITION BY tx.transaction_id
                ORDER BY
                    CASE WHEN r.keyword = 'paypal' THEN 9000 ELSE coalesce(r.priority, 9999) END ASC,
                    length(coalesce(r.keyword, '')) DESC
            ) = 1
        )
        SELECT
            rm.transaction_id,
            rm.source_system,
            rm.transaction_date,
            rm.month_start,
            rm.uk_tax_year,
            rm.merchant_name,
            rm.reference,
            rm.payment_type,
            rm.direction,
            rm.amount_gbp,
            rm.source_category,
            rm.merchant_details,
            rm.rule_category,
            nullif(trim(coalesce(ov.category_override, '')), '') AS category_override,
            coalesce(nullif(trim(coalesce(ov.category_override, '')), ''), rm.rule_category) AS category,
            CASE
                WHEN rm.amount_gbp < 0 THEN 'expense'
                WHEN coalesce(nullif(trim(coalesce(ov.category_override, '')), ''), rm.matched_rule_category, 'uncategorised') = 'income'
                     OR rm.payment_type IN ('DIRECT_CREDIT', 'NOSTRO_DEPOSIT')
                     OR (rm.source_system = 'starling' AND rm.source_category = 'INCOME')
                    THEN 'income'
                ELSE 'refund_or_credit'
            END AS cashflow_type,
            coalesce(ov.note, '') AS note,
            coalesce(ov.tags, '') AS tags,
            coalesce(ov.exclude_from_budget, false) AS exclude_from_budget,
            (
                nullif(trim(coalesce(ov.category_override, '')), '') IS NOT NULL
                OR coalesce(ov.note, '') != ''
                OR coalesce(ov.tags, '') != ''
                OR coalesce(ov.exclude_from_budget, false)
            ) AS is_overridden
        FROM rule_matched AS rm
        LEFT JOIN oltp_tx_overrides AS ov
            ON ov.transaction_id = rm.transaction_id
        """
    )

    # Create live-overlay deposit tracker & net worth views combining OLTP snapshots + OLAP ISA transfers
    con.execute(
        """
        CREATE TEMP VIEW v_live_snapshots AS
        SELECT
            snapshot_date,
            cast(date_trunc('month', snapshot_date) AS DATE) AS month_start,
            CASE
                WHEN extract(month FROM snapshot_date) > 4
                  OR (extract(month FROM snapshot_date) = 4 AND extract(day FROM snapshot_date) >= 6)
                THEN cast(extract(year FROM snapshot_date) AS VARCHAR)
                     || '/' || right(cast(extract(year FROM snapshot_date) + 1 AS VARCHAR), 2)
                ELSE cast(extract(year FROM snapshot_date) - 1 AS VARCHAR)
                     || '/' || right(cast(extract(year FROM snapshot_date) AS VARCHAR), 2)
            END AS uk_tax_year,
            account_name,
            account_type,
            coalesce(asset_class, 'asset') AS asset_class,
            (is_house_deposit_eligible AND coalesce(asset_class, 'asset') = 'asset') AS is_house_deposit_eligible,
            balance_gbp
        FROM oltp_snapshots
        """
    )

    con.execute(
        """
        CREATE TEMP VIEW v_live_deposit_tracker AS
        WITH eligible AS (
            SELECT
                snapshot_date,
                month_start,
                uk_tax_year,
                round(sum(CASE WHEN account_name = 'tembo_lisa' THEN balance_gbp ELSE 0 END), 2) AS tembo_lisa_balance_gbp,
                round(sum(CASE WHEN account_name = 't212_cash_isa' THEN balance_gbp ELSE 0 END), 2) AS t212_cash_isa_balance_gbp,
                round(sum(CASE WHEN account_name NOT IN ('tembo_lisa', 't212_cash_isa') THEN balance_gbp ELSE 0 END), 2) AS other_deposit_eligible_gbp,
                round(sum(balance_gbp), 2) AS house_deposit_balance_gbp
            FROM v_live_snapshots
            WHERE is_house_deposit_eligible = true
              AND asset_class = 'asset'
            GROUP BY snapshot_date, month_start, uk_tax_year
        ),
        isa_tx AS (
            SELECT
                transaction_date,
                uk_tax_year,
                CASE WHEN is_lisa_contribution THEN abs(amount_gbp) ELSE 0.00 END AS lisa_contrib,
                CASE
                    WHEN transfer_tag = 'trading212_transfer' AND is_isa_contribution THEN abs(amount_gbp)
                    WHEN transfer_tag = 'trading212_transfer' AND is_flexible_isa_withdrawal THEN -1.0 * abs(amount_gbp)
                    ELSE 0.00
                END AS t212_net_contrib
            FROM warehouse.silver.int_transfers
            WHERE is_primary_transfer_leg
              AND (is_isa_contribution OR is_flexible_isa_withdrawal)
        ),
        allowances AS (
            SELECT
                e.snapshot_date,
                round(coalesce(sum(t.lisa_contrib), 0), 2) AS lisa_contributed_tax_year_gbp,
                round(coalesce(sum(t.lisa_contrib), 0) + greatest(0.00, coalesce(sum(t.t212_net_contrib), 0)), 2) AS total_isa_contributed_tax_year_gbp
            FROM eligible AS e
            LEFT JOIN isa_tx AS t
                ON t.uk_tax_year = e.uk_tax_year
                AND t.transaction_date <= e.snapshot_date
            GROUP BY e.snapshot_date
        )
        SELECT
            e.snapshot_date,
            e.month_start,
            e.uk_tax_year,
            e.tembo_lisa_balance_gbp,
            e.t212_cash_isa_balance_gbp,
            e.other_deposit_eligible_gbp,
            e.house_deposit_balance_gbp,
            a.lisa_contributed_tax_year_gbp,
            round(greatest(0.00, 4000.00 - a.lisa_contributed_tax_year_gbp), 2) AS lisa_allowance_remaining_gbp,
            a.total_isa_contributed_tax_year_gbp,
            round(greatest(0.00, 20000.00 - a.total_isa_contributed_tax_year_gbp), 2) AS total_isa_allowance_remaining_gbp
        FROM eligible AS e
        INNER JOIN allowances AS a ON e.snapshot_date = a.snapshot_date
        ORDER BY e.snapshot_date
        """
    )

    con.execute(
        """
        CREATE TEMP VIEW v_live_net_worth AS
        WITH by_bucket AS (
            SELECT
                snapshot_date,
                month_start,
                uk_tax_year,
                round(sum(CASE WHEN asset_class = 'asset' AND is_house_deposit_eligible THEN balance_gbp ELSE 0 END), 2) AS house_deposit_fund_gbp,
                round(sum(CASE WHEN asset_class = 'asset' AND NOT is_house_deposit_eligible THEN balance_gbp ELSE 0 END), 2) AS long_term_investments_gbp,
                round(sum(CASE WHEN asset_class = 'asset' THEN balance_gbp ELSE 0 END), 2) AS total_assets_gbp,
                round(sum(CASE WHEN asset_class = 'liability' THEN abs(balance_gbp) ELSE 0 END), 2) AS total_liabilities_gbp
            FROM v_live_snapshots
            GROUP BY snapshot_date, month_start, uk_tax_year
        )
        SELECT
            snapshot_date,
            month_start,
            uk_tax_year,
            house_deposit_fund_gbp,
            long_term_investments_gbp,
            total_assets_gbp,
            total_liabilities_gbp,
            round(total_assets_gbp - total_liabilities_gbp, 2) AS total_net_worth_gbp,
            round(100.0 * house_deposit_fund_gbp / nullif(total_assets_gbp, 0), 2) AS house_deposit_share_pct,
            round(100.0 * long_term_investments_gbp / nullif(total_assets_gbp, 0), 2) AS long_term_investments_share_pct
        FROM by_bucket
        ORDER BY snapshot_date
        """
    )
    return con


def get_dashboard_data(mode: str, selected_month: str | None = None) -> dict[str, Any]:
    """Serve live dashboard analytics combining DuckDB OLAP warehouse + SQLite OLTP overlay."""
    con = _open_hybrid_session(mode)
    try:
        deposit_rows = _rows_as_dicts(con.sql("SELECT * FROM v_live_deposit_tracker ORDER BY snapshot_date"))
        net_worth_rows = _rows_as_dicts(con.sql("SELECT * FROM v_live_net_worth ORDER BY snapshot_date"))
        cashflow_rows = _rows_as_dicts(
            con.sql(
                """
                SELECT
                    month_start,
                    round(sum(CASE WHEN cashflow_type = 'income' THEN amount_gbp ELSE 0 END), 2) AS total_income_gbp,
                    round(
                        abs(sum(CASE WHEN amount_gbp < 0 AND NOT exclude_from_budget THEN amount_gbp ELSE 0 END))
                        - sum(CASE WHEN cashflow_type = 'refund_or_credit' AND NOT exclude_from_budget THEN amount_gbp ELSE 0 END),
                        2
                    ) AS net_spending_gbp,
                    round(sum(CASE WHEN NOT exclude_from_budget THEN amount_gbp ELSE 0 END), 2) AS net_cashflow_gbp
                FROM v_live_transactions
                GROUP BY month_start
                ORDER BY month_start
                """
            )
        )
        transfer_rows = _rows_as_dicts(
            con.sql("SELECT * FROM warehouse.gold.fct_monthly_transfers ORDER BY month_start DESC, transfer_tag")
        )
        snapshots_raw = _rows_as_dicts(
            con.sql(
                """
                SELECT snapshot_date, account_name, account_type, asset_class, is_house_deposit_eligible, balance_gbp
                FROM v_live_snapshots
                ORDER BY snapshot_date DESC, account_name
                """
            )
        )
        uncategorised_merchants = _rows_as_dicts(
            con.sql(
                """
                SELECT
                    merchant_name,
                    source_system,
                    count(*) AS tx_count,
                    round(abs(sum(amount_gbp)), 2) AS total_spend_gbp,
                    max(transaction_date) AS last_seen
                FROM v_live_transactions
                WHERE category = 'uncategorised' AND amount_gbp < 0 AND NOT exclude_from_budget
                GROUP BY merchant_name, source_system
                ORDER BY total_spend_gbp DESC
                LIMIT 20
                """
            )
        )
        recent_transactions = _rows_as_dicts(
            con.sql(
                """
                SELECT
                    transaction_id,
                    transaction_date,
                    source_system,
                    merchant_name,
                    category,
                    cashflow_type,
                    amount_gbp,
                    note,
                    tags,
                    exclude_from_budget,
                    is_overridden
                FROM v_live_transactions
                ORDER BY transaction_date DESC, transaction_id DESC
                LIMIT 30
                """
            )
        )
        source_counts = _rows_as_dicts(
            con.sql(
                """
                SELECT
                    source_system,
                    count(*) AS tx_count,
                    min(transaction_date) AS min_date,
                    max(transaction_date) AS max_date
                FROM v_live_transactions
                GROUP BY source_system
                """
            )
        )
        monthly_category_spend = _rows_as_dicts(
            con.sql(
                """
                SELECT
                    month_start,
                    category,
                    round(-1.0 * sum(amount_gbp), 2) AS net_spend_gbp
                FROM v_live_transactions
                WHERE cashflow_type != 'income' AND NOT exclude_from_budget
                GROUP BY month_start, category
                """
            )
        )
        gold_tables = {
            row[0]
            for row in con.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_catalog = 'warehouse'
                  AND table_schema = 'gold'
                """
            ).fetchall()
        }
        recurring_bills = (
            _rows_as_dicts(
                con.sql(
                    """
                    SELECT *
                    FROM warehouse.gold.mrt_recurring_bills
                    ORDER BY estimated_monthly_cost_gbp DESC, merchant_name ASC
                    """
                )
            )
            if "mrt_recurring_bills" in gold_tables
            else []
        )
        spending_alerts = (
            _rows_as_dicts(
                con.sql(
                    """
                    SELECT *
                    FROM warehouse.gold.mrt_spending_alerts
                    ORDER BY
                        CASE severity WHEN 'high' THEN 1 WHEN 'warning' THEN 2 ELSE 3 END ASC,
                        reference_date DESC,
                        alert_id ASC
                    """
                )
            )
            if "mrt_spending_alerts" in gold_tables
            else []
        )
    finally:
        con.close()

    latest_deposit = deposit_rows[-1] if deposit_rows else {}
    latest_net_worth = net_worth_rows[-1] if net_worth_rows else {}

    # Compute rolling 3m velocity from live deposit snapshots if 2+ snapshots exist
    rolling_vel = None
    if len(deposit_rows) >= 2:
        deltas = [
            float(deposit_rows[i]["house_deposit_balance_gbp"]) - float(deposit_rows[i - 1]["house_deposit_balance_gbp"])
            for i in range(1, len(deposit_rows))
        ]
        recent_deltas = deltas[-3:]
        rolling_vel = round(sum(recent_deltas) / len(recent_deltas), 2)

    if rolling_vel and rolling_vel > 0:
        default_monthly_savings = rolling_vel
    else:
        recent_cf = cashflow_rows[-3:] if cashflow_rows else []
        avg_cf = sum(float(r.get("net_cashflow_gbp") or 0) for r in recent_cf) / max(1, len(recent_cf))
        default_monthly_savings = round(max(500.0, avg_cf), 2)

    ytd_income = round(sum(float(r.get("total_income_gbp") or 0) for r in cashflow_rows), 2)
    ytd_spending = round(sum(float(r.get("net_spending_gbp") or 0) for r in cashflow_rows), 2)
    ytd_net = round(sum(float(r.get("net_cashflow_gbp") or 0) for r in cashflow_rows), 2)
    ytd_savings_rate = round((ytd_net / ytd_income) * 100.0, 1) if ytd_income > 0 else 0.0

    # Spec 04: Split recurring bills into Active (included in projected burn) vs Ended/Dismissed
    dismissed_recurring_ids = oltp.list_dismissed_recurring_ids(mode)
    active_recurring_bills: list[dict[str, Any]] = []
    inactive_recurring_bills: list[dict[str, Any]] = []
    for bill in recurring_bills:
        bill_id = str(bill.get("recurring_bill_id") or "")
        is_dismissed = bill_id in dismissed_recurring_ids
        is_active = bool(bill.get("is_active", True))
        enriched = {
            **bill,
            "is_dismissed": is_dismissed,
            "is_active": is_active,
            "status_label": "Dismissed" if is_dismissed else ("Active" if is_active else "Ended"),
        }
        if is_active and not is_dismissed:
            active_recurring_bills.append(enriched)
        else:
            inactive_recurring_bills.append(enriched)

    dismissed_creep_ids = {f"creep_{bid}" for bid in dismissed_recurring_ids}
    filtered_alerts = [a for a in spending_alerts if str(a.get("alert_id") or "") not in dismissed_creep_ids]

    avg_monthly_income = round(ytd_income / max(1, len(cashflow_rows)), 2)
    committed_monthly = round(sum(float(r.get("estimated_monthly_cost_gbp") or 0.0) for r in active_recurring_bills), 2)
    annualized_recurring = round(sum(float(r.get("estimated_annual_cost_gbp") or 0.0) for r in active_recurring_bills), 2)
    price_increases_count = sum(1 for r in active_recurring_bills if bool(r.get("has_price_increase")))
    recurring_summary = {
        "committed_monthly_gbp": committed_monthly,
        "annualized_total_gbp": annualized_recurring,
        "active_count": len(active_recurring_bills),
        "inactive_count": len(inactive_recurring_bills),
        "price_increases_count": price_increases_count,
        "avg_monthly_income_gbp": avg_monthly_income,
        "discretionary_monthly_gbp": round(avg_monthly_income - committed_monthly, 2),
    }

    # Dynamic category budget rows with Spec 03 rollover & monthly pacing
    all_months_ym = sorted({r["month_start"][:7] for r in cashflow_rows})

    categories = load_categories(mode)
    known_keys = {c["key"] for c in categories}
    discovered_cats = sorted({row["category"] for row in monthly_category_spend})
    for discovered in discovered_cats:
        if discovered not in known_keys and discovered != "income":
            categories.insert(-1, {"key": discovered, "label": discovered.replace("_", " ").title(), "builtin": False})
            known_keys.add(discovered)

    budget_configs = load_budget_configs(mode)
    budget_rows, budget_totals, budget_pacing = compute_budget_pacing(
        categories=categories,
        budget_configs=budget_configs,
        monthly_category_spend=monthly_category_spend,
        all_months_ym=all_months_ym,
        selected_month=selected_month,
    )

    current_deposit = float(latest_deposit.get("house_deposit_balance_gbp") or 0.0)
    current_net_worth = float(latest_net_worth.get("total_net_worth_gbp") or 0.0)
    evaluated_goals = evaluate_goals(
        goals=load_goals(mode),
        current_deposit_gbp=current_deposit,
        monthly_savings_rate=default_monthly_savings,
    )

    cashflow_chart = {
        "labels": [r["month_start"][:7] for r in cashflow_rows],
        "income": [float(r["total_income_gbp"]) for r in cashflow_rows],
        "spending": [float(r["net_spending_gbp"]) for r in cashflow_rows],
        "net": [float(r["net_cashflow_gbp"]) for r in cashflow_rows],
    }
    net_worth_chart = {
        "labels": [r["snapshot_date"] for r in net_worth_rows],
        "deposit": [float(r["house_deposit_fund_gbp"]) for r in net_worth_rows],
        "investments": [float(r["long_term_investments_gbp"]) for r in net_worth_rows],
        "total": [float(r["total_net_worth_gbp"]) for r in net_worth_rows],
    }
    category_chart = {
        "labels": [r["label"] for r in budget_rows if r["ytd_gbp"] > 0],
        "keys": [r["key"] for r in budget_rows if r["ytd_gbp"] > 0],
        "values": [r["ytd_gbp"] for r in budget_rows if r["ytd_gbp"] > 0],
    }

    all_accounts = oltp.list_accounts(mode, include_archived=True)
    active_accounts = [a for a in all_accounts if a["is_active"]]
    archived_accounts = [a for a in all_accounts if not a["is_active"]]
    account_display_map = {a["account_name"]: a["display_name"] for a in all_accounts}

    # Latest recorded balance per account (for pre-filling snapshot inputs)
    latest_balances: dict[str, float] = {a["account_name"]: 0.0 for a in all_accounts}
    seen_latest: set[str] = set()
    for s in snapshots_raw:
        acct = s["account_name"]
        if acct not in seen_latest:
            latest_balances[acct] = float(s["balance_gbp"])
            seen_latest.add(acct)

    for s in snapshots_raw:
        s["display_name"] = account_display_map.get(s["account_name"], s["account_name"])

    account_groups = {
        "deposit_assets": [
            {**a, "latest_balance_gbp": latest_balances.get(a["account_name"], 0.0)}
            for a in active_accounts
            if a["asset_class"] == "asset" and a["is_house_deposit_eligible"]
        ],
        "long_term_assets": [
            {**a, "latest_balance_gbp": latest_balances.get(a["account_name"], 0.0)}
            for a in active_accounts
            if a["asset_class"] == "asset" and not a["is_house_deposit_eligible"]
        ],
        "liabilities": [
            {**a, "latest_balance_gbp": latest_balances.get(a["account_name"], 0.0)}
            for a in active_accounts
            if a["asset_class"] == "liability"
        ],
    }

    transfer_summary: dict[str, dict[str, float]] = {}
    for t in transfer_rows:
        dest = t["transfer_destination"]
        entry = transfer_summary.setdefault(dest, {"outflow": 0.0, "inflow": 0.0, "net": 0.0, "count": 0})
        entry["outflow"] = round(entry["outflow"] + float(t["total_outflow_gbp"]), 2)
        entry["inflow"] = round(entry["inflow"] + float(t["total_inflow_gbp"]), 2)
        entry["net"] = round(entry["net"] + float(t["net_outflow_gbp"]), 2)
        entry["count"] += int(t["transfer_count"])

    return {
        "mode": mode,
        "has_private": has_private_data(),
        "today": date.today().isoformat(),
        "unsynced_changes": oltp.get_unsynced_change_count(mode),
        "last_warehouse_sync": oltp.get_last_warehouse_sync(mode),
        "latest_deposit": latest_deposit,
        "latest_net_worth": latest_net_worth,
        "latest_balances": latest_balances,
        "accounts": active_accounts,
        "archived_accounts": archived_accounts,
        "account_groups": account_groups,
        "account_types": oltp.ACCOUNT_TYPES,
        "current_deposit_gbp": current_deposit,
        "current_net_worth_gbp": current_net_worth,
        "default_monthly_savings": default_monthly_savings,
        "ytd": {
            "income": ytd_income,
            "spending": ytd_spending,
            "net": ytd_net,
            "savings_rate": ytd_savings_rate,
            "months": len(cashflow_rows),
        },
        "goals": evaluated_goals,
        "budget_rows": budget_rows,
        "budget_totals": budget_totals,
        "budget_pacing": budget_pacing,
        "recurring_bills": active_recurring_bills,
        "inactive_recurring_bills": inactive_recurring_bills,
        "recurring_summary": recurring_summary,
        "spending_alerts": filtered_alerts,
        "uncategorised_merchants": uncategorised_merchants,
        "recent_transactions": recent_transactions,
        "snapshots": snapshots_raw[:30],
        "transfer_summary": transfer_summary,
        "source_counts": source_counts,
        "available_months": sorted({r["month_start"][:7] for r in cashflow_rows}, reverse=True),
        "all_categories": categories,
        "rule_categories": get_rule_categories(mode),
        "custom_rules": oltp.list_rules(mode),
        "charts": {
            "cashflow": cashflow_chart,
            "net_worth": net_worth_chart,
            "category": category_chart,
        },
    }


# ---------------------------------------------------------------------------
# Searchable Transactions Ledger & Per-Transaction Overrides (Spec 02)
# ---------------------------------------------------------------------------


def query_transactions(
    mode: str,
    q: str = "",
    month: str = "",
    source: str = "",
    category: str = "",
    status: str = "",
    only_uncategorised: bool = False,
    page: int = 1,
    limit: int = 50,
) -> dict[str, Any]:
    """Query filtered, paginated live transactions from v_live_transactions (<50ms)."""
    clean_q = (q or "").strip()
    clean_month = (month or "").strip()
    clean_source = (source or "").strip().lower()
    clean_category = (category or "").strip().lower()
    clean_status = (status or "").strip().lower()
    if only_uncategorised and not clean_status:
        clean_status = "uncategorised"

    safe_limit = max(10, min(200, int(limit or 50)))
    safe_page = max(1, int(page or 1))
    offset = (safe_page - 1) * safe_limit

    where_clauses: list[str] = []
    params: list[Any] = []

    if clean_q:
        like_val = f"%{clean_q.lower()}%"
        where_clauses.append(
            "("
            "lower(merchant_name) LIKE ? "
            "OR lower(reference) LIKE ? "
            "OR lower(merchant_details) LIKE ? "
            "OR lower(note) LIKE ? "
            "OR lower(tags) LIKE ? "
            "OR lower(category) LIKE ?"
            ")"
        )
        params.extend([like_val] * 6)

    if clean_month and re.match(r"^\d{4}-\d{2}$", clean_month):
        where_clauses.append("strftime(transaction_date, '%Y-%m') = ?")
        params.append(clean_month)

    if clean_source in ("starling", "amex"):
        where_clauses.append("source_system = ?")
        params.append(clean_source)

    if clean_category:
        where_clauses.append("category = ?")
        params.append(clean_category)

    if clean_status == "uncategorised":
        where_clauses.append("category = 'uncategorised'")
    elif clean_status == "overridden":
        where_clauses.append("is_overridden = true")
    elif clean_status == "excluded":
        where_clauses.append("exclude_from_budget = true")

    where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    con = _open_hybrid_session(mode)
    try:
        agg_row = con.execute(
            f"""
            SELECT
                count(*) AS total_count,
                round(coalesce(sum(CASE WHEN amount_gbp < 0 AND NOT exclude_from_budget THEN abs(amount_gbp) ELSE 0 END), 0), 2) AS active_outflow_gbp,
                round(coalesce(sum(CASE WHEN cashflow_type = 'income' THEN amount_gbp ELSE 0 END), 0), 2) AS inflow_gbp
            FROM v_live_transactions
            {where_sql}
            """,
            params,
        ).fetchone()
        total_count = int(agg_row[0] or 0) if agg_row else 0
        active_outflow_gbp = float(agg_row[1] or 0.0) if agg_row else 0.0
        inflow_gbp = float(agg_row[2] or 0.0) if agg_row else 0.0

        cur = con.execute(
            f"""
            SELECT
                transaction_id,
                transaction_date,
                source_system,
                merchant_name,
                reference,
                payment_type,
                source_category,
                merchant_details,
                rule_category,
                category_override,
                category,
                cashflow_type,
                amount_gbp,
                note,
                tags,
                exclude_from_budget,
                is_overridden
            FROM v_live_transactions
            {where_sql}
            ORDER BY transaction_date DESC, transaction_id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, safe_limit, offset],
        )
        cols = [d[0] for d in cur.description]
        items: list[dict[str, Any]] = []
        for row in cur.fetchall():
            item: dict[str, Any] = {}
            for k, v in zip(cols, row):
                if isinstance(v, date):
                    item[k] = v.isoformat()
                elif hasattr(v, "__float__") and not isinstance(v, (int, float, bool)):
                    item[k] = float(v)
                else:
                    item[k] = v
            item["tag_list"] = [t for t in (item.get("tags") or "").split(",") if t]
            items.append(item)
    finally:
        con.close()

    shown_count = offset + len(items)
    return {
        "items": items,
        "total_count": total_count,
        "shown_count": shown_count,
        "active_outflow_gbp": active_outflow_gbp,
        "inflow_gbp": inflow_gbp,
        "page": safe_page,
        "limit": safe_limit,
        "has_more": shown_count < total_count,
        "next_page": safe_page + 1,
        "filters": {
            "q": clean_q,
            "month": clean_month,
            "source": clean_source,
            "category": clean_category,
            "status": clean_status,
        },
    }


def get_transaction_detail(mode: str, transaction_id: str) -> dict[str, Any] | None:
    """Fetch a single live transaction with rule & OLTP override metadata."""
    tx_id = (transaction_id or "").strip()
    if not tx_id:
        return None
    con = _open_hybrid_session(mode)
    try:
        cur = con.execute(
            """
            SELECT
                transaction_id,
                transaction_date,
                source_system,
                merchant_name,
                reference,
                payment_type,
                direction,
                source_category,
                merchant_details,
                rule_category,
                category_override,
                category,
                cashflow_type,
                amount_gbp,
                note,
                tags,
                exclude_from_budget,
                is_overridden
            FROM v_live_transactions
            WHERE transaction_id = ?
            LIMIT 1
            """,
            [tx_id],
        )
        row = cur.fetchone()
        if not row:
            return None
        cols = [d[0] for d in cur.description]
        item: dict[str, Any] = {}
        for k, v in zip(cols, row):
            if isinstance(v, date):
                item[k] = v.isoformat()
            elif hasattr(v, "__float__") and not isinstance(v, (int, float, bool)):
                item[k] = float(v)
            else:
                item[k] = v
        item["tag_list"] = [t for t in (item.get("tags") or "").split(",") if t]
        item["suggested_keyword"] = item["merchant_name"].replace("PayPal · ", "").strip()[:24].lower()
        return item
    finally:
        con.close()


def save_transaction_override(
    mode: str,
    transaction_id: str,
    category_override: str | None = None,
    note: str = "",
    tags: str = "",
    exclude_from_budget: bool = False,
) -> ActionResult:
    ok, msg = oltp.upsert_tx_override(
        mode=mode,
        transaction_id=transaction_id,
        category_override=category_override,
        note=note,
        tags=tags,
        exclude_from_budget=exclude_from_budget,
    )
    return ActionResult(ok=ok, title=msg if ok else "Could not save override", detail="" if ok else msg)


def clear_transaction_override(mode: str, transaction_id: str) -> ActionResult:
    ok, msg = oltp.delete_tx_override(mode=mode, transaction_id=transaction_id)
    return ActionResult(ok=ok, title=msg if ok else "Could not clear override", detail="" if ok else msg)


def dismiss_recurring_bill(mode: str, recurring_bill_id: str) -> ActionResult:
    ok, msg = oltp.dismiss_recurring_bill(mode=mode, recurring_bill_id=recurring_bill_id)
    return ActionResult(ok=ok, title=msg)


def restore_recurring_bill(mode: str, recurring_bill_id: str) -> ActionResult:
    ok, msg = oltp.restore_recurring_bill(mode=mode, recurring_bill_id=recurring_bill_id)
    return ActionResult(ok=ok, title=msg)


# ---------------------------------------------------------------------------
# Batch ELT Pipeline (dbt 2.0 Lakehouse — strictly at ingestion / sync boundary)
# ---------------------------------------------------------------------------


def run_dbt_pipeline(mode: str, run_tests: bool = True) -> ActionResult:
    """Sync OLTP rules & snapshots to CSV inputs, then execute batch dbt 2.0 ELT."""
    t0 = time.perf_counter()
    oltp.export_oltp_to_dbt_inputs(mode)

    env = os.environ.copy()
    env["DBT_DATA_DIR"] = dbt_data_dir_var(mode)
    dbt_cmd = _dbt_executable()

    commands = [
        ("seed", [dbt_cmd, "seed", "--profiles-dir", "."]),
        ("run", [dbt_cmd, "run", "--profiles-dir", "."]),
    ]
    if run_tests:
        commands.append(("test", [dbt_cmd, "test", "--profiles-dir", "."]))

    summaries: list[str] = []
    for label, cmd in commands:
        proc = subprocess.run(
            cmd,
            cwd=str(DBT_PROJECT_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            err_tail = (proc.stderr or proc.stdout or "Unknown dbt error").strip().splitlines()[-8:]
            return ActionResult(
                ok=False,
                title=f"Batch dbt {label} failed ({mode} mode)",
                detail="\n".join(err_tail),
                duration_s=round(time.perf_counter() - t0, 2),
            )
        for line in proc.stdout.splitlines():
            if line.strip().startswith("Summary:"):
                summaries.append(f"{label}: {line.strip().replace('Summary: ', '')}")

    oltp.reset_unsynced_changes(mode)
    elapsed = round(time.perf_counter() - t0, 2)
    return ActionResult(
        ok=True,
        title=f"Batch ELT completed ({mode} mode) in {elapsed}s",
        detail=" | ".join(summaries) if summaries else "dbt Lakehouse materialized cleanly.",
        duration_s=elapsed,
    )


def sync_starling_and_rebuild(from_date: str, to_date: str) -> ActionResult:
    """Batch ELT: pull Starling API feed into data/private/ then materialize dbt Lakehouse."""
    t0 = time.perf_counter()
    PRIVATE_DATA_DIR.mkdir(parents=True, exist_ok=True)

    script_path = PROJECT_ROOT / "scripts" / "fetch_starling.py"
    proc = subprocess.run(
        [sys.executable, str(script_path), "--from-date", from_date, "--to-date", to_date],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=90,
    )
    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or "Starling API sync failed").strip().splitlines()[-6:]
        return ActionResult(
            ok=False,
            title="Starling API sync failed",
            detail="\n".join(err_msg),
            duration_s=round(time.perf_counter() - t0, 2),
        )

    fetch_summary = " ".join(line.strip() for line in proc.stdout.splitlines() if line.strip())
    dbt_res = run_dbt_pipeline(mode="private", run_tests=True)
    elapsed = round(time.perf_counter() - t0, 2)
    if not dbt_res.ok:
        return ActionResult(
            ok=False,
            title="Starling fetched, but batch dbt ELT failed",
            detail=f"{fetch_summary}\n{dbt_res.detail}",
            duration_s=elapsed,
        )
    return ActionResult(
        ok=True,
        title=f"Starling synced & Lakehouse rebuilt in {elapsed}s",
        detail=f"{fetch_summary} — {dbt_res.detail}",
        duration_s=elapsed,
    )


def save_uploaded_amex_csv(filename: str, content: bytes) -> ActionResult:
    """Batch ELT: validate & save uploaded UK Amex CSV into data/private/ then run dbt."""
    PRIVATE_DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return ActionResult(ok=False, title="Invalid file encoding", detail="Upload must be a UTF-8 CSV file.")

    reader = csv.DictReader(io.StringIO(text))
    headers = set(reader.fieldnames or [])
    required = {"Date", "Description", "Amount"}
    if not required.issubset(headers):
        return ActionResult(
            ok=False,
            title="Invalid Amex CSV header",
            detail=f"Expected columns Date, Description, Amount; got: {', '.join(sorted(headers))}",
        )

    row_count = sum(1 for _ in reader)
    safe_stem = re.sub(r"[^a-zA-Z0-9_-]", "_", Path(filename or "amex_upload.csv").stem)
    if "amex" not in safe_stem.lower():
        safe_stem = f"amex_{safe_stem}"
    dest_path = PRIVATE_DATA_DIR / f"{safe_stem}.csv"
    dest_path.write_text(text, encoding="utf-8", newline="")

    dbt_res = run_dbt_pipeline(mode="private", run_tests=True)
    if not dbt_res.ok:
        return ActionResult(
            ok=False,
            title=f"Uploaded {dest_path.name} ({row_count} rows), but batch dbt ELT failed",
            detail=dbt_res.detail,
            duration_s=dbt_res.duration_s,
        )
    return ActionResult(
        ok=True,
        title=f"Imported {dest_path.name} ({row_count} rows) & rebuilt Lakehouse",
        detail=dbt_res.detail,
        duration_s=dbt_res.duration_s,
    )
