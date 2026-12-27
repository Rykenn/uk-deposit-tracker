"""SQLite OLTP operational store for interactive app state.

Mirrors the Databricks Apps + Lakebase (OLTP) on top of Lakehouse (OLAP) pattern:
- Interactive writes (budgets, custom categories, property goal scenarios,
  merchant rule overrides, and live balance snapshots) commit in <5ms to SQLite
  with ACID guarantees — never blocking UI clicks on a batch dbt run.
- Batch ELT runs (Starling API sync, Amex CSV upload, or explicit dbt rebuild)
  sync OLTP rules & snapshots back into the canonical dbt DuckDB Lakehouse.
"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
DEMO_DATA_DIR = DATA_DIR / "demo"
PRIVATE_DATA_DIR = DATA_DIR / "private"
SEEDS_DIR = PROJECT_ROOT / "dbt_project" / "seeds"

BUILTIN_SPENDING_CATEGORIES: list[dict[str, Any]] = [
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

DEFAULT_GOALS: list[dict[str, Any]] = [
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

DEFAULT_BUDGETS: dict[str, float] = {
    "groceries": 300.0,
    "housing_bills": 1000.0,
    "dining": 180.0,
    "transport": 120.0,
    "track/gym": 60.0,
    "subscriptions": 50.0,
    "shopping": 150.0,
    "uncategorised": 100.0,
}

DEFAULT_ACCOUNTS: list[dict[str, Any]] = [
    {
        "account_name": "tembo_lisa",
        "display_name": "Tembo LISA",
        "account_type": "LISA",
        "asset_class": "asset",
        "is_house_deposit_eligible": True,
    },
    {
        "account_name": "t212_cash_isa",
        "display_name": "T212 Cash ISA",
        "account_type": "Cash ISA",
        "asset_class": "asset",
        "is_house_deposit_eligible": True,
    },
    {
        "account_name": "t212_stocks_isa",
        "display_name": "T212 S&S ISA",
        "account_type": "Stocks & Shares ISA",
        "asset_class": "asset",
        "is_house_deposit_eligible": False,
    },
]

ACCOUNT_TYPES: list[str] = [
    "LISA",
    "Cash ISA",
    "Stocks & Shares ISA",
    "Savings",
    "Premium Bonds",
    "Pension",
    "General Investment",
    "Liability",
]


def mode_data_dir(mode: str) -> Path:
    return PRIVATE_DATA_DIR if mode == "private" else DEMO_DATA_DIR


def oltp_db_path(mode: str) -> Path:
    return mode_data_dir(mode) / "app_oltp.db"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify_category(name: str) -> str:
    return re.sub(r"[^a-z0-9/]+", "_", name.strip().lower()).strip("_/")[:40]


def slugify_account(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")[:40]


def _normalize_date(raw_d: str) -> str | None:
    s = (raw_d or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        pass
    for sep in ("/", "-"):
        parts = s.split(sep)
        if len(parts) == 3 and len(parts[2]) == 4:
            try:
                return date(int(parts[2]), int(parts[1]), int(parts[0])).isoformat()
            except ValueError:
                pass
    return None


@contextmanager
def _connect(mode: str) -> Iterator[sqlite3.Connection]:
    db_path = oltp_db_path(mode)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not db_path.exists()
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        _init_schema(conn)
        if is_new:
            _bootstrap_from_legacy_files(conn, mode)
        yield conn
    finally:
        conn.close()


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS app_categories (
            key TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            is_builtin INTEGER NOT NULL DEFAULT 0,
            sort_order INTEGER NOT NULL DEFAULT 50,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS app_budgets (
            category_key TEXT PRIMARY KEY,
            monthly_budget_gbp REAL NOT NULL DEFAULT 0.0,
            is_rollover INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS app_goals (
            id TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            property_price_gbp REAL NOT NULL,
            deposit_tiers_json TEXT NOT NULL,
            estimated_fees_gbp REAL NOT NULL DEFAULT 4000.0,
            include_uk_ftb_sdlt INTEGER NOT NULL DEFAULT 1,
            post_exchange_buffer_gbp REAL NOT NULL DEFAULT 5000.0,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS app_category_rules (
            keyword TEXT PRIMARY KEY,
            category_key TEXT NOT NULL,
            priority INTEGER NOT NULL DEFAULT 5,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS app_accounts (
            account_name TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            account_type TEXT NOT NULL,
            asset_class TEXT NOT NULL DEFAULT 'asset',
            is_house_deposit_eligible INTEGER NOT NULL DEFAULT 0,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS app_account_snapshots (
            snapshot_date TEXT NOT NULL,
            account_name TEXT NOT NULL,
            account_type TEXT NOT NULL,
            asset_class TEXT NOT NULL DEFAULT 'asset',
            is_house_deposit_eligible INTEGER NOT NULL,
            balance_gbp REAL NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (snapshot_date, account_name)
        );

        CREATE TABLE IF NOT EXISTS app_tx_overrides (
            transaction_id TEXT PRIMARY KEY,
            category_override TEXT,
            note TEXT NOT NULL DEFAULT '',
            tags TEXT NOT NULL DEFAULT '',
            exclude_from_budget INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS app_recurring_dismissals (
            recurring_bill_id TEXT PRIMARY KEY,
            dismissed_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS app_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    # Idempotent schema migrations for existing SQLite OLTP databases
    budget_cols = {row["name"] for row in conn.execute("PRAGMA table_info(app_budgets)").fetchall()}
    if "is_rollover" not in budget_cols:
        conn.execute("ALTER TABLE app_budgets ADD COLUMN is_rollover INTEGER NOT NULL DEFAULT 0")
    snap_cols = {row["name"] for row in conn.execute("PRAGMA table_info(app_account_snapshots)").fetchall()}
    if "asset_class" not in snap_cols:
        conn.execute("ALTER TABLE app_account_snapshots ADD COLUMN asset_class TEXT NOT NULL DEFAULT 'asset'")

    # Ensure default accounts exist and any previously recorded snapshot accounts are registered
    now = _utc_now()
    existing_acct_count = conn.execute("SELECT count(*) FROM app_accounts").fetchone()[0]
    if existing_acct_count == 0:
        for acct in DEFAULT_ACCOUNTS:
            conn.execute(
                """
                INSERT OR IGNORE INTO app_accounts
                (account_name, display_name, account_type, asset_class, is_house_deposit_eligible, is_active, created_at)
                VALUES (?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    acct["account_name"],
                    acct["display_name"],
                    acct["account_type"],
                    acct["asset_class"],
                    1 if acct["is_house_deposit_eligible"] else 0,
                    now,
                ),
            )
    snap_accounts = conn.execute(
        """
        SELECT DISTINCT account_name, account_type, asset_class, is_house_deposit_eligible
        FROM app_account_snapshots
        """
    ).fetchall()
    for s in snap_accounts:
        conn.execute(
            """
            INSERT OR IGNORE INTO app_accounts
            (account_name, display_name, account_type, asset_class, is_house_deposit_eligible, is_active, created_at)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (
                s["account_name"],
                str(s["account_name"]).replace("_", " ").title(),
                s["account_type"],
                s["asset_class"] or "asset",
                int(s["is_house_deposit_eligible"]),
                now,
            ),
        )
    conn.commit()


def _bootstrap_from_legacy_files(conn: sqlite3.Connection, mode: str) -> None:
    """One-time migration from JSON/CSV config files into SQLite OLTP so existing edits are preserved."""
    now = _utc_now()
    base_dir = mode_data_dir(mode)

    # 1. Categories
    for idx, cat in enumerate(BUILTIN_SPENDING_CATEGORIES):
        sort_order = 999 if cat["key"] == "uncategorised" else idx * 10
        conn.execute(
            "INSERT OR IGNORE INTO app_categories (key, label, is_builtin, sort_order, created_at) VALUES (?, ?, 1, ?, ?)",
            (cat["key"], cat["label"], sort_order, now),
        )
    cat_json = base_dir / "categories_config.json"
    if cat_json.exists():
        try:
            for item in json.loads(cat_json.read_text(encoding="utf-8")):
                k = str(item.get("key", "")).strip().lower()
                lbl = str(item.get("label", k)).strip()
                if k and k not in BUILTIN_CATEGORY_KEYS:
                    conn.execute(
                        "INSERT OR IGNORE INTO app_categories (key, label, is_builtin, sort_order, created_at) VALUES (?, ?, 0, 500, ?)",
                        (k, lbl or k.title(), now),
                    )
        except (json.JSONDecodeError, OSError):
            pass

    # 2. Budgets
    budgets = dict(DEFAULT_BUDGETS)
    bud_json = base_dir / "budgets_config.json"
    if bud_json.exists():
        try:
            for k, v in json.loads(bud_json.read_text(encoding="utf-8")).items():
                budgets[str(k)] = float(v)
        except (json.JSONDecodeError, OSError, ValueError):
            pass
    for k, v in budgets.items():
        conn.execute(
            "INSERT OR REPLACE INTO app_budgets (category_key, monthly_budget_gbp, updated_at) VALUES (?, ?, ?)",
            (k, float(v), now),
        )

    # 3. Goals
    goals = list(DEFAULT_GOALS)
    goals_json = base_dir / "goals_config.json"
    if goals_json.exists():
        try:
            loaded = json.loads(goals_json.read_text(encoding="utf-8"))
            if isinstance(loaded, list) and loaded:
                goals = loaded
        except (json.JSONDecodeError, OSError):
            pass
    for g in goals:
        conn.execute(
            """
            INSERT OR IGNORE INTO app_goals
            (id, label, property_price_gbp, deposit_tiers_json, estimated_fees_gbp, include_uk_ftb_sdlt, post_exchange_buffer_gbp, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(g.get("id") or uuid.uuid4().hex[:8]),
                str(g.get("label", "Property Goal")),
                float(g.get("property_price_gbp", 400000.0)),
                json.dumps(g.get("deposit_tiers_pct") or [10.0, 15.0]),
                float(g.get("estimated_fees_gbp", 4000.0)),
                1 if g.get("include_uk_ftb_sdlt", True) else 0,
                float(g.get("post_exchange_buffer_gbp", 5000.0)),
                now,
            ),
        )

    # 4. Custom category rules
    rules_csv = base_dir / "custom_category_rules.csv"
    if rules_csv.exists():
        with rules_csv.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                kw = (row.get("keyword") or "").strip().lower()
                cat = (row.get("category") or "").strip().lower()
                if kw and cat:
                    try:
                        prio = int(row.get("priority") or 5)
                    except ValueError:
                        prio = 5
                    conn.execute(
                        "INSERT OR REPLACE INTO app_category_rules (keyword, category_key, priority, created_at) VALUES (?, ?, ?, ?)",
                        (kw, cat, prio, now),
                    )

    # 5. Account snapshots
    snap_csv = (PRIVATE_DATA_DIR / "account_snapshots.csv") if mode == "private" else (SEEDS_DIR / "account_snapshots.csv")
    if snap_csv.exists():
        with snap_csv.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                norm_d = _normalize_date(row.get("snapshot_date") or "")
                acct = (row.get("account_name") or "").strip()
                if not norm_d or not acct:
                    continue
                acct_type = (row.get("account_type") or "").strip()
                elig = 1 if str(row.get("is_house_deposit_eligible", "")).strip().lower() in ("true", "1", "yes") else 0
                raw_bal = str(row.get("balance_gbp", "0")).replace("£", "").replace(",", "").strip()
                try:
                    bal = float(raw_bal)
                except ValueError:
                    continue
                conn.execute(
                    """
                    INSERT OR REPLACE INTO app_account_snapshots
                    (snapshot_date, account_name, account_type, is_house_deposit_eligible, balance_gbp, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (norm_d, acct, acct_type, elig, round(bal, 2), now),
                )

    conn.execute("INSERT OR REPLACE INTO app_meta (key, value) VALUES ('oltp_unsynced_changes', '0')")
    conn.commit()


def _bump_unsynced(conn: sqlite3.Connection, delta: int = 1) -> None:
    row = conn.execute("SELECT value FROM app_meta WHERE key = 'oltp_unsynced_changes'").fetchone()
    current = int(row["value"]) if row else 0
    conn.execute(
        "INSERT OR REPLACE INTO app_meta (key, value) VALUES ('oltp_unsynced_changes', ?)",
        (str(max(0, current + delta)),),
    )


def get_unsynced_change_count(mode: str) -> int:
    with _connect(mode) as conn:
        row = conn.execute("SELECT value FROM app_meta WHERE key = 'oltp_unsynced_changes'").fetchone()
        return int(row["value"]) if row else 0


def reset_unsynced_changes(mode: str) -> None:
    with _connect(mode) as conn:
        conn.execute("INSERT OR REPLACE INTO app_meta (key, value) VALUES ('oltp_unsynced_changes', '0')")
        conn.execute("INSERT OR REPLACE INTO app_meta (key, value) VALUES ('last_warehouse_sync', ?)", (_utc_now(),))
        conn.commit()


def get_last_warehouse_sync(mode: str) -> str | None:
    with _connect(mode) as conn:
        row = conn.execute("SELECT value FROM app_meta WHERE key = 'last_warehouse_sync'").fetchone()
        return row["value"] if row else None


# ---------------------------------------------------------------------------
# Categories CRUD
# ---------------------------------------------------------------------------


def list_categories(mode: str) -> list[dict[str, Any]]:
    with _connect(mode) as conn:
        rows = conn.execute(
            "SELECT key, label, is_builtin FROM app_categories ORDER BY sort_order ASC, label ASC"
        ).fetchall()
        return [{"key": r["key"], "label": r["label"], "builtin": bool(r["is_builtin"])} for r in rows]


def add_category(mode: str, name: str, monthly_budget: float = 0.0) -> tuple[bool, str]:
    label = name.strip()
    key = slugify_category(label)
    if not label or not key or key == "income":
        return False, "Provide a valid spending category name."
    now = _utc_now()
    with _connect(mode) as conn:
        exists = conn.execute("SELECT 1 FROM app_categories WHERE key = ?", (key,)).fetchone()
        if exists:
            return False, f"Category '{label}' already exists."
        conn.execute(
            "INSERT INTO app_categories (key, label, is_builtin, sort_order, created_at) VALUES (?, ?, 0, 500, ?)",
            (key, label, now),
        )
        conn.execute(
            "INSERT OR REPLACE INTO app_budgets (category_key, monthly_budget_gbp, updated_at) VALUES (?, ?, ?)",
            (key, max(0.0, float(monthly_budget)), now),
        )
        conn.commit()
    return True, f"Created category '{label}' (key: {key})"


def remove_category(mode: str, key: str) -> tuple[bool, str]:
    clean_key = key.strip().lower()
    if clean_key in BUILTIN_CATEGORY_KEYS:
        return False, f"Cannot delete built-in category '{clean_key}'."
    with _connect(mode) as conn:
        conn.execute("DELETE FROM app_categories WHERE key = ? AND is_builtin = 0", (clean_key,))
        conn.execute("DELETE FROM app_budgets WHERE category_key = ?", (clean_key,))
        conn.commit()
    return True, f"Removed custom category '{clean_key}'"


# ---------------------------------------------------------------------------
# Budgets CRUD
# ---------------------------------------------------------------------------


def get_budgets(mode: str) -> dict[str, float]:
    with _connect(mode) as conn:
        rows = conn.execute("SELECT category_key, monthly_budget_gbp FROM app_budgets").fetchall()
        return {r["category_key"]: float(r["monthly_budget_gbp"]) for r in rows}


def get_budget_configs(mode: str) -> dict[str, dict[str, Any]]:
    with _connect(mode) as conn:
        rows = conn.execute(
            "SELECT category_key, monthly_budget_gbp, is_rollover FROM app_budgets"
        ).fetchall()
        return {
            r["category_key"]: {
                "monthly_budget_gbp": float(r["monthly_budget_gbp"]),
                "is_rollover": bool(r["is_rollover"]),
            }
            for r in rows
        }


def save_budgets(
    mode: str,
    budgets: dict[str, float],
    rollover_flags: dict[str, bool] | None = None,
) -> None:
    now = _utc_now()
    with _connect(mode) as conn:
        for k, v in budgets.items():
            amt = max(0.0, float(v))
            if rollover_flags is not None:
                is_roll = 1 if rollover_flags.get(k, False) else 0
                conn.execute(
                    """
                    INSERT INTO app_budgets (category_key, monthly_budget_gbp, is_rollover, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(category_key) DO UPDATE SET
                        monthly_budget_gbp = excluded.monthly_budget_gbp,
                        is_rollover = excluded.is_rollover,
                        updated_at = excluded.updated_at
                    """,
                    (k, amt, is_roll, now),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO app_budgets (category_key, monthly_budget_gbp, is_rollover, updated_at)
                    VALUES (?, ?, 0, ?)
                    ON CONFLICT(category_key) DO UPDATE SET
                        monthly_budget_gbp = excluded.monthly_budget_gbp,
                        updated_at = excluded.updated_at
                    """,
                    (k, amt, now),
                )
        conn.commit()


# ---------------------------------------------------------------------------
# Goals CRUD
# ---------------------------------------------------------------------------


def list_goals(mode: str) -> list[dict[str, Any]]:
    with _connect(mode) as conn:
        rows = conn.execute("SELECT * FROM app_goals ORDER BY property_price_gbp ASC, created_at ASC").fetchall()
        return [
            {
                "id": r["id"],
                "label": r["label"],
                "property_price_gbp": float(r["property_price_gbp"]),
                "deposit_tiers_pct": json.loads(r["deposit_tiers_json"]),
                "estimated_fees_gbp": float(r["estimated_fees_gbp"]),
                "include_uk_ftb_sdlt": bool(r["include_uk_ftb_sdlt"]),
                "post_exchange_buffer_gbp": float(r["post_exchange_buffer_gbp"]),
            }
            for r in rows
        ]


def add_goal(mode: str, goal: dict[str, Any]) -> None:
    with _connect(mode) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO app_goals
            (id, label, property_price_gbp, deposit_tiers_json, estimated_fees_gbp, include_uk_ftb_sdlt, post_exchange_buffer_gbp, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(goal.get("id") or uuid.uuid4().hex[:8]),
                str(goal["label"]),
                float(goal["property_price_gbp"]),
                json.dumps(goal.get("deposit_tiers_pct") or [10.0, 15.0]),
                float(goal.get("estimated_fees_gbp", 4000.0)),
                1 if goal.get("include_uk_ftb_sdlt", True) else 0,
                float(goal.get("post_exchange_buffer_gbp", 5000.0)),
                _utc_now(),
            ),
        )
        conn.commit()


