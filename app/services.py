"""DuckDB query service, dbt 2.0 runner, Starling sync, and multi-goal deposit planner."""

from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import duckdb

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
DEMO_DATA_DIR = DATA_DIR / "demo"
PRIVATE_DATA_DIR = DATA_DIR / "private"
DBT_PROJECT_DIR = PROJECT_ROOT / "dbt_project"
DUCKDB_PATH = DATA_DIR / "uk_deposit_tracker.duckdb"
SEEDS_DIR = DBT_PROJECT_DIR / "seeds"

BUILTIN_SPENDING_CATEGORIES = [
    {"key": "groceries", "label": "Groceries", "builtin": True},
    {"key": "housing_bills", "label": "Housing & Bills", "builtin": True},
    {"key": "dining", "label": "Dining & Coffee", "builtin": True},
    {"key": "transport", "label": "Transport", "builtin": True},
    {"key": "track/gym", "label": "Track & Gym", "builtin": True},
    {"key": "subscriptions", "label": "Subscriptions", "builtin": True},
    {"key": "shopping", "label": "Shopping", "builtin": True},
    {"key": "uncategorised", "label": "Uncategorised", "builtin": True},
]

BUILTIN_CATEGORY_KEYS = {c["key"] for c in BUILTIN_SPENDING_CATEGORIES} | {"income"}

DEFAULT_GOALS = [
    {
        "id": "starter-350k",
        "label": "Starter Home / 2-Bed Flat",
        "property_price_gbp": 350000.0,
        "deposit_tiers_pct": [10.0, 15.0],
        "estimated_fees_gbp": 3500.0,
        "include_uk_ftb_sdlt": True,
        "post_exchange_buffer_gbp": 5000.0,
    },
    {
        "id": "target-425k",
        "label": "Mid-Range Target Property",
        "property_price_gbp": 425000.0,
        "deposit_tiers_pct": [10.0, 15.0],
        "estimated_fees_gbp": 4000.0,
        "include_uk_ftb_sdlt": True,
        "post_exchange_buffer_gbp": 7500.0,
    },
    {
        "id": "lisa-cap-450k",
        "label": "LISA Cap Max Property",
        "property_price_gbp": 450000.0,
        "deposit_tiers_pct": [10.0, 15.0],
        "estimated_fees_gbp": 4500.0,
        "include_uk_ftb_sdlt": True,
        "post_exchange_buffer_gbp": 10000.0,
    },
]

DEFAULT_BUDGETS = {
    "groceries": 300.0,
    "housing_bills": 1000.0,
    "dining": 180.0,
    "transport": 120.0,
    "track/gym": 60.0,
    "subscriptions": 50.0,
    "shopping": 150.0,
    "uncategorised": 100.0,
}


def has_private_data() -> bool:
    return (
        (PRIVATE_DATA_DIR / "starling_transactions.json").exists()
        and any(PRIVATE_DATA_DIR.glob("*amex*.csv"))
        and (PRIVATE_DATA_DIR / "account_snapshots.csv").exists()
    )


def default_mode() -> str:
    return "private" if has_private_data() else "demo"


def mode_data_dir(mode: str) -> Path:
    return PRIVATE_DATA_DIR if mode == "private" else DEMO_DATA_DIR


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


def _ensure_mode_scaffolding(mode: str) -> None:
    target_dir = mode_data_dir(mode)
    target_dir.mkdir(parents=True, exist_ok=True)
    custom_rules = target_dir / "custom_category_rules.csv"
    if not custom_rules.exists():
        custom_rules.write_text("keyword,category,priority\n", encoding="utf-8")
    if mode == "private":
        snapshots = PRIVATE_DATA_DIR / "account_snapshots.csv"
        if not snapshots.exists():
            snapshots.write_text(
                "snapshot_date,account_name,account_type,is_house_deposit_eligible,balance_gbp\n",
                encoding="utf-8",
            )


def _ensure_private_scaffolding() -> None:
    _ensure_mode_scaffolding("private")


def slugify_category(name: str) -> str:
    slug = re.sub(r"[^a-z0-9/]+", "_", name.strip().lower()).strip("_/")
    return slug[:40]


