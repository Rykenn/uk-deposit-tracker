"""End-to-end smoke tests for the OLAP + OLTP serving layer and PyHAT FastAPI endpoints.

Runs strictly against synthetic demo data (`data/demo/`) and cleans up any temporary
SQLite OLTP database created during the test run.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import oltp, services


def verify_domain_logic() -> None:
    # UK First-Time Buyer Stamp Duty (post-April 2025 rates)
    assert services.calculate_uk_ftb_sdlt(300_000) == 0.0
    assert services.calculate_uk_ftb_sdlt(350_000) == 2500.0
    assert services.calculate_uk_ftb_sdlt(425_000) == 6250.0
    assert services.calculate_uk_ftb_sdlt(450_000) == 7500.0

    # Time-horizon compounding simulator
    sim = services.simulate_savings_projection(
        starting_balance=25_000,
        monthly_contribution=1_000,
        horizon_months=24,
        annual_aer_pct=4.5,
        include_lisa_bonus=True,
    )
    assert len(sim["labels"]) == 25
    assert sim["ending_balance_gbp"] > 50_000

    # Spec 03: Rollover / Sinking Fund math & calendar pacing
    synth_cats = [
        {"key": "transport", "label": "Transport", "builtin": True},
        {"key": "groceries", "label": "Groceries", "builtin": True},
    ]
    synth_cfg = {
        "transport": {"monthly_budget_gbp": 650.0, "is_rollover": True},
        "groceries": {"monthly_budget_gbp": 300.0, "is_rollover": False},
    }
    synth_spend = [
        {"month_start": "2026-01-01", "category": "transport", "net_spend_gbp": 250.0},
        {"month_start": "2026-02-01", "category": "transport", "net_spend_gbp": 200.0},
        {"month_start": "2026-03-01", "category": "transport", "net_spend_gbp": 1100.0},
        {"month_start": "2026-01-01", "category": "groceries", "net_spend_gbp": 280.0},
        {"month_start": "2026-02-01", "category": "groceries", "net_spend_gbp": 310.0},
        {"month_start": "2026-03-01", "category": "groceries", "net_spend_gbp": 150.0},
    ]
    synth_months = ["2026-01", "2026-02", "2026-03"]

    # Month 3 (current month on 2026-03-15): transport carry_in = 2*650 - (250+200) = 850; avail = 1500; rem = 400
    rows_m3, _, pacing_m3 = services.compute_budget_pacing(
        categories=synth_cats,
        budget_configs=synth_cfg,
        monthly_category_spend=synth_spend,
        all_months_ym=synth_months,
        selected_month="2026-03",
        reference_today=date(2026, 3, 15),
    )
    by_key = {r["key"]: r for r in rows_m3}
    assert by_key["transport"]["carry_in_gbp"] == 850.0
    assert by_key["transport"]["available_gbp"] == 1500.0
    assert by_key["transport"]["remaining_gbp"] == 400.0
    assert by_key["transport"]["is_over"] is False
    assert by_key["groceries"]["carry_in_gbp"] == 0.0
    assert by_key["groceries"]["available_gbp"] == 300.0
    assert by_key["groceries"]["remaining_gbp"] == 150.0
    assert pacing_m3["is_current_month"] is True
    assert pacing_m3["calendar_pace_pct"] == round((15 / 31) * 100.0, 1)
    assert pacing_m3["prev_month"] == "2026-02"
    assert pacing_m3["next_month"] is None

    # Past month (2026-02): calendar_pace_pct == 100.0, carry_in for transport = 650 - 250 = 400
    rows_m2, _, pacing_m2 = services.compute_budget_pacing(
        categories=synth_cats,
        budget_configs=synth_cfg,
        monthly_category_spend=synth_spend,
        all_months_ym=synth_months,
        selected_month="2026-02",
        reference_today=date(2026, 3, 15),
    )
    t_m2 = next(r for r in rows_m2 if r["key"] == "transport")
    assert t_m2["carry_in_gbp"] == 400.0
    assert t_m2["available_gbp"] == 1050.0
    assert t_m2["remaining_gbp"] == 850.0
    assert pacing_m2["is_current_month"] is False
    assert pacing_m2["calendar_pace_pct"] == 100.0
    assert pacing_m2["prev_month"] == "2026-01"
    assert pacing_m2["next_month"] == "2026-03"

    print(f"[OK] Domain logic & Spec 03 rollover math verified (24m projection: £{sim['ending_balance_gbp']:,.2f})")


def verify_oltp_and_hybrid_overlay() -> None:
    # Verify instant OLTP rule & custom category CRUD + live hybrid overlay on demo mode
    cat_res = services.create_category("demo", "CI Test Holidays", 150.0)
    assert cat_res.ok, cat_res
    rule_res = services.add_category_rule("demo", "ci_probe_merchant", "ci_test_holidays", 5)
    assert rule_res.ok, rule_res

    data = services.get_dashboard_data("demo")
    assert data["current_deposit_gbp"] > 0
    assert data["ytd"]["months"] == 12
    assert any(r["key"] == "ci_test_holidays" for r in data["budget_rows"])

    del_rule = services.delete_category_rule("demo", "ci_probe_merchant")
    assert del_rule.ok, del_rule
    del_cat = services.delete_category("demo", "ci_test_holidays")
    assert del_cat.ok, del_cat

    # Verify Spec 02: searchable ledger, single-tx override precedence, and budget exclusion math
    ledger = services.query_transactions("demo", limit=100)
    assert ledger["total_count"] > 50, "Expected >50 transactions in demo ledger"
    expenses = [tx for tx in ledger["items"] if tx["amount_gbp"] < 0 and tx["category"] != "shopping"]
    assert expenses, "Expected at least one non-shopping expense in demo ledger"
    target_tx = expenses[0]
    tx_id = target_tx["transaction_id"]
    orig_cat = target_tx["category"]
    tx_abs_amt = abs(float(target_tx["amount_gbp"]))

    before_dash = services.get_dashboard_data("demo")
    before_spend = float(before_dash["ytd"]["spending"])

    # Override ONLY this transaction's category and mark excluded from budget
    ov_res = services.save_transaction_override(
        mode="demo",
        transaction_id=tx_id,
        category_override="shopping",
        note="CI test reimbursed expense",
        tags="ci-test, reimbursable",
        exclude_from_budget=True,
    )
    assert ov_res.ok, ov_res

    detail = services.get_transaction_detail("demo", tx_id)
    assert detail is not None
    assert detail["category"] == "shopping"
    assert detail["rule_category"] == orig_cat
    assert detail["exclude_from_budget"] is True
    assert detail["note"] == "CI test reimbursed expense"
    assert detail["tags"] == "ci-test,reimbursable"

    # Excluded transaction remains visible in ledger with status=excluded, and drops from YTD active spend
    excl_ledger = services.query_transactions("demo", status="excluded")
    assert any(tx["transaction_id"] == tx_id for tx in excl_ledger["items"])
    after_dash = services.get_dashboard_data("demo")
    after_spend = float(after_dash["ytd"]["spending"])
    assert abs((before_spend - after_spend) - tx_abs_amt) < 0.02, (
        f"Expected spend to drop by £{tx_abs_amt:.2f}, got £{before_spend:.2f} -> £{after_spend:.2f}"
    )

    # Clear override and confirm restoration
    clr_res = services.clear_transaction_override("demo", tx_id)
    assert clr_res.ok, clr_res
    restored = services.get_transaction_detail("demo", tx_id)
    assert restored is not None and restored["category"] == orig_cat and restored["exclude_from_budget"] is False
    restored_dash = services.get_dashboard_data("demo")
    assert abs(float(restored_dash["ytd"]["spending"]) - before_spend) < 0.02

    # Verify Spec 03 OLTP idempotent migration on legacy app_budgets without is_rollover
    legacy_conn = sqlite3.connect(":memory:")
    legacy_conn.row_factory = sqlite3.Row
    legacy_conn.execute(
        "CREATE TABLE app_budgets (category_key TEXT PRIMARY KEY, monthly_budget_gbp REAL NOT NULL DEFAULT 0.0, updated_at TEXT NOT NULL)"
    )
    legacy_conn.execute(
        "INSERT INTO app_budgets (category_key, monthly_budget_gbp, updated_at) VALUES ('transport', 650.0, '2026-01-01T00:00:00Z')"
    )
    oltp._init_schema(legacy_conn)
    migrated = legacy_conn.execute(
        "SELECT monthly_budget_gbp, is_rollover FROM app_budgets WHERE category_key = 'transport'"
    ).fetchone()
    assert migrated is not None and float(migrated["monthly_budget_gbp"]) == 650.0 and int(migrated["is_rollover"]) == 0
    legacy_conn.close()

    # Verify Spec 03 rollover persistence & multi-month selection on demo data
    demo_budgets = services.load_budgets("demo")
    services.save_budgets("demo", demo_budgets, rollover_flags={"transport": True})
    june_dash = services.get_dashboard_data("demo", selected_month="2026-06")
    assert june_dash["budget_pacing"]["selected_month"] == "2026-06"
    assert june_dash["budget_pacing"]["selected_month_label"] == "June 2026"
    assert june_dash["budget_pacing"]["prev_month"] == "2026-05"
    assert june_dash["budget_pacing"]["next_month"] == "2026-07"
    june_transport = next(r for r in june_dash["budget_rows"] if r["key"] == "transport")
    assert june_transport["is_rollover"] is True
    assert june_transport["months_elapsed"] == 6
    assert abs(june_transport["available_gbp"] - (june_transport["carry_in_gbp"] + june_transport["budget_gbp"])) < 0.01
    services.save_budgets("demo", demo_budgets, rollover_flags={"transport": False})

    # Verify Spec 04: Recurring bills & spending alerts Gold marts in serving layer
    rec_merchants = [str(b["merchant_name"]).upper() for b in data["recurring_bills"]]
    for expected in ("PUREGYM", "SPOTIFY", "NETFLIX", "OPENRENT", "COUNCIL TAX", "HYPEROPTIC", "VOXI"):
        assert any(expected in m for m in rec_merchants), (
            f"Expected recurring bill matching '{expected}', got: {rec_merchants}"
        )
    assert data["recurring_summary"]["committed_monthly_gbp"] > 0
    assert data["recurring_summary"]["annualized_total_gbp"] >= data["recurring_summary"]["committed_monthly_gbp"]
    # Every active recurring bill must be active and not dismissed
    assert all(b["is_active"] and not b["is_dismissed"] for b in data["recurring_bills"])
    # Verify dismissing a recurring bill removes it from committed burn and restoring brings it back
    sample_bill = data["recurring_bills"][0]
    before_burn = float(data["recurring_summary"]["committed_monthly_gbp"])
    bill_cost = float(sample_bill["estimated_monthly_cost_gbp"])
    dis_res = services.dismiss_recurring_bill("demo", sample_bill["recurring_bill_id"])
    assert dis_res.ok, dis_res
    after_dis = services.get_dashboard_data("demo")
    assert abs((before_burn - float(after_dis["recurring_summary"]["committed_monthly_gbp"])) - bill_cost) < 0.02
    assert any(b["recurring_bill_id"] == sample_bill["recurring_bill_id"] and b["is_dismissed"] for b in after_dis["inactive_recurring_bills"])
    rst_res = services.restore_recurring_bill("demo", sample_bill["recurring_bill_id"])
    assert rst_res.ok, rst_res
    after_rst = services.get_dashboard_data("demo")
    assert abs(float(after_rst["recurring_summary"]["committed_monthly_gbp"]) - before_burn) < 0.02

    alert_types = {a["alert_type"] for a in data["spending_alerts"]}
    assert "isa_tax_year_countdown" in alert_types, f"Expected isa_tax_year_countdown in {alert_types}"

    # Verify Spec 05: Flexible account registry, custom asset & liability net worth arithmetic
    base_dash = services.get_dashboard_data("demo")
    base_deposit = float(base_dash["current_deposit_gbp"])
    base_nw = float(base_dash["current_net_worth_gbp"])
    base_lt = float(base_dash["latest_net_worth"]["long_term_investments_gbp"])
    base_bal = dict(base_dash["latest_balances"])

    add_pen = services.add_account("demo", "Workplace Pension", "Pension", "asset", False)
    assert add_pen.ok, add_pen
    # Even if someone passes is_house_deposit_eligible=True for a liability, it must stay excluded from deposit fund
    add_car = services.add_account("demo", "Car Finance", "Liability", "liability", True)
    assert add_car.ok, add_car

    snap_res = services.upsert_dynamic_snapshots(
        mode="demo",
        snapshot_date="2026-12-31",
        balances_by_account={
            "tembo_lisa": base_bal["tembo_lisa"],
            "t212_cash_isa": base_bal["t212_cash_isa"],
            "t212_stocks_isa": base_bal["t212_stocks_isa"],
            "workplace_pension": 12_000.0,
            "car_finance": 4_000.0,
        },
    )
    assert snap_res.ok, snap_res
    after_s5 = services.get_dashboard_data("demo")
    assert abs(float(after_s5["current_deposit_gbp"]) - base_deposit) < 0.01, (
        "Custom pension & liability must not change house_deposit_balance_gbp"
    )
    assert abs(float(after_s5["latest_net_worth"]["long_term_investments_gbp"]) - (base_lt + 12_000.0)) < 0.01
    assert abs(float(after_s5["latest_net_worth"]["total_liabilities_gbp"]) - 4_000.0) < 0.01
    assert abs(float(after_s5["current_net_worth_gbp"]) - (base_nw + 8_000.0)) < 0.01
    assert abs(
        float(after_s5["latest_net_worth"]["total_assets_gbp"])
        - float(after_s5["latest_net_worth"]["total_liabilities_gbp"])
        - float(after_s5["current_net_worth_gbp"])
    ) < 0.01

    print(
        f"[OK] Hybrid OLAP+OLTP, Specs 02-05 verified (demo deposit: £{data['current_deposit_gbp']:,.2f}, "
        f"net worth: £{data['current_net_worth_gbp']:,.2f}, ledger: {ledger['total_count']} tx, "
        f"recurring: {len(data['recurring_bills'])}, alerts: {len(data['spending_alerts'])})"
    )


def verify_http_endpoints(port: int = 8771) -> None:
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(PROJECT_ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        ready = False
        for _ in range(40):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/partials/sync-badge", timeout=2) as r:
                    if r.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.25)
        assert ready, "Uvicorn server did not become ready in time"

        for route in ("/", "/partials/kpis", "/partials/goals", "/partials/sync-badge", "/partials/budget", "/partials/recurring", "/partials/transactions"):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{route}", headers={"Cookie": "data_mode=demo"})
            with urllib.request.urlopen(req, timeout=5) as r:
                body = r.read().decode("utf-8")
                assert r.status == 200, f"{route} returned {r.status}"
                assert len(body) > 50, f"{route} returned unexpectedly empty body"
                if route == "/":
                    assert "<aside" in body
                    assert "mobileNavOpen" in body
                    assert "txDrawerOpen" in body
                    assert 'id="tx-filter-form"' in body
                    for tab in ("overview", "transactions", "budgeting", "recurring", "goals", "data"):
                        assert f"setTab('{tab}')" in body
                    assert body.count('id="overview-insights-strip"') == 1
                    assert body.count('id="oltp-sync-badge"') == 1
                if route == "/partials/transactions":
                    assert 'id="transactions-table"' in body
            print(f"[OK] GET {route} -> 200")

        # Verify Spec 02 transaction drawer & override HTTP endpoints
        sample_tx = services.query_transactions("demo", limit=1)["items"][0]
        sample_id = sample_tx["transaction_id"]
        drawer_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/partials/transactions/{sample_id}",
            headers={"Cookie": "data_mode=demo"},
        )
        with urllib.request.urlopen(drawer_req, timeout=5) as r:
            drawer_body = r.read().decode("utf-8")
            assert r.status == 200
            assert sample_tx["merchant_name"] in drawer_body
        print(f"[OK] GET /partials/transactions/{sample_id} -> 200")

        ov_payload = urllib.parse.urlencode(
            {"category_override": "shopping", "note": "HTTP smoke", "tags": "smoke", "exclude_from_budget": "1"}
        ).encode("utf-8")
        ov_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/transactions/{sample_id}/override",
            data=ov_payload,
            headers={"Cookie": "data_mode=demo", "Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(ov_req, timeout=5) as r:
            assert r.status == 200
            assert "refreshTransactions" in (r.headers.get("HX-Trigger") or "")
        print(f"[OK] POST /transactions/{sample_id}/override -> 200")

        clr_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/transactions/{sample_id}/override/clear",
            data=b"",
            headers={"Cookie": "data_mode=demo"},
            method="POST",
        )
        with urllib.request.urlopen(clr_req, timeout=5) as r:
            assert r.status == 200
            assert "refreshTransactions" in (r.headers.get("HX-Trigger") or "")
        print(f"[OK] POST /transactions/{sample_id}/override/clear -> 200")

        # Verify Spec 03 month-selected budget partial & rollover save endpoint
        bud_month_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/partials/budget?month=2026-06",
            headers={"Cookie": "data_mode=demo"},
        )
        with urllib.request.urlopen(bud_month_req, timeout=5) as r:
            bud_body = r.read().decode("utf-8")
            assert r.status == 200
            assert "June 2026" in bud_body
            assert "/partials/budget?month=2026-05" in bud_body
            assert "/partials/budget?month=2026-07" in bud_body
        print("[OK] GET /partials/budget?month=2026-06 -> 200")

        save_bud_payload = urllib.parse.urlencode(
            {"month": "2026-06", "budget_transport": "650", "rollover_transport": "1"}
        ).encode("utf-8")
        save_bud_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/budgets/save",
            data=save_bud_payload,
            headers={"Cookie": "data_mode=demo", "Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(save_bud_req, timeout=5) as r:
            saved_body = r.read().decode("utf-8")
            assert r.status == 200
            assert "June 2026" in saved_body
            assert "Carry-in" in saved_body
            assert "Reserve left" in saved_body
        print("[OK] POST /budgets/save (rollover + month preserved) -> 200")

        # Verify Spec 04 recurring sort, dismiss, and restore HTTP endpoints
        rec_sort_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/partials/recurring?sort=merchant_name&dir=asc",
            headers={"Cookie": "data_mode=demo"},
        )
        with urllib.request.urlopen(rec_sort_req, timeout=5) as r:
            assert r.status == 200
            assert 'id="recurring-panel"' in r.read().decode("utf-8")
        print("[OK] GET /partials/recurring?sort=merchant_name&dir=asc -> 200")

        sample_bill_id = services.get_dashboard_data("demo")["recurring_bills"][0]["recurring_bill_id"]
        dis_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/recurring/{sample_bill_id}/dismiss",
            data=urllib.parse.urlencode({"sort": "estimated_monthly_cost_gbp", "dir": "desc"}).encode("utf-8"),
            headers={"Cookie": "data_mode=demo", "Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(dis_req, timeout=5) as r:
            assert r.status == 200
            assert "Restore" in r.read().decode("utf-8")
        print(f"[OK] POST /recurring/{sample_bill_id}/dismiss -> 200")

        rst_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/recurring/{sample_bill_id}/restore",
            data=urllib.parse.urlencode({"sort": "estimated_monthly_cost_gbp", "dir": "desc"}).encode("utf-8"),
            headers={"Cookie": "data_mode=demo", "Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(rst_req, timeout=5) as r:
            assert r.status == 200
        print(f"[OK] POST /recurring/{sample_bill_id}/restore -> 200")

        # Verify Spec 05 account registry & dynamic snapshot HTTP endpoints
        add_acct_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/accounts/add",
            data=urllib.parse.urlencode(
                {
                    "display_name": "Premium Bonds",
                    "account_type": "Premium Bonds",
                    "asset_class": "asset",
                    "is_house_deposit_eligible": "1",
                }
            ).encode("utf-8"),
            headers={"Cookie": "data_mode=demo", "Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(add_acct_req, timeout=5) as r:
            body = r.read().decode("utf-8")
            assert r.status == 200
            assert "Premium Bonds" in body
        print("[OK] POST /accounts/add -> 200")

        arch_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/accounts/premium_bonds/archive",
            data=b"",
            headers={"Cookie": "data_mode=demo"},
            method="POST",
        )
        with urllib.request.urlopen(arch_req, timeout=5) as r:
            assert r.status == 200
        print("[OK] POST /accounts/premium_bonds/archive -> 200")

        req_fc = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/forecast?starting_balance=25000&monthly_contribution=1000&horizon_months=36&annual_aer_pct=4.5&include_lisa_bonus=true",
            headers={"Cookie": "data_mode=demo"},
        )
        with urllib.request.urlopen(req_fc, timeout=5) as r:
            payload = json.loads(r.read().decode("utf-8"))
            assert r.status == 200
            assert len(payload["balances"]) == 37
            assert len(payload["milestones"]) >= 1
        print(f"[OK] GET /api/forecast -> 200 (36m: £{payload['ending_balance_gbp']:,.2f})")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def cleanup_demo_oltp() -> None:
    for p in oltp.DEMO_DATA_DIR.glob("app_oltp.db*"):
        p.unlink(missing_ok=True)


def main() -> None:
    try:
        verify_domain_logic()
        verify_oltp_and_hybrid_overlay()
        verify_http_endpoints()
    finally:
        cleanup_demo_oltp()


if __name__ == "__main__":
    main()