def delete_goal(mode: str, goal_id: str) -> None:
    with _connect(mode) as conn:
        conn.execute("DELETE FROM app_goals WHERE id = ?", (goal_id,))
        conn.commit()


# ---------------------------------------------------------------------------
# Category Rules CRUD (Instant OLTP write + marks warehouse unsynced)
# ---------------------------------------------------------------------------


def list_rules(mode: str) -> list[dict[str, Any]]:
    with _connect(mode) as conn:
        rows = conn.execute(
            "SELECT keyword, category_key as category, priority FROM app_category_rules ORDER BY priority ASC, keyword ASC"
        ).fetchall()
        return [{"keyword": r["keyword"], "category": r["category"], "priority": int(r["priority"])} for r in rows]


def upsert_rule(mode: str, keyword: str, category: str, priority: int = 5) -> tuple[bool, str]:
    clean_kw = keyword.strip().lower()
    clean_cat = category.strip().lower()
    if not clean_kw:
        return False, "Keyword cannot be empty."
    allowed = {c["key"] for c in list_categories(mode) if c["key"] != "uncategorised"} | {"income"}
    if clean_cat not in allowed:
        return False, f"Unknown category '{clean_cat}'."

    with _connect(mode) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO app_category_rules (keyword, category_key, priority, created_at) VALUES (?, ?, ?, ?)",
            (clean_kw, clean_cat, max(1, min(999, int(priority))), _utc_now()),
        )
        _bump_unsynced(conn, 1)
        conn.commit()
    return True, f"Mapped '{clean_kw}' → {clean_cat} (live in OLTP)"