def load_categories(mode: str) -> list[dict[str, Any]]:
    """Return built-in spending categories plus any user-created custom categories."""
    categories = [dict(c) for c in BUILTIN_SPENDING_CATEGORIES]
    seen = {c["key"] for c in categories}
    path = mode_data_dir(mode) / "categories_config.json"
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(saved, list):
                for item in saved:
                    key = str(item.get("key", "")).strip().lower()
                    label = str(item.get("label", key)).strip()
                    if key and key not in seen and key != "income":
                        # Insert custom categories before 'uncategorised'
                        categories.insert(-1, {"key": key, "label": label or key.title(), "builtin": False})
                        seen.add(key)
        except (json.JSONDecodeError, OSError):
            pass
    return categories


def save_custom_categories(mode: str, categories: list[dict[str, Any]]) -> None:
    custom_only = [
        {"key": c["key"], "label": c["label"]}
        for c in categories
        if not c.get("builtin", False) and c["key"] not in BUILTIN_CATEGORY_KEYS
    ]
    path = mode_data_dir(mode) / "categories_config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(custom_only, indent=2), encoding="utf-8")


def create_category(mode: str, name: str, monthly_budget: float = 0.0) -> ActionResult:
    label = name.strip()
    key = slugify_category(label)
    if not label or not key or key == "income":
        return ActionResult(ok=False, title="Invalid category name", detail="Provide a valid spending category name.")

    categories = load_categories(mode)
    if any(c["key"] == key for c in categories):
        return ActionResult(ok=False, title=f"Category '{label}' already exists", detail=f"Key '{key}' is already defined.")

    categories.insert(-1, {"key": key, "label": label, "builtin": False})
    save_custom_categories(mode, categories)

    budgets = load_budgets(mode)
    budgets[key] = max(0.0, float(monthly_budget))
    save_budgets(mode, budgets)

    return ActionResult(ok=True, title=f"Created category '{label}' (key: {key})", detail="")


def delete_category(mode: str, key: str) -> ActionResult:
    clean_key = key.strip().lower()
    if clean_key in BUILTIN_CATEGORY_KEYS:
        return ActionResult(ok=False, title="Cannot delete built-in category", detail=clean_key)

    categories = [c for c in load_categories(mode) if c["key"] != clean_key]
    save_custom_categories(mode, categories)

    budgets = load_budgets(mode)
    budgets.pop(clean_key, None)
    save_budgets(mode, budgets)
    return ActionResult(ok=True, title=f"Removed custom category '{clean_key}'", detail="")


def get_rule_categories(mode: str) -> list[dict[str, str]]:
    """Categories available in merchant-rule dropdowns (all spending categories except uncategorised, plus income)."""
    opts = [{"key": c["key"], "label": c["label"]} for c in load_categories(mode) if c["key"] != "uncategorised"]
    opts.append({"key": "income", "label": "Income"})
    return opts


def calculate_uk_ftb_sdlt(property_price_gbp: float) -> float:
    """Estimate England/NI First-Time Buyer Stamp Duty Land Tax (post-April 2025 rates)."""
    price = max(0.0, float(property_price_gbp))
    if price <= 300_000:
        return 0.0
    if price <= 500_000:
        return round((price - 300_000) * 0.05, 2)
    # Above £500,000, FTB relief does not apply — use standard residential bands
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
        # Reset UK tax year LISA bonus tracking in April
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
    """Return (months_needed, projected_month_label) to hit target_gbp."""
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


# ---------------------------------------------------------------------------
# Persistence: Goals & Budgets JSON (isolated per mode: demo vs private)
# ---------------------------------------------------------------------------


def load_goals(mode: str) -> list[dict[str, Any]]:
    path = mode_data_dir(mode) / "goals_config.json"
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return [dict(g) for g in DEFAULT_GOALS]


def save_goals(mode: str, goals: list[dict[str, Any]]) -> None:
    path = mode_data_dir(mode) / "goals_config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(goals, indent=2), encoding="utf-8")


def evaluate_goals(
    goals: list[dict[str, Any]],
    current_deposit_gbp: float,
    monthly_savings_rate: float,
    annual_aer_pct: float = 4.5,
    include_lisa_bonus: bool = True,
) -> list[dict[str, Any]]:
    """Compute 10% / 15% (or custom) deposit + fees + SDLT + post-exchange buffer metrics."""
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
                "id": g.get("id") or str(uuid.uuid4())[:8],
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


def load_budgets(mode: str) -> dict[str, float]:
    path = mode_data_dir(mode) / "budgets_config.json"
    budgets = dict(DEFAULT_BUDGETS)
    if path.exists():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for k, v in saved.items():
                    budgets[k] = float(v)
        except (json.JSONDecodeError, OSError, ValueError):
            pass
    return budgets


def save_budgets(mode: str, budgets: dict[str, float]) -> None:
    path = mode_data_dir(mode) / "budgets_config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(budgets, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# DuckDB Read Layer
# ---------------------------------------------------------------------------


def _connect_readonly() -> duckdb.DuckDBPyConnection:
    if not DUCKDB_PATH.exists():
        raise FileNotFoundError(f"DuckDB database not found at {DUCKDB_PATH}. Run dbt first.")
    return duckdb.connect(str(DUCKDB_PATH), read_only=True)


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


def get_dashboard_data(mode: str) -> dict[str, Any]:
    """Load all Gold & Silver analytics from DuckDB for the dashboard UI."""
    con = _connect_readonly()
    try:
        deposit_rows = _rows_as_dicts(
            con.sql("select * from gold.mrt_house_deposit_tracker order by snapshot_date")
        )
        velocity_rows = _rows_as_dicts(
            con.sql("select * from gold.mrt_house_deposit_velocity order by snapshot_date")
        )
        net_worth_rows = _rows_as_dicts(
            con.sql("select * from gold.mrt_total_net_worth order by snapshot_date")
        )
        cashflow_rows = _rows_as_dicts(
            con.sql("select * from gold.fct_monthly_cashflow order by month_start")
        )
        transfer_rows = _rows_as_dicts(
            con.sql("select * from gold.fct_monthly_transfers order by month_start desc, transfer_tag")
        )
        snapshots_raw = _rows_as_dicts(
            con.sql(
                """
                select snapshot_date, account_name, account_type, is_house_deposit_eligible, balance_gbp
                from silver.stg_account_snapshots
                order by snapshot_date desc, account_name
                """
            )
        )
        uncategorised_merchants = _rows_as_dicts(
            con.sql(
                """
                select
                    merchant_name,
                    source_system,
                    count(*) as tx_count,
                    round(abs(sum(amount_gbp)), 2) as total_spend_gbp,
                    max(transaction_date) as last_seen
                from silver.int_unified_transactions
                where category = 'uncategorised' and amount_gbp < 0
                group by merchant_name, source_system
                order by total_spend_gbp desc
                limit 20
                """
            )
        )
        recent_transactions = _rows_as_dicts(
            con.sql(
                """
                select
                    transaction_date,
                    source_system,
                    merchant_name,
                    category,
                    cashflow_type,
                    amount_gbp
                from silver.int_unified_transactions
                order by transaction_date desc, transaction_id desc
                limit 30
                """
            )
        )
        source_counts = _rows_as_dicts(
            con.sql(
                """
                select
                    source_system,
                    count(*) as tx_count,
                    min(transaction_date) as min_date,
                    max(transaction_date) as max_date
                from silver.int_unified_transactions
                group by source_system
                """
            )
        )
        monthly_category_spend = _rows_as_dicts(
            con.sql(
                """
                select
                    month_start,
                    category,
                    round(-1.0 * sum(amount_gbp), 2) as net_spend_gbp
                from silver.int_unified_transactions
                where cashflow_type != 'income'
                group by month_start, category
                """
            )
        )
    finally:
        con.close()

    latest_deposit = deposit_rows[-1] if deposit_rows else {}
    latest_velocity = velocity_rows[-1] if velocity_rows else {}
    latest_net_worth = net_worth_rows[-1] if net_worth_rows else {}

    # Estimate default monthly savings pace from rolling velocity or average positive net cashflow
    rolling_vel = latest_velocity.get("rolling_3m_avg_velocity_gbp")
    if rolling_vel and float(rolling_vel) > 0:
        default_monthly_savings = round(float(rolling_vel), 2)
    else:
        recent_cf = cashflow_rows[-3:] if cashflow_rows else []
        avg_cf = sum(float(r.get("net_cashflow_gbp") or 0) for r in recent_cf) / max(1, len(recent_cf))
        default_monthly_savings = round(max(500.0, avg_cf), 2)

    # YTD totals
    ytd_income = round(sum(float(r.get("total_income_gbp") or 0) for r in cashflow_rows), 2)
    ytd_spending = round(sum(float(r.get("net_spending_gbp") or 0) for r in cashflow_rows), 2)
    ytd_net = round(sum(float(r.get("net_cashflow_gbp") or 0) for r in cashflow_rows), 2)
    ytd_savings_rate = round((ytd_net / ytd_income) * 100.0, 1) if ytd_income > 0 else 0.0

    # Category totals dynamically computed from silver.int_unified_transactions (supports custom categories!)
    all_months = [r["month_start"] for r in cashflow_rows]
    recent_3m_months = set(all_months[-3:]) if all_months else set()
    latest_month_key = all_months[-1] if all_months else None
    num_recent_months = max(1, len(recent_3m_months))

    cat_latest: dict[str, float] = {}
    cat_3m: dict[str, float] = {}
    cat_ytd: dict[str, float] = {}
    for row in monthly_category_spend:
        cat_k = row["category"]
        amt = float(row["net_spend_gbp"] or 0.0)
        cat_ytd[cat_k] = round(cat_ytd.get(cat_k, 0.0) + amt, 2)
        if row["month_start"] in recent_3m_months:
            cat_3m[cat_k] = round(cat_3m.get(cat_k, 0.0) + amt, 2)
        if row["month_start"] == latest_month_key:
            cat_latest[cat_k] = round(cat_latest.get(cat_k, 0.0) + amt, 2)

    categories = load_categories(mode)
    known_keys = {c["key"] for c in categories}
    for discovered in sorted(cat_ytd.keys()):
        if discovered not in known_keys and discovered != "income":
            categories.insert(-1, {"key": discovered, "label": discovered.replace("_", " ").title(), "builtin": False})
            known_keys.add(discovered)

    budgets = load_budgets(mode)
    budget_rows: list[dict[str, Any]] = []
    total_budget = 0.0
    total_avg_3m = 0.0
    total_latest_month = 0.0

    for cat in categories:
        cat_key = cat["key"]
        cat_label = cat["label"]
        budget_amt = float(budgets.get(cat_key, 0.0))
        latest_amt = round(cat_latest.get(cat_key, 0.0), 2)
        avg_3m_amt = round(cat_3m.get(cat_key, 0.0) / num_recent_months, 2)
        ytd_amt = round(cat_ytd.get(cat_key, 0.0), 2)
        pct_used = round((avg_3m_amt / budget_amt) * 100.0, 1) if budget_amt > 0 else (100.0 if avg_3m_amt > 0 else 0.0)
        variance = round(budget_amt - avg_3m_amt, 2)
        total_budget += budget_amt
        total_avg_3m += avg_3m_amt
        total_latest_month += latest_amt
        budget_rows.append(
            {
                "key": cat_key,
                "label": cat_label,
                "builtin": bool(cat.get("builtin", False)),
                "budget_gbp": budget_amt,
                "latest_month_gbp": latest_amt,
                "avg_3m_gbp": avg_3m_amt,
                "ytd_gbp": ytd_amt,
                "variance_gbp": variance,
                "pct_used": pct_used,
                "is_over": avg_3m_amt > budget_amt and budget_amt > 0,
            }
        )

    # Evaluate configurable house goals against live eligible deposit balance
    current_deposit = float(latest_deposit.get("house_deposit_balance_gbp") or 0.0)
    current_net_worth = float(latest_net_worth.get("total_net_worth_gbp") or 0.0)
    goals_raw = load_goals(mode)
    evaluated_goals = evaluate_goals(
        goals=goals_raw,
        current_deposit_gbp=current_deposit,
        monthly_savings_rate=default_monthly_savings,
    )

    # Build chart payloads (JSON-safe)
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
        "values": [r["ytd_gbp"] for r in budget_rows if r["ytd_gbp"] > 0],
    }

    # Latest individual account balances for pre-filling the snapshot form
    latest_date = latest_deposit.get("snapshot_date")
    latest_balances = {
        "tembo_lisa": 0.0,
        "t212_cash_isa": 0.0,
        "t212_stocks_isa": 0.0,
    }
    for s in snapshots_raw:
        if s["snapshot_date"] == latest_date and s["account_name"] in latest_balances:
            latest_balances[s["account_name"]] = float(s["balance_gbp"])

    # Transfer summary by destination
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
        "latest_deposit": latest_deposit,
        "latest_velocity": latest_velocity,
        "latest_net_worth": latest_net_worth,
        "latest_balances": latest_balances,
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
        "budget_totals": {
            "budget": round(total_budget, 2),
            "avg_3m": round(total_avg_3m, 2),
            "latest_month": round(total_latest_month, 2),
            "variance": round(total_budget - total_avg_3m, 2),
        },
        "uncategorised_merchants": uncategorised_merchants,
        "recent_transactions": recent_transactions,
        "snapshots": snapshots_raw[:30],
        "transfer_summary": transfer_summary,
        "source_counts": source_counts,
        "rule_categories": get_rule_categories(mode),
        "custom_rules": load_custom_rules(mode),
        "charts": {
            "cashflow": cashflow_chart,
            "net_worth": net_worth_chart,
            "category": category_chart,
        },
    }