def delete_rule(mode: str, keyword: str) -> tuple[bool, str]:
    clean_kw = keyword.strip().lower()
    with _connect(mode) as conn:
        cur = conn.execute("DELETE FROM app_category_rules WHERE keyword = ?", (clean_kw,))
        if cur.rowcount == 0:
            return False, f"No rule found for '{clean_kw}'."
        _bump_unsynced(conn, 1)
        conn.commit()
    return True, f"Removed rule '{clean_kw}' (live in OLTP)"


# ---------------------------------------------------------------------------
# Flexible Accounts Registry CRUD (Spec 05)
# ---------------------------------------------------------------------------


def list_accounts(mode: str, include_archived: bool = False) -> list[dict[str, Any]]:
    with _connect(mode) as conn:
        where_sql = "" if include_archived else "WHERE is_active = 1"
        rows = conn.execute(
            f"""
            SELECT account_name, display_name, account_type, asset_class, is_house_deposit_eligible, is_active, created_at
            FROM app_accounts
            {where_sql}
            ORDER BY
                CASE WHEN asset_class = 'asset' AND is_house_deposit_eligible = 1 THEN 1
                     WHEN asset_class = 'asset' THEN 2
                     ELSE 3 END ASC,
                created_at ASC,
                display_name ASC
            """
        ).fetchall()
        return [
            {
                "account_name": r["account_name"],
                "display_name": r["display_name"],
                "account_type": r["account_type"],
                "asset_class": r["asset_class"] or "asset",
                "is_house_deposit_eligible": bool(r["is_house_deposit_eligible"]),
                "is_active": bool(r["is_active"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]


def add_account(
    mode: str,
    display_name: str,
    account_type: str,
    asset_class: str = "asset",
    is_house_deposit_eligible: bool = False,
) -> tuple[bool, str]:
    clean_display = (display_name or "").strip()[:60]
    slug = slugify_account(clean_display)
    if not clean_display or not slug:
        return False, "Provide a valid account name."

    clean_class = "liability" if str(asset_class).strip().lower() == "liability" else "asset"
    clean_type = (account_type or ("Liability" if clean_class == "liability" else "Savings")).strip()[:40]
    deposit_elig = 1 if (is_house_deposit_eligible and clean_class == "asset") else 0

    with _connect(mode) as conn:
        exists = conn.execute("SELECT 1 FROM app_accounts WHERE account_name = ?", (slug,)).fetchone()
        if exists:
            return False, f"Account '{clean_display}' ({slug}) already exists."
        conn.execute(
            """
            INSERT INTO app_accounts
            (account_name, display_name, account_type, asset_class, is_house_deposit_eligible, is_active, created_at)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (slug, clean_display, clean_type, clean_class, deposit_elig, _utc_now()),
        )
        conn.commit()
    return True, f"Added {clean_class} account '{clean_display}'."


def set_account_active(mode: str, account_name: str, is_active: bool) -> tuple[bool, str]:
    slug = (account_name or "").strip().lower()
    if not slug:
        return False, "Missing account name."
    with _connect(mode) as conn:
        cur = conn.execute(
            "UPDATE app_accounts SET is_active = ? WHERE account_name = ?",
            (1 if is_active else 0, slug),
        )
        if cur.rowcount == 0:
            return False, f"Account '{slug}' not found."
        conn.commit()
    verb = "Restored" if is_active else "Archived"
    return True, f"{verb} account '{slug}'."


# ---------------------------------------------------------------------------
# Account Snapshots CRUD (Instant OLTP write + marks warehouse unsynced)
# ---------------------------------------------------------------------------


def list_snapshots(mode: str) -> list[dict[str, Any]]:
    with _connect(mode) as conn:
        rows = conn.execute(
            """
            SELECT snapshot_date, account_name, account_type, asset_class, is_house_deposit_eligible, balance_gbp
            FROM app_account_snapshots
            ORDER BY snapshot_date DESC, account_name ASC
            """
        ).fetchall()
        return [
            {
                "snapshot_date": r["snapshot_date"],
                "account_name": r["account_name"],
                "account_type": r["account_type"],
                "asset_class": r["asset_class"] or "asset",
                "is_house_deposit_eligible": bool(r["is_house_deposit_eligible"]),
                "balance_gbp": round(float(r["balance_gbp"]), 2),
            }
            for r in rows
        ]


def upsert_snapshot_balances(
    mode: str,
    snapshot_date: str,
    balances_by_account: dict[str, float],
) -> tuple[bool, str]:
    parsed_date = date.fromisoformat(snapshot_date.strip()).isoformat()
    accounts_map = {a["account_name"]: a for a in list_accounts(mode, include_archived=True)}
    now = _utc_now()
    entries: list[tuple[Any, ...]] = []
    for acct_name, raw_bal in balances_by_account.items():
        meta = accounts_map.get(acct_name)
        if not meta:
            continue
        bal = round(max(0.0, float(raw_bal)), 2)
        elig = 1 if (meta["is_house_deposit_eligible"] and meta["asset_class"] == "asset") else 0
        entries.append(
            (
                parsed_date,
                acct_name,
                meta["account_type"],
                meta["asset_class"],
                elig,
                bal,
                now,
            )
        )
    if not entries:
        return False, "No valid account balances supplied."

    with _connect(mode) as conn:
        conn.executemany(
            """
            INSERT OR REPLACE INTO app_account_snapshots
            (snapshot_date, account_name, account_type, asset_class, is_house_deposit_eligible, balance_gbp, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            entries,
        )
        _bump_unsynced(conn, 1)
        conn.commit()
    return True, f"Saved {len(entries)} live account balances for {parsed_date} in SQLite OLTP"


def upsert_snapshot_trio(
    mode: str,
    snapshot_date: str,
    tembo_lisa: float,
    t212_cash_isa: float,
    t212_stocks_isa: float,
) -> tuple[bool, str]:
    return upsert_snapshot_balances(
        mode=mode,
        snapshot_date=snapshot_date,
        balances_by_account={
            "tembo_lisa": tembo_lisa,
            "t212_cash_isa": t212_cash_isa,
            "t212_stocks_isa": t212_stocks_isa,
        },
    )


# ---------------------------------------------------------------------------
# Per-Transaction Overrides CRUD (Instant OLTP write)
# ---------------------------------------------------------------------------


def _normalize_tags(raw_tags: str) -> str:
    seen: set[str] = set()
    cleaned: list[str] = []
    for part in (raw_tags or "").split(","):
        tag = re.sub(r"\s+", "-", part.strip().lower())
        tag = re.sub(r"[^a-z0-9_-]", "", tag)[:32]
        if tag and tag not in seen:
            seen.add(tag)
            cleaned.append(tag)
    return ",".join(cleaned)


def list_tx_overrides(mode: str) -> list[dict[str, Any]]:
    with _connect(mode) as conn:
        rows = conn.execute(
            """
            SELECT transaction_id, category_override, note, tags, exclude_from_budget, updated_at
            FROM app_tx_overrides
            ORDER BY updated_at DESC
            """
        ).fetchall()
        return [
            {
                "transaction_id": r["transaction_id"],
                "category_override": r["category_override"],
                "note": r["note"] or "",
                "tags": r["tags"] or "",
                "exclude_from_budget": bool(r["exclude_from_budget"]),
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]


def get_tx_override(mode: str, transaction_id: str) -> dict[str, Any] | None:
    tx_id = (transaction_id or "").strip()
    if not tx_id:
        return None
    with _connect(mode) as conn:
        r = conn.execute(
            """
            SELECT transaction_id, category_override, note, tags, exclude_from_budget, updated_at
            FROM app_tx_overrides
            WHERE transaction_id = ?
            """,
            (tx_id,),
        ).fetchone()
        if not r:
            return None
        return {
            "transaction_id": r["transaction_id"],
            "category_override": r["category_override"],
            "note": r["note"] or "",
            "tags": r["tags"] or "",
            "exclude_from_budget": bool(r["exclude_from_budget"]),
            "updated_at": r["updated_at"],
        }


def upsert_tx_override(
    mode: str,
    transaction_id: str,
    category_override: str | None = None,
    note: str = "",
    tags: str = "",
    exclude_from_budget: bool = False,
) -> tuple[bool, str]:
    tx_id = (transaction_id or "").strip()
    if not tx_id:
        return False, "Missing transaction_id."

    clean_cat = (category_override or "").strip().lower() or None
    if clean_cat is not None:
        allowed = {c["key"] for c in list_categories(mode)} | {"income"}
        if clean_cat not in allowed:
            return False, f"Unknown category '{clean_cat}'."

    clean_note = (note or "").strip()[:500]
    clean_tags = _normalize_tags(tags)
    excl = 1 if exclude_from_budget else 0

    with _connect(mode) as conn:
        if clean_cat is None and not clean_note and not clean_tags and not excl:
            conn.execute("DELETE FROM app_tx_overrides WHERE transaction_id = ?", (tx_id,))
            conn.commit()
            return True, "Cleared empty transaction override."

        conn.execute(
            """
            INSERT OR REPLACE INTO app_tx_overrides
            (transaction_id, category_override, note, tags, exclude_from_budget, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (tx_id, clean_cat, clean_note, clean_tags, excl, _utc_now()),
        )
        conn.commit()
    return True, "Saved per-transaction override in SQLite OLTP."


def delete_tx_override(mode: str, transaction_id: str) -> tuple[bool, str]:
    tx_id = (transaction_id or "").strip()
    if not tx_id:
        return False, "Missing transaction_id."
    with _connect(mode) as conn:
        conn.execute("DELETE FROM app_tx_overrides WHERE transaction_id = ?", (tx_id,))
        conn.commit()
    return True, "Reset transaction to rule-based classification."


# ---------------------------------------------------------------------------
# Recurring Bill Dismissals CRUD (Instant OLTP write)
# ---------------------------------------------------------------------------


def list_dismissed_recurring_ids(mode: str) -> set[str]:
    with _connect(mode) as conn:
        rows = conn.execute("SELECT recurring_bill_id FROM app_recurring_dismissals").fetchall()
        return {str(r["recurring_bill_id"]) for r in rows}


def dismiss_recurring_bill(mode: str, recurring_bill_id: str) -> tuple[bool, str]:
    bill_id = (recurring_bill_id or "").strip()
    if not bill_id:
        return False, "Missing recurring_bill_id."
    with _connect(mode) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO app_recurring_dismissals (recurring_bill_id, dismissed_at) VALUES (?, ?)",
            (bill_id, _utc_now()),
        )
        conn.commit()
    return True, "Excluded from active recurring commitments."


def restore_recurring_bill(mode: str, recurring_bill_id: str) -> tuple[bool, str]:
    bill_id = (recurring_bill_id or "").strip()
    if not bill_id:
        return False, "Missing recurring_bill_id."
    with _connect(mode) as conn:
        conn.execute("DELETE FROM app_recurring_dismissals WHERE recurring_bill_id = ?", (bill_id,))
        conn.commit()
    return True, "Restored to active recurring commitments."


# ---------------------------------------------------------------------------
# Batch ELT Export Bridge (OLTP -> CSV files consumed by dbt 2.0 Lakehouse)
# ---------------------------------------------------------------------------


def export_oltp_to_dbt_inputs(mode: str) -> None:
    """Materialize OLTP rules & snapshots to CSV inputs right before running the dbt batch ELT job."""
    base_dir = mode_data_dir(mode)
    base_dir.mkdir(parents=True, exist_ok=True)

    # 1. Export custom rules to data/{mode}/custom_category_rules.csv
    rules = list_rules(mode)
    rules_path = base_dir / "custom_category_rules.csv"
    with rules_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["keyword", "category", "priority"])
        writer.writeheader()
        for r in rules:
            writer.writerow({"keyword": r["keyword"], "category": r["category"], "priority": r["priority"]})

    # 2. Export snapshots to data/private/account_snapshots.csv (leave Demo seed CSV untouched)
    snapshots = list_snapshots(mode)
    if snapshots and mode == "private":
        snap_path = PRIVATE_DATA_DIR / "account_snapshots.csv"
        snapshots_sorted = sorted(snapshots, key=lambda s: (s["snapshot_date"], s["account_name"]))
        with snap_path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(
                fh,
                fieldnames=[
                    "snapshot_date",
                    "account_name",
                    "account_type",
                    "asset_class",
                    "is_house_deposit_eligible",
                    "balance_gbp",
                ],
            )
            writer.writeheader()
            for s in snapshots_sorted:
                writer.writerow(
                    {
                        "snapshot_date": s["snapshot_date"],
                        "account_name": s["account_name"],
                        "account_type": s["account_type"],
                        "asset_class": s.get("asset_class", "asset"),
                        "is_house_deposit_eligible": "true" if s["is_house_deposit_eligible"] else "false",
                        "balance_gbp": f"{s['balance_gbp']:.2f}",
                    }
                )