# ---------------------------------------------------------------------------
# Write & Pipeline Execution Actions
# ---------------------------------------------------------------------------


@dataclass
class ActionResult:
    ok: bool
    title: str
    detail: str
    duration_s: float = 0.0


def run_dbt_pipeline(mode: str, run_tests: bool = True) -> ActionResult:
    """Execute dbt seed + dbt run (+ optional dbt test) for the chosen data mode."""
    t0 = time.perf_counter()
    _ensure_mode_scaffolding(mode)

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
                title=f"dbt {label} failed ({mode} mode)",
                detail="\n".join(err_tail),
                duration_s=round(time.perf_counter() - t0, 2),
            )
        for line in proc.stdout.splitlines():
            if line.strip().startswith("Summary:"):
                summaries.append(f"{label}: {line.strip().replace('Summary: ', '')}")

    elapsed = round(time.perf_counter() - t0, 2)
    return ActionResult(
        ok=True,
        title=f"Lakehouse rebuilt ({mode} mode) in {elapsed}s",
        detail=" | ".join(summaries) if summaries else "dbt pipeline completed cleanly.",
        duration_s=elapsed,
    )


def sync_starling_and_rebuild(from_date: str, to_date: str) -> ActionResult:
    """Fetch Starling API transactions into data/private/ then rebuild dbt in private mode."""
    t0 = time.perf_counter()
    _ensure_private_scaffolding()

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
            title="Starling fetched, but dbt rebuild failed",
            detail=f"{fetch_summary}\n{dbt_res.detail}",
            duration_s=elapsed,
        )
    return ActionResult(
        ok=True,
        title=f"Starling synced & lakehouse rebuilt in {elapsed}s",
        detail=f"{fetch_summary} — {dbt_res.detail}",
        duration_s=elapsed,
    )


def upsert_account_snapshot(
    mode: str,
    snapshot_date: str,
    tembo_lisa: float,
    t212_cash_isa: float,
    t212_stocks_isa: float,
) -> ActionResult:
    """Upsert 3 account balance rows for snapshot_date into account_snapshots.csv and rebuild dbt."""
    # Validate ISO date strictly
    parsed_date = date.fromisoformat(snapshot_date.strip()).isoformat()

    if mode == "private":
        _ensure_private_scaffolding()
        csv_path = PRIVATE_DATA_DIR / "account_snapshots.csv"
    else:
        csv_path = SEEDS_DIR / "account_snapshots.csv"

    existing_rows: list[dict[str, str]] = []
    if csv_path.exists():
        with csv_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                if not row.get("snapshot_date"):
                    continue
                # Normalize date for clean replacement
                raw_d = row["snapshot_date"].strip()
                norm_d = raw_d
                if "/" in raw_d and len(raw_d.split("/")) == 3:
                    parts = raw_d.split("/")
                    if len(parts[2]) == 4:
                        norm_d = f"{parts[2]}-{parts[1].zfill(2)}-{parts[0].zfill(2)}"
                if norm_d != parsed_date:
                    row["snapshot_date"] = norm_d
                    existing_rows.append(row)

    new_rows = [
        {
            "snapshot_date": parsed_date,
            "account_name": "tembo_lisa",
            "account_type": "LISA",
            "is_house_deposit_eligible": "true",
            "balance_gbp": f"{float(tembo_lisa):.2f}",
        },
        {
            "snapshot_date": parsed_date,
            "account_name": "t212_cash_isa",
            "account_type": "Cash ISA",
            "is_house_deposit_eligible": "true",
            "balance_gbp": f"{float(t212_cash_isa):.2f}",
        },
        {
            "snapshot_date": parsed_date,
            "account_name": "t212_stocks_isa",
            "account_type": "Stocks & Shares ISA",
            "is_house_deposit_eligible": "false",
            "balance_gbp": f"{float(t212_stocks_isa):.2f}",
        },
    ]

    all_rows = existing_rows + new_rows
    all_rows.sort(key=lambda r: (r["snapshot_date"], r["account_name"]))

    fieldnames = [
        "snapshot_date",
        "account_name",
        "account_type",
        "is_house_deposit_eligible",
        "balance_gbp",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(all_rows)

    dbt_res = run_dbt_pipeline(mode=mode, run_tests=True)
    if not dbt_res.ok:
        return dbt_res
    return ActionResult(
        ok=True,
        title=f"Saved balances for {parsed_date} & rebuilt lakehouse",
        detail=dbt_res.detail,
        duration_s=dbt_res.duration_s,
    )


def save_uploaded_amex_csv(filename: str, content: bytes) -> ActionResult:
    """Validate and save an uploaded UK Amex CSV into data/private/ then rebuild dbt."""
    _ensure_private_scaffolding()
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
            title=f"Uploaded {dest_path.name} ({row_count} rows), but dbt failed",
            detail=dbt_res.detail,
            duration_s=dbt_res.duration_s,
        )
    return ActionResult(
        ok=True,
        title=f"Imported {dest_path.name} ({row_count} rows) & rebuilt lakehouse",
        detail=dbt_res.detail,
        duration_s=dbt_res.duration_s,
    )


def load_custom_rules(mode: str) -> list[dict[str, str]]:
    """Return user-managed category rules for the active mode."""
    rules_path = mode_data_dir(mode) / "custom_category_rules.csv"
    if not rules_path.exists():
        return []
    with rules_path.open("r", encoding="utf-8", newline="") as fh:
        rows = [
            {
                "keyword": r.get("keyword", "").strip(),
                "category": r.get("category", "").strip(),
                "priority": r.get("priority", "5").strip(),
            }
            for r in csv.DictReader(fh)
            if r.get("keyword", "").strip()
        ]
    return rows


def delete_category_rule(mode: str, keyword: str) -> ActionResult:
    """Remove a keyword rule for the active mode and rebuild dbt."""
    clean_kw = keyword.strip().lower()
    rules_path = mode_data_dir(mode) / "custom_category_rules.csv"
    if not rules_path.exists():
        return ActionResult(ok=False, title="Rule file not found", detail=str(rules_path))

    rows: list[dict[str, str]] = []
    removed = False
    with rules_path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            if row.get("keyword", "").strip().lower() == clean_kw:
                removed = True
            else:
                rows.append(row)

    if not removed:
        return ActionResult(ok=False, title="Rule not found", detail=f"No rule matched '{clean_kw}'.")

    with rules_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["keyword", "category", "priority"])
        writer.writeheader()
        writer.writerows(rows)

    dbt_res = run_dbt_pipeline(mode=mode, run_tests=True)
    if not dbt_res.ok:
        return dbt_res
    return ActionResult(
        ok=True,
        title=f"Removed rule '{clean_kw}' & rebuilt lakehouse",
        detail=dbt_res.detail,
        duration_s=dbt_res.duration_s,
    )


def add_category_rule(mode: str, keyword: str, category: str, priority: int = 5) -> ActionResult:
    """Add a merchant keyword rule to custom_category_rules.csv and rebuild dbt."""
    clean_kw = keyword.strip().lower()
    clean_cat = category.strip().lower()
    allowed_keys = {c["key"] for c in get_rule_categories(mode)}
    if not clean_kw or clean_cat not in allowed_keys:
        return ActionResult(ok=False, title="Invalid rule", detail="Provide a keyword and a valid category.")

    _ensure_mode_scaffolding(mode)
    rules_path = mode_data_dir(mode) / "custom_category_rules.csv"

    rows: list[dict[str, str]] = []
    if rules_path.exists():
        with rules_path.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if row.get("keyword", "").strip().lower() != clean_kw:
                    rows.append(row)

    rows.append({"keyword": clean_kw, "category": clean_cat, "priority": str(max(1, min(999, int(priority))))})
    with rules_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["keyword", "category", "priority"])
        writer.writeheader()
        writer.writerows(rows)

    dbt_res = run_dbt_pipeline(mode=mode, run_tests=True)
    if not dbt_res.ok:
        return dbt_res
    target_label = f"data/{mode}/custom_category_rules.csv"
    return ActionResult(
        ok=True,
        title=f"Mapped '{clean_kw}' → {clean_cat} ({target_label})",
        detail=dbt_res.detail,
        duration_s=dbt_res.duration_s,
    )
